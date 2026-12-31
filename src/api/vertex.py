"""Vertex AI global generation and reply-tool streaming."""

import asyncio
import json
import re
import time
from ast import literal_eval
from contextlib import aclosing
from email.utils import parsedate_to_datetime
from itertools import count
from random import randrange, uniform

import httpx
from fastapi.responses import JSONResponse

from config import (
    get_config_entries,
    get_config_value,
    get_credential_retry_interval,
    get_empty_output_error_enabled,
    get_proxy_config,
    get_return_thoughts_to_frontend,
    get_vertex_429_backoff_step,
    get_vertex_max_retry_credentials,
    get_vertex_retries_per_key,
)
from log import log
from src.api.empty_output import build_empty_model_output_response, has_visible_model_output_payload, is_empty_model_output_payload
from src.api.empty_retry import has_current_input_tool_result, wrap_user_input_in_tool
from src.api.utils import collect_streaming_response
from src.converter.anti_truncation import (
    REPLY_TOOL_NAME,
    SHORT_THINKING_INSTRUCTION,
    apply_anti_truncation,
    latest_user_text_parts,
)
from src.converter.antigravity_fix import ensure_user_ending
from src.httpx_client import GENERATION_TIMEOUT_SECONDS
from src.vertex_proxy_pool import PoolUnavailable, vertex_proxy_pool
from src.model_support import canonical_thinking_config, compatible_thinking_level


KEY_PREFIX = "vertex_express_key:"
SAFETY_FILTERS_CONFIG_KEY = "vertex_safety_filters"
SAFETY_CATEGORIES = (
    "HARM_CATEGORY_HATE_SPEECH",
    "HARM_CATEGORY_HARASSMENT",
    "HARM_CATEGORY_SEXUALLY_EXPLICIT",
    "HARM_CATEGORY_DANGEROUS_CONTENT",
)
MODELS = (
    "gemini-4-argon", "gemini-4-hydrogen", "gemini-4-neon",
    "gemini-3.1-pro-preview", "gemini-3.8-flash", "gemini-4-carbon",
    "gemini-3.7-flash", "gemini-3.5-flash",
)
PREFIX = "vertex/"
STREAM_REPLY_PREFIX = "流式抗截断/"
_MAX_OUTPUT_TOKENS = 65_535
GLOBAL_ENDPOINT = (
    "https://aiplatform.googleapis.com/v1beta1/projects/{project_id}/locations/global"
    "/publishers/google/models"
)
_key_cursor = count(randrange(1 << 31))
_THINKING_SUFFIXES = {"none", "minimal", "low", "medium", "high", "max", "xhigh"}
_REQUEST_FIELDS = {
    "contents", "systemInstruction", "generationConfig", "safetySettings",
    "tools", "toolConfig", "cachedContent", "labels",
}
_ALIASES = {
    "system_instruction": "systemInstruction", "generation_config": "generationConfig",
    "safety_settings": "safetySettings", "tool_config": "toolConfig", "cached_content": "cachedContent",
}


def is_vertex_model(model: str) -> bool:
    return model.startswith(PREFIX) or (
        model.startswith(STREAM_REPLY_PREFIX) and base_model(model) in MODELS
    )


def _model_and_level(alias: str) -> tuple[str, str | None]:
    model = alias.removeprefix(PREFIX) if alias.startswith(PREFIX) else alias.removeprefix(STREAM_REPLY_PREFIX)
    base, _, suffix = model.rpartition("-")
    if base in MODELS and suffix.lower() in _THINKING_SUFFIXES:
        return base, compatible_thinking_level(suffix, base)
    return model, None


def base_model(model: str) -> str:
    return _model_and_level(model)[0]


async def get_keys() -> dict[str, dict[str, str]]:
    return {
        key_id: {"key": value, "project_id": ""} if isinstance(value, str) else value
        for key_id, value in (await get_config_entries(KEY_PREFIX)).items()
    }


async def model_ids() -> list[str]:
    if not any(entry.get("project_id") for entry in (await get_keys()).values()):
        return []
    return [prefix + model for model in MODELS for prefix in (PREFIX, STREAM_REPLY_PREFIX)]


async def get_safety_filters() -> dict[str, bool]:
    saved = await get_config_value(SAFETY_FILTERS_CONFIG_KEY)
    saved = saved if isinstance(saved, dict) else {}
    return {category: saved.get(category) is True for category in SAFETY_CATEGORIES}


async def _apply_safety_settings(payload: dict) -> None:
    filters = await get_safety_filters()
    settings = payload.get("safetySettings")
    if settings is not None and not isinstance(settings, list):
        return
    other_settings = []
    managed_settings = {}
    for setting in settings or []:
        category = setting.get("category") if isinstance(setting, dict) else None
        if isinstance(category, str) and category in filters:
            managed_settings[category] = setting
        else:
            other_settings.append(setting)
    payload["safetySettings"] = other_settings + [
        {
            **managed_settings.get(category, {}),
            "category": category,
            "threshold": "BLOCK_MEDIUM_AND_ABOVE" if enabled else "OFF",
        }
        for category, enabled in filters.items()
    ]


def _normalize_generation_config(payload: dict, request: dict, model: str, default_level: str | None, include_thoughts: bool) -> None:
    generation = payload.get("generationConfig")
    if generation is not None and not isinstance(generation, dict):
        return
    generation = dict(generation or {})
    generation.pop("max_output_tokens", None)
    generation["maxOutputTokens"] = _MAX_OUTPUT_TOKENS
    payload["generationConfig"] = generation
    top_k = generation.get("topK", generation.get("top_k"))
    if type(top_k) is int:
        generation["topK"] = min(64, max(1, top_k))
        generation.pop("top_k", None)
    supports_penalties = not model.startswith(("gemini-3.6-", "gemini-3.7-", "gemini-3.8-", "gemini-4-"))
    for name, alias in (("frequencyPenalty", "frequency_penalty"), ("presencePenalty", "presence_penalty")):
        if not supports_penalties:
            generation.pop(name, None)
            generation.pop(alias, None)
            continue
        penalty = generation.get(name, generation.get(alias))
        if type(penalty) in (int, float):
            # Keep the upper bound below 2 even after conversion to float32.
            generation[name] = min(1.9999999, max(-2, penalty))
            generation.pop(alias, None)
    snake_thinking = generation.pop("thinking_config", None)
    thinking = generation.get("thinkingConfig", snake_thinking)
    if thinking is None:
        thinking = request.get("thinkingConfig", request.get("thinking_config"))
    if thinking is not None and not isinstance(thinking, dict):
        return
    thinking = canonical_thinking_config(thinking or {})

    # Gemini 3/4 use levels. An explicit client budget takes priority over
    # the suffix, but the legacy numeric field is not sent to Vertex.
    budget = thinking.pop("thinkingBudget", None)
    level = thinking.get("thinkingLevel")
    if isinstance(level, str) and level.strip():
        thinking["thinkingLevel"] = compatible_thinking_level(level, model)
    elif budget == 0:
        thinking["thinkingLevel"] = "LOW"
    elif budget is None and default_level:
        thinking["thinkingLevel"] = default_level
    thinking["includeThoughts"] = include_thoughts
    generation["thinkingConfig"] = thinking


def _payload(
    request: dict, stream_reply: bool, model: str, default_level: str | None, include_thoughts: bool,
) -> tuple[dict, bool, bool]:
    payload = {_ALIASES[key]: value for key, value in request.items() if key in _ALIASES}
    payload.update({key: value for key, value in request.items() if key in _REQUEST_FIELDS})
    ensure_user_ending(payload, model)
    _normalize_generation_config(payload, request, model, default_level, include_thoughts)
    if not stream_reply:
        return payload, False, False

    config = payload.get("toolConfig") or {}
    caller_mode = config.get("functionCallingConfig") or config.get("function_calling_config") or {}
    caller_streams_tools = caller_mode.get(
        "streamFunctionCallArguments", caller_mode.get("stream_function_call_arguments", False),
    )
    original = {"request": payload}
    wrapped = apply_anti_truncation(original)
    injected = wrapped is not original
    request = wrapped["request"]
    if injected:
        function_config = request["toolConfig"]["functionCallingConfig"]
        function_config.pop("stream_function_call_arguments", None)
        function_config["streamFunctionCallArguments"] = True

    parts = latest_user_text_parts(request)
    if parts and not has_current_input_tool_result(request):
        wrap_user_input_in_tool(wrapped, parts)
        request = wrapped["request"]
    instruction = request.get("systemInstruction") or {}
    system_parts = instruction.get("parts") or []
    if not any(part.get("text") == SHORT_THINKING_INSTRUCTION for part in system_parts):
        request["systemInstruction"] = {
            **instruction, "parts": [*system_parts, {"text": SHORT_THINKING_INSTRUCTION}],
        }
    return request, injected, caller_streams_tools is True


_ARGUMENT_PATH_SEGMENT = re.compile(
    r"""\.([^.\[\]]+)|\[(?:([0-9]+)|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'))\]"""
)


def _set_tool_argument(args: dict, path: str, value) -> None:
    keys = []
    end = 1
    for match in _ARGUMENT_PATH_SEGMENT.finditer(path, 1):
        if match.start() != end:
            raise ValueError("Invalid Vertex tool argument path")
        name, index, quoted = match.groups()
        if name is not None:
            keys.append(name)
        elif index is not None:
            keys.append(int(index))
        else:
            try:
                keys.append(literal_eval(quoted))
            except (ValueError, SyntaxError) as error:
                raise ValueError("Invalid Vertex tool argument path") from error
        end = match.end()
    if not path.startswith("$") or end != len(path) or not keys:
        raise ValueError("Invalid Vertex tool argument path")

    node = args
    for position, key in enumerate(keys):
        if isinstance(node, list) and isinstance(key, int):
            if key >= len(node):
                node.extend([None] * (key + 1 - len(node)))
        elif not isinstance(node, dict) or not isinstance(key, str):
            raise ValueError("Conflicting Vertex tool argument paths")
        if position == len(keys) - 1:
            node[key] = value
            return
        if (node[key] if isinstance(node, list) else node.get(key)) is None:
            node[key] = [] if isinstance(keys[position + 1], int) else {}
        node = node[key]


class _ClientToolCall:
    """Collect one client-owned tool call until its JSON arguments are complete."""

    def __init__(self):
        self.part = {}
        self.call = {}
        self.values = {}

    def add(self, part: dict, call: dict) -> dict | None:
        self.part.update({key: value for key, value in part.items() if key != "functionCall"})
        self.call.update({key: call[key] for key in ("name", "id", "args") if call.get(key)})
        for fragment in call.get("partialArgs") or []:
            path = fragment.get("jsonPath")
            if not isinstance(path, str):
                continue
            if "stringValue" in fragment:
                pieces = self.values.setdefault(path, [])
                if not isinstance(pieces, list) or not isinstance(fragment["stringValue"], str):
                    raise ValueError("Invalid Vertex tool argument fragment")
                pieces.append(fragment["stringValue"])
                continue
            for field in ("numberValue", "boolValue", "nullValue"):
                if field in fragment:
                    self.values[path] = None if field == "nullValue" else fragment[field]
                    break
        if call.get("willContinue"):
            return None
        if not self.call.get("args"):
            args = {}
            for path, value in self.values.items():
                _set_tool_argument(args, path, "".join(value) if isinstance(value, list) else value)
            self.call["args"] = args
        return {**self.part, "functionCall": self.call}


class _ReplyParts:
    """Stream reply text and keep client-owned function calls intact."""

    def __init__(self, unwrap_reply: bool, preserve_tool_fragments: bool):
        self.unwrap_reply = unwrap_reply
        self.preserve_tool_fragments = preserve_tool_fragments
        self.pending_replies = set()
        self.pending_tools = {}
        self.emitted = {}
        self.finished_candidates = set()

    @property
    def pending(self) -> bool:
        return bool(self.pending_replies or self.pending_tools)

    def convert(self, data: dict) -> dict | None:
        candidates = []
        for position, candidate in enumerate(data.get("candidates") or []):
            index = candidate.get("index", position)
            if candidate.get("finishReason"):
                self.finished_candidates.add(index)
            content = candidate.get("content") or {}
            parts = []
            for part in content.get("parts") or []:
                call = part.get("functionCall")
                if not isinstance(call, dict):
                    parts.append(part)
                    continue
                is_reply = self.unwrap_reply and (
                    call.get("name") == REPLY_TOOL_NAME
                    or (not call.get("name") and index in self.pending_replies)
                )
                if not is_reply:
                    fragmented = "partialArgs" in call or call.get("willContinue") or index in self.pending_tools
                    if self.preserve_tool_fragments or not fragmented:
                        parts.append(part)
                        continue
                    tool = self.pending_tools.get(index)
                    if tool is None:
                        tool = self.pending_tools[index] = _ClientToolCall()
                    completed = tool.add(part, call)
                    if completed is not None:
                        parts.append(completed)
                        del self.pending_tools[index]
                    continue

                text = "".join(
                    arg["stringValue"] for arg in call.get("partialArgs", [])
                    if arg.get("jsonPath") == "$.content" and isinstance(arg.get("stringValue"), str)
                )
                count_emitted = self.emitted.get(index, 0)
                complete = (call.get("args") or {}).get("content")
                if not text and isinstance(complete, str):
                    text = complete[count_emitted:]
                if text:
                    parts.append({"text": text})
                    self.emitted[index] = count_emitted + len(text)
                if call.get("willContinue"):
                    self.pending_replies.add(index)
                else:
                    self.pending_replies.discard(index)
                    self.emitted.pop(index, None)
            if parts or candidate.get("finishReason"):
                candidates.append({**candidate, "content": {**content, "parts": parts}})

        if not candidates and not data.get("usageMetadata") and not data.get("promptFeedback"):
            return None
        return {**data, "candidates": candidates}


def _error(status: int, message: str, headers=None) -> JSONResponse:
    message = re.sub(r"\b(?:express|tier)\b[ \t]*", "", message, flags=re.IGNORECASE | re.ASCII).strip()
    message = message or "Vertex request failed"
    return JSONResponse({"error": {"code": status, "message": message}}, status, headers=headers)


def _retry_after_seconds(value: str | None) -> float:
    if not value:
        return 0
    value = value.strip()
    try:
        if value.isascii() and value.isdigit():
            return float(value)
        return max(0, parsedate_to_datetime(value).timestamp() - time.time())
    except (TypeError, ValueError, OSError, OverflowError):
        return 0


async def _request(body: dict, streaming: bool, native: bool = False, *, collecting: bool = False):
    alias = body["model"]
    model, default_level = _model_and_level(alias)
    if model not in MODELS:
        yield _error(404, "Unknown Vertex Express model")
        return
    attempts = throttled = quota = exhausted = 0
    proxy_context = {}

    def finish(result):
        status = getattr(result, "status_code", 200)
        vertex_proxy_pool.record_result(proxy_context.get("proxy"), status)
        vertex_proxy_pool.record_usage(model, status, attempts, throttled, quota, exhausted)
        return result

    keys = await get_keys()
    key_ids = [key_id for key_id, entry in keys.items() if entry.get("project_id")]
    if not key_ids:
        yield finish(_error(503, "No Vertex API keys with a Project ID configured for the global endpoint"))
        return

    stream_reply = alias.startswith(STREAM_REPLY_PREFIX)
    check_empty = await get_empty_output_error_enabled()
    method = "streamGenerateContent" if streaming else "generateContent"
    payload, unwrap_reply, caller_streams_tools = _payload(
        body["request"], stream_reply, model, default_level, await get_return_thoughts_to_frontend(),
    )
    await _apply_safety_settings(payload)
    start = next(_key_cursor) % len(key_ids)
    max_attempts = await get_vertex_max_retry_credentials()
    count_keys = min(len(key_ids), max_attempts)
    attempt_keys = [key_ids[(start + i) % len(key_ids)] for i in range(count_keys)]
    del key_ids
    retries_per_key = await get_vertex_retries_per_key()
    retry_interval = await get_credential_retry_interval() if len(attempt_keys) > 1 or retries_per_key else 0
    remaining_keys = iter(attempt_keys)
    key_id = next(remaining_keys)
    retries = 0
    consecutive_429 = 0
    backoff_step = await get_vertex_429_backoff_step()
    gentle_retry = await get_config_value("vertex_429_gentle_retry", False) is True
    global_proxy = await get_proxy_config()
    timeout = httpx.Timeout(GENERATION_TIMEOUT_SECONDS, connect=10, pool=10)
    while key_id is not None:
        entry = keys[key_id]
        key = entry["key"]
        endpoint = GLOBAL_ENDPOINT.format(project_id=entry["project_id"])
        emitted = False
        proxy_context.clear()
        try:
            async with vertex_proxy_pool.stream(
                entry.get("proxy_url") or global_proxy, timeout, f"{endpoint}/{model}:{method}",
                proxy_context=proxy_context,
                json=payload, headers={"x-goog-api-key": key},
                params={"alt": "sse"} if streaming else None,
            ) as response:
                attempts += 1
                vertex_proxy_pool.observe_key(model, key_id, response.status_code)
                if not response.is_success:
                    status = response.status_code
                    retry_after = response.headers.get("Retry-After")
                    headers = {"Retry-After": retry_after} if retry_after else None
                    await response.aread()
                    retry_key = status in (401, 403, 404, 429)
                    details = []
                    try:
                        error = response.json()["error"]
                        message = str(error["message"]).replace(key, "[redacted]")
                        details = [d for d in error.get("details", []) if isinstance(d, dict)]
                        if status == 400:
                            retry_key = any(
                                item.get("reason") in ("API_KEY_INVALID", "API_KEY_EXPIRED")
                                for item in details
                            )
                    except (ValueError, TypeError, KeyError, IndexError):
                        message = f"Vertex Express returned HTTP {status}"
                    if status == 429:
                        throttled += 1
                        reason = message.lower()
                        if "quota exceeded" in reason or "quota metric" in reason or any(
                            d.get("@type") == "type.googleapis.com/google.rpc.QuotaFailure" for d in details
                        ):
                            quota += 1
                        elif "resource exhausted" in reason:
                            exhausted += 1
                        wait = _retry_after_seconds(retry_after)
                        for detail in details:
                            if detail.get("@type") == "type.googleapis.com/google.rpc.RetryInfo":
                                duration = str(detail.get("retryDelay", ""))
                                if re.fullmatch(r"[0-9]+(?:\.[0-9]+)?s", duration):
                                    wait = max(wait, float(duration[:-1]))
                    result = _error(status, message, headers)
                elif not streaming:
                    await response.aread()
                    data = response.json()
                    result = build_empty_model_output_response() if check_empty and is_empty_model_output_payload(data) else JSONResponse(data)
                    break
                else:
                    processor = _ReplyParts(unwrap_reply, native and caller_streams_tools) if stream_reply else None
                    has_output = not check_empty
                    initial_events = []
                    usage_metadata = {}
                    async for line in response.aiter_lines():
                        if not line.startswith("data:"):
                            continue
                        raw = line[5:].strip()
                        if raw == "[DONE]":
                            break
                        if not raw:
                            continue
                        data = json.loads(raw)
                        if not isinstance(data, dict):
                            raise ValueError("Invalid Vertex Express stream event")
                        if "error" in data:
                            emitted = True
                            yield finish(_error(502, "Vertex Express returned a stream error"))
                            return
                        if processor:
                            if isinstance(data.get("usageMetadata"), dict):
                                usage_metadata.update(data["usageMetadata"])
                            if not has_output:
                                reason = (data.get("promptFeedback") or {}).get("blockReason")
                                if reason and reason != "BLOCK_REASON_UNSPECIFIED":
                                    log.warning(f"[VERTEX] {model} 返回 promptFeedback.blockReason={reason}")
                                    message = f"Google Vertex 未返回候选回复（{reason}）"
                                    if reason == "PROHIBITED_CONTENT":
                                        message = "Google Vertex 因涉及儿童性虐待内容 / 涉未成年人色情与剥削材料（CSAM）未返回回复"
                                    emitted = True
                                    yield finish(_error(400, message))
                                    return
                            data = processor.convert(data)
                            if data is None:
                                continue
                            raw = json.dumps(data, ensure_ascii=False, separators=(",", ":"))
                        if not has_output and has_visible_model_output_payload(data):
                            has_output = True
                        event = f"data: {raw}\n\n".encode()
                        if not emitted:
                            initial_events.append(event)
                            if not has_visible_model_output_payload(data, include_thought=not collecting):
                                continue
                            emitted = True
                            for buffered in initial_events:
                                yield buffered
                            initial_events.clear()
                        else:
                            yield event
                    if not has_output:
                        log.warning(f"[VERTEX] {model} 流结束时没有返回可用内容")
                        emitted = True
                        yield finish(build_empty_model_output_response())
                        return
                    if processor and processor.pending:
                        for buffered in initial_events:
                            emitted = True
                            yield buffered
                        initial_events.clear()
                        unfinished = processor.pending_replies | processor.pending_tools.keys()
                        unfinished -= processor.finished_candidates
                        if unfinished:
                            final = {"candidates": [
                                {"index": index, "finishReason": "STOP"} for index in sorted(unfinished)
                            ]}
                            if usage_metadata:
                                final["usageMetadata"] = usage_metadata
                            emitted = True
                            yield f"data: {json.dumps(final)}\n\n".encode()
                    for buffered in initial_events:
                        emitted = True
                        yield buffered
                    emitted = True
                    yield finish(b"data: [DONE]\n\n")
                    return
        except PoolUnavailable as exc:
            result = _error(503, str(exc))
            break
        except (httpx.HTTPError, ValueError):
            status = 502
            result = _error(status, "Vertex Express connection or response error")
            retry_key = not emitted

        if not retry_key:
            break
        if status == 429 and gentle_retry and throttled >= 3:
            break
        if status == 429 and retries < retries_per_key:
            retries += 1
        else:
            key_id = next(remaining_keys, None)
            retries = 0
        if key_id is None:
            break
        delay = retry_interval
        if status == 429:
            delay += consecutive_429 * backoff_step
            delay = max(delay, wait)
            if gentle_retry:
                delay = max(delay, 2 ** (throttled - 1)) + uniform(0, 0.5)
            consecutive_429 += 1
            if delay > GENERATION_TIMEOUT_SECONDS:
                break
        else:
            consecutive_429 = 0
        if delay > 0:
            await asyncio.sleep(delay)
    yield finish(result)


def stream_request(body: dict, native: bool = False):
    return _request(body, streaming=True, native=native)


async def non_stream_request(body: dict):
    if body["model"].startswith(STREAM_REPLY_PREFIX):
        async with aclosing(_request(body, streaming=True, collecting=True)) as stream:
            # Vertex has already handled empty output and incomplete tool calls.
            return await collect_streaming_response(stream, check_empty_output=False)
    async with aclosing(_request(body, streaming=False)) as result:
        return await anext(result)
