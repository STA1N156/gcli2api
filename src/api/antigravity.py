"""Google Antigravity API client."""

import asyncio
import hashlib
import json
import time
import uuid
from contextlib import AsyncExitStack
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from fastapi import Response

from config import (
    get_antigravity_api_url,
    get_antigravity_stream2nostream,
    get_empty_output_error_enabled,
)
from log import log
from src.antigravity_concurrency import CoordinatorUnavailable
from src.api.empty_retry import retry_empty_response, retry_empty_stream
from src.api.empty_output import (
    EMPTY_MODEL_OUTPUT_MESSAGE,
    EMPTY_MODEL_OUTPUT_STATUS_CODE,
    build_empty_model_output_response,
    is_empty_model_output,
    stream_chunk_finishes_response,
    stream_chunk_has_visible_output,
)
from src.api.utils import (
    collect_streaming_response,
    get_retry_config,
    is_retryable_status,
    record_api_call_error,
    record_api_call_success,
    record_api_call_success_later,
    retry_limit_reached,
    rewrite_input_token_limit_response,
)
from src.credential_manager import credential_manager
from src.converter.anti_truncation import move_system_to_first_user
from src.converter.antigravity_fix import ensure_user_ending
from src.httpx_client import post_async, stream_post_async
from src.agy_transport import credential_http_options
from src.antigravity_identity import bind_request_identity, derive_session_ids, order_request, update_model_enums
from src.models import Model, model_to_dict
from src.session_affinity import extract_cache_session_key
from src.utils import get_antigravity_user_agent
from src.model_support import model_key
from src.storage_adapter import get_storage_adapter
from src.task_manager import create_managed_task


_RESOURCE_EXHAUSTED_MESSAGE = "Resource has been exhausted (e.g. check quota)."
_ANTIGRAVITY_CONTENT_POLICY_MESSAGE = "系统提示词中含有被标记内容，请清理后重试。"
_model_refresh_tasks = {}


def _generate_stable_session_id(request_payload, session_key=None, model=""):
    if session_key:
        digest = hashlib.sha256(str(session_key).encode()).digest()
        return f"-{int.from_bytes(digest[:8], 'big') & 0x7FFFFFFFFFFFFFFF}"
    session, _ = derive_session_ids(request_payload, model)
    return session or f"-{uuid.uuid4().int % 9_000_000_000_000_000_000}"


def _generate_request_id(model: str, request: Dict[str, Any], account_id=None) -> str:
    conversation, trajectory, step = bind_request_identity(request, model, account_id)
    return f"agent/{conversation}/{int(time.time() * 1000)}/{trajectory}/{step}"


async def wrap_cli_request(
    gemini_request: Dict[str, Any],
    model: str,
    project_id: str,
    session_key: Optional[str] = None,
    account_id: Optional[str] = None,
) -> Tuple[Dict[str, Any], str]:
    inner = ensure_user_ending(dict(gemini_request), model)
    if not inner.get("sessionId"):
        inner["sessionId"] = _generate_stable_session_id(inner, session_key, model)

    generation_config = dict(inner.get("generationConfig") or {})
    inner["generationConfig"] = generation_config

    from src.converter.antigravity_fix import _merge_function_tools, _canonicalize_system_instruction
    if isinstance(inner.get("tools"), list):
        inner["tools"] = _merge_function_tools(inner["tools"])
    if not inner.get("tools"):
        inner.pop("tools", None)
        inner.pop("toolConfig", None)
    if isinstance(inner.get("systemInstruction"), dict):
        inner["systemInstruction"] = _canonicalize_system_instruction(inner["systemInstruction"])

    request_id = _generate_request_id(model, inner, account_id)
    return (
        {
            "project": project_id,
            "requestId": request_id,
            "request": inner,
            "model": model,
            "userAgent": "antigravity",
            "requestType": "image_gen" if "image" in model.lower() else "agent" if inner.get("tools") else "chat",
        },
        request_id,
    )


def _sanitize_antigravity_headers(headers):
    allowed = {"traceparent", "tracestate", "x-cloud-trace-context", "x-goog-request-params", "x-goog-user-project", "x-request-id"}
    return {key: value for key, value in (headers or {}).items()
            if key.lower().startswith("x-b3-") or key.lower() in allowed}


def build_antigravity_headers(access_token: str) -> Dict[str, str]:
    return {
        "User-Agent": get_antigravity_user_agent(),
        "Authorization": f"Bearer {access_token}",
        "Content-Type": "application/json",
        "Accept-Encoding": "gzip",
    }


async def _get_valid_request_credential(
    model_name: str,
    session_key: Optional[str],
    attempted: Set[str],
    slots: AsyncExitStack,
) -> Optional[Tuple[str, str, str, dict]]:
    result = await slots.enter_async_context(credential_manager.generation_credential(
        model_name, session_key, attempted,
    ))
    if not result:
        return None
    filename, data = result
    attempted.add(filename)
    token = data.get("access_token") or data.get("token")
    return filename, token, data["project_id"], credential_http_options(data)


def _response_from_httpx(response) -> Response:
    headers = dict(response.headers)
    headers.pop("content-encoding", None)
    headers.pop("content-length", None)
    return Response(
        content=response.content,
        status_code=response.status_code,
        headers=headers,
    )


def _rewrite_resource_exhausted_response(response: Response) -> Response:
    """Rewrite the exact rejection for clients; prompt relocation handles its retry."""
    if response.status_code != 429:
        return response

    try:
        body = response.body or b""
        payload = json.loads(body)
        error = payload.get("error", {})
        if (
            not isinstance(error, dict)
            or error.get("status") != "RESOURCE_EXHAUSTED"
            or error.get("message") != _RESOURCE_EXHAUSTED_MESSAGE
        ):
            return response

        details = error.get("details") or []
        has_reset_time = any(
            isinstance(detail, dict)
            and isinstance(detail.get("metadata"), dict)
            and detail["metadata"].get("quotaResetTimeStamp")
            for detail in details
        )
        if has_reset_time:
            return response

        error["code"] = 400
        error["status"] = "INVALID_ARGUMENT"
        error["message"] = _ANTIGRAVITY_CONTENT_POLICY_MESSAGE
        headers = dict(response.headers)
        headers.pop("content-length", None)
        headers.pop("content-encoding", None)
        return Response(
            content=json.dumps(payload, ensure_ascii=False).encode("utf-8"),
            status_code=400,
            headers=headers,
            media_type="application/json",
        )
    except (TypeError, UnicodeDecodeError, json.JSONDecodeError):
        return response


async def _record_response_error(
    filename: str,
    model_name: str,
    status_code: int,
    error_text: str,
) -> None:
    if status_code == 404:
        storage = await get_storage_adapter()
        state = await storage.get_credential_state(filename, mode="antigravity")
        models = state.get("supported_models") or []
        if models:
            await storage.update_credential_state(filename, {
                "supported_models": [name for name in models if model_key(name) != model_key(model_name)]
            }, mode="antigravity")
        if filename not in _model_refresh_tasks:
            create_managed_task(refresh_credential_models(filename), name="refresh-account-models")
        return
    if status_code == 429:
        try:
            if json.loads(error_text).get("error", {}).get("message") == _RESOURCE_EXHAUSTED_MESSAGE:
                return
        except (ValueError, AttributeError):
            pass
    await record_api_call_error(
        credential_manager,
        filename,
        status_code,
        mode="antigravity",
        model_name=model_name,
        error_message=error_text,
    )


def _move_system_prompt_for_retry(body: Dict[str, Any], final_payload: Dict[str, Any]) -> bool:
    moved_request = move_system_to_first_user(final_payload["request"])
    if moved_request is final_payload["request"]:
        return False
    final_payload["request"] = moved_request
    # Persist the move if the outer loop subsequently retries an empty body.
    body["request"] = move_system_to_first_user(body["request"])
    log.info("[ANTIGRAVITY] 429重试：已将系统提示词移至首条用户消息")
    return True


def _scheduler_unavailable():
    return Response(
        content=json.dumps({"error": {"message": "AN 并发调度暂不可用"}}, ensure_ascii=False),
        status_code=503,
        media_type="application/json",
    )


@retry_empty_stream
async def stream_request(
    body: Dict[str, Any],
    native: bool = False,
    headers: Optional[Dict[str, str]] = None,
):
    """流式请求；失败时只选择本次尚未尝试的可用凭证。"""
    try:
        async with AsyncExitStack() as slots:
            model_name = body.get("model", "")
            session_key = extract_cache_session_key(body, headers)
            attempted: Set[str] = set()
            selected = await _get_valid_request_credential(
                model_name, session_key, attempted, slots
            )
            if not selected:
                yield Response(
                    content=json.dumps({"error": "当前无可用凭证"}),
                    status_code=500,
                    media_type="application/json",
                )
                return

            current_file, token, project_id, http_options = selected
            api_url = await get_antigravity_api_url()
            target_url = f"{api_url}/v1internal:streamGenerateContent?alt=sse"
            auth_headers = build_antigravity_headers(token)
            if headers:
                auth_headers.update(_sanitize_antigravity_headers(headers))
            auth_headers["Authorization"] = f"Bearer {token}"
            inner_request = body.get("request", body)
            final_payload, _ = await wrap_cli_request(
                inner_request, model_name, project_id, session_key=session_key,
                account_id=http_options.get("account_id"),
            )

            retry_config = await get_retry_config()
            empty_output_error_enabled = await get_empty_output_error_enabled()
            last_error: Optional[Response] = None
            refreshed_after_401: Set[str] = set()

            while True:
                success_recorded = False
                retry_current = False
                retry_same = False
                buffered_chunks = []
                completion = {"finished": set()}
                expected_candidates = final_payload["request"].get("generationConfig", {}).get("candidateCount", 1)
                upstream = stream_post_async(
                    url=target_url,
                    body=order_request(final_payload),
                    native=native,
                    headers=auth_headers,
                    **http_options,
                )
                try:
                    async for chunk in upstream:
                        if isinstance(chunk, Response):
                            error_text = (
                                chunk.body.decode("utf-8", errors="replace")
                                if isinstance(chunk.body, bytes)
                                else str(chunk.body)
                            )
                            log.warning(
                                "[ANTIGRAVITY STREAM] 上游返回 "
                                f"{chunk.status_code}: credential={current_file}, "
                                f"model={model_name}, "
                                f"request_id={final_payload.get('requestId', '')}"
                            )
                            if (
                                chunk.status_code == 401
                                and current_file not in refreshed_after_401
                            ):
                                refreshed_after_401.add(current_file)
                                refreshed = await credential_manager.refresh_credential(
                                    current_file, mode="antigravity"
                                )
                                if refreshed:
                                    refreshed_token = (
                                        refreshed.get("access_token")
                                        or refreshed.get("token")
                                    )
                                    refreshed_project = refreshed.get("project_id")
                                    if refreshed_token and refreshed_project:
                                        http_options = credential_http_options(refreshed)
                                        auth_headers["Authorization"] = (
                                            f"Bearer {refreshed_token}"
                                        )
                                        final_payload["project"] = refreshed_project
                                        final_payload["requestId"] = _generate_request_id(
                                            model_name, final_payload["request"], http_options.get("account_id")
                                        )
                                        retry_same = True
                                        break
                            client_chunk = rewrite_input_token_limit_response(
                                _rewrite_resource_exhausted_response(chunk)
                            )
                            if chunk.status_code == 429 and client_chunk is not chunk:
                                if success_recorded or not _move_system_prompt_for_retry(body, final_payload):
                                    yield client_chunk
                                    return
                                final_payload["requestId"] = _generate_request_id(model_name, final_payload["request"], http_options.get("account_id"))
                                retry_same = True
                                break
                            await _record_response_error(
                                current_file, model_name, chunk.status_code, error_text
                            )
                            if success_recorded or (chunk.status_code != 404 and not is_retryable_status(chunk.status_code)):
                                yield client_chunk
                                return
                            last_error = client_chunk
                            retry_current = True
                            break

                        response_complete = not native and stream_chunk_finishes_response(
                            chunk, completion, expected_candidates
                        )
                        if not success_recorded:
                            if empty_output_error_enabled:
                                buffered_chunks.append(chunk)
                                if not stream_chunk_has_visible_output(chunk):
                                    if response_complete:
                                        break
                                    continue
                            record_api_call_success_later(
                                credential_manager,
                                current_file,
                                mode="antigravity",
                                model_name=model_name,
                            )
                            success_recorded = True
                            if empty_output_error_enabled:
                                for buffered_chunk in buffered_chunks:
                                    yield buffered_chunk
                                buffered_chunks.clear()
                            else:
                                yield chunk
                        else:
                            yield chunk
                        if response_complete:
                            # Reuse healthy connections; bound peers that never close their stream.
                            try:
                                async with asyncio.timeout(0.1):
                                    async for _ in upstream:
                                        pass
                            except TimeoutError:
                                pass
                            break

                    if success_recorded:
                        return
                    if retry_same:
                        continue
                    if not retry_current:
                        if empty_output_error_enabled:
                            await record_api_call_error(
                                credential_manager,
                                current_file,
                                EMPTY_MODEL_OUTPUT_STATUS_CODE,
                                mode="antigravity",
                                model_name=model_name,
                                error_message=EMPTY_MODEL_OUTPUT_MESSAGE,
                            )
                            yield build_empty_model_output_response()
                        return
                except Exception as exc:
                    log.warning(
                        f"[ANTIGRAVITY STREAM] 请求异常，切换凭证: {current_file}: {exc}"
                    )
                finally:
                    await upstream.aclose()

                await slots.aclose()
                if retry_limit_reached(retry_config, len(attempted)):
                    yield last_error or Response(
                        content=json.dumps({"error": "请求失败，已达到凭证尝试上限"}),
                        status_code=500,
                        media_type="application/json",
                    )
                    return
                if retry_config["retry_interval"] > 0:
                    await asyncio.sleep(retry_config["retry_interval"])
                selected = await _get_valid_request_credential(
                    model_name, session_key, attempted, slots
                )
                if not selected:
                    yield last_error or Response(
                        content=json.dumps({"error": "没有更多可用凭证"}),
                        status_code=500,
                        media_type="application/json",
                    )
                    return
                current_file, token, project_id, http_options = selected
                auth_headers["Authorization"] = f"Bearer {token}"
                final_payload["project"] = project_id
                final_payload["requestId"] = _generate_request_id(model_name, final_payload["request"], http_options.get("account_id"))
    except CoordinatorUnavailable:
        yield _scheduler_unavailable()


@retry_empty_response
async def non_stream_request(
    body: Dict[str, Any],
    headers: Optional[Dict[str, str]] = None,
) -> Response:
    if await get_antigravity_stream2nostream():
        return await collect_streaming_response(
            stream_request(body=body, native=False, headers=headers)
        )

    try:
        async with AsyncExitStack() as slots:
            model_name = body.get("model", "")
            session_key = extract_cache_session_key(body, headers)
            attempted: Set[str] = set()
            selected = await _get_valid_request_credential(
                model_name, session_key, attempted, slots
            )
            if not selected:
                return Response(
                    content=json.dumps({"error": "当前无可用凭证"}),
                    status_code=500,
                    media_type="application/json",
                )

            current_file, token, project_id, http_options = selected
            api_url = await get_antigravity_api_url()
            target_url = f"{api_url}/v1internal:generateContent"
            auth_headers = build_antigravity_headers(token)
            if headers:
                auth_headers.update(_sanitize_antigravity_headers(headers))
            auth_headers["Authorization"] = f"Bearer {token}"
            inner_request = body.get("request", body)
            final_payload, _ = await wrap_cli_request(
                inner_request, model_name, project_id, session_key=session_key,
                account_id=http_options.get("account_id"),
            )

            retry_config = await get_retry_config()
            empty_output_error_enabled = await get_empty_output_error_enabled()
            last_error: Optional[Response] = None
            refreshed_after_401: Set[str] = set()

            while True:
                try:
                    response = await post_async(
                        url=target_url,
                        json=order_request(final_payload),
                        headers=auth_headers,
                        **http_options,
                    )
                    if response.status_code == 200:
                        if empty_output_error_enabled and is_empty_model_output(
                            response.content
                        ):
                            await record_api_call_error(
                                credential_manager,
                                current_file,
                                EMPTY_MODEL_OUTPUT_STATUS_CODE,
                                mode="antigravity",
                                model_name=model_name,
                                error_message=EMPTY_MODEL_OUTPUT_MESSAGE,
                            )
                            return build_empty_model_output_response()
                        await record_api_call_success(
                            credential_manager,
                            current_file,
                            mode="antigravity",
                            model_name=model_name,
                        )
                        return _response_from_httpx(response)

                    if (
                        response.status_code == 401
                        and current_file not in refreshed_after_401
                    ):
                        refreshed_after_401.add(current_file)
                        refreshed = await credential_manager.refresh_credential(
                            current_file, mode="antigravity"
                        )
                        if refreshed:
                            refreshed_token = (
                                refreshed.get("access_token") or refreshed.get("token")
                            )
                            refreshed_project = refreshed.get("project_id")
                            if refreshed_token and refreshed_project:
                                http_options = credential_http_options(refreshed)
                                auth_headers["Authorization"] = f"Bearer {refreshed_token}"
                                final_payload["project"] = refreshed_project
                                final_payload["requestId"] = _generate_request_id(model_name, final_payload["request"], http_options.get("account_id"))
                                continue

                    error_text = getattr(response, "text", "") or ""
                    original_error = _response_from_httpx(response)
                    last_error = rewrite_input_token_limit_response(
                        _rewrite_resource_exhausted_response(original_error)
                    )
                    log.warning(
                        f"[ANTIGRAVITY] 上游返回 {response.status_code}: "
                        f"credential={current_file}, model={model_name}, "
                        f"request_id={final_payload.get('requestId', '')}"
                    )
                    if response.status_code == 429 and last_error is not original_error:
                        if not _move_system_prompt_for_retry(body, final_payload):
                            return last_error
                        final_payload["requestId"] = _generate_request_id(model_name, final_payload["request"], http_options.get("account_id"))
                        continue
                    await _record_response_error(
                        current_file, model_name, response.status_code, error_text
                    )
                    if response.status_code != 404 and not is_retryable_status(response.status_code):
                        return last_error
                except Exception as exc:
                    log.warning(
                        f"[ANTIGRAVITY] 请求异常，切换凭证: {current_file}: {exc}"
                    )

                await slots.aclose()
                if retry_limit_reached(retry_config, len(attempted)):
                    return last_error or Response(
                        content=json.dumps({"error": "请求失败，已达到凭证尝试上限"}),
                        status_code=500,
                        media_type="application/json",
                    )
                if retry_config["retry_interval"] > 0:
                    await asyncio.sleep(retry_config["retry_interval"])
                selected = await _get_valid_request_credential(
                    model_name, session_key, attempted, slots
                )
                if not selected:
                    return last_error or Response(
                        content=json.dumps({"error": "没有更多可用凭证"}),
                        status_code=500,
                        media_type="application/json",
                    )
                current_file, token, project_id, http_options = selected
                auth_headers["Authorization"] = f"Bearer {token}"
                final_payload["project"] = project_id
                final_payload["requestId"] = _generate_request_id(model_name, final_payload["request"], http_options.get("account_id"))
    except CoordinatorUnavailable:
        return _scheduler_unavailable()


async def _refresh_credential_models(filename):
    storage = await get_storage_adapter()
    credential_data = await storage.get_credential(filename, mode="antigravity")
    if not credential_data:
        return None
    if await credential_manager._should_refresh_token(credential_data):
        credential_data = await credential_manager.refresh_credential(filename, mode="antigravity")
    if not credential_data:
        return None
    token = credential_data.get("access_token") or credential_data.get("token")
    if not token:
        return None
    try:
        api_url = await get_antigravity_api_url()
        response = await post_async(
            url=f"{api_url}/v1internal:fetchAvailableModels",
            json={"project": credential_data.get("project_id") or ""},
            headers=build_antigravity_headers(token),
            **credential_http_options(credential_data),
        )
        if response.status_code != 200:
            log.warning(f"[ANTIGRAVITY] Model refresh failed for {filename}: {response.status_code}")
            return None
        models = response.json().get("models")
        if not isinstance(models, dict):
            return None
        update_model_enums(models)
        names = sorted(models)
        if not await storage.update_credential_state(filename, {"supported_models": names}, mode="antigravity"):
            return None
        return names
    except Exception as exc:
        log.warning(f"[ANTIGRAVITY] Model refresh failed for {filename}: {exc}")
        return None


async def refresh_credential_models(filename):
    task = _model_refresh_tasks.get(filename)
    if task is None:
        task = create_managed_task(_refresh_credential_models(filename), name="fetch-account-models")
        _model_refresh_tasks[filename] = task
        task.add_done_callback(lambda done: _model_refresh_tasks.pop(filename, None)
                               if _model_refresh_tasks.get(filename) is done else None)
    return await asyncio.shield(task)


async def fetch_available_models() -> List[Dict[str, Any]]:
    result = await credential_manager.get_valid_credential(mode="antigravity")
    if not result:
        return []
    filename, credential_data = result
    token = credential_data.get("access_token") or credential_data.get("token")
    if not token:
        log.error(f"[ANTIGRAVITY] No access token in credential: {filename}")
        return []

    try:
        api_url = await get_antigravity_api_url()
        response = await post_async(
            url=f"{api_url}/v1internal:fetchAvailableModels",
            json={"project": credential_data.get("project_id") or ""},
            headers=build_antigravity_headers(token),
            **credential_http_options(credential_data),
        )
        if response.status_code != 200:
            log.error(
                f"[ANTIGRAVITY] Failed to fetch models ({response.status_code})"
            )
            return []

        data = response.json()
        models = data.get("models", {})
        update_model_enums(models)
        timestamp = int(datetime.now(timezone.utc).timestamp())
        result_models = [
            model_to_dict(
                Model(
                    id=model_id,
                    object="model",
                    created=timestamp,
                    owned_by="google",
                )
            )
            for model_id in models
        ]
        if "claude-sonnet-4-6" in models:
            result_models.append(
                model_to_dict(
                    Model(
                        id="claude-sonnet-4-6-thinking",
                        object="model",
                        created=timestamp,
                        owned_by="google",
                    )
                )
            )
        if "claude-opus-4-6-thinking" in models:
            result_models.append(
                model_to_dict(
                    Model(
                        id="claude-opus-4-6",
                        object="model",
                        created=timestamp,
                        owned_by="google",
                    )
                )
            )
        return result_models
    except Exception as exc:
        log.error(f"[ANTIGRAVITY] Failed to fetch models: {exc}")
        return []
