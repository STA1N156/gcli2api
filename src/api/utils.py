"""
Base API Client - 共用的 API 客户端基础功能
提供错误记录和重试配置等共同功能
"""

import json
import time
from datetime import datetime, timezone
from itertools import groupby
from typing import Any, Dict, Optional

from fastapi import Response

from config import (
    get_credential_retry_interval,
    get_credential_retry_limit_enabled,
    get_empty_output_error_enabled,
    get_max_retry_credentials,
)
from log import log
from src.api.empty_output import build_empty_model_output_response, is_empty_model_output_payload
from src.credential_manager import CredentialManager
from src.task_manager import create_managed_task


RETRYABLE_STATUS_CODES = {401, 402, 403, 404, 408, 429, 500, 502, 503, 504}


def is_retryable_status(status_code: int) -> bool:
    return status_code in RETRYABLE_STATUS_CODES


def rewrite_input_token_limit_response(response: Response) -> Response:
    """只替换指定 400 的客户端提示，保留上游错误码和其他信息。"""
    if response.status_code != 400:
        return response
    try:
        payload = json.loads(response.body)
    except (TypeError, ValueError):
        return response
    error = payload.get("error") if isinstance(payload, dict) else None
    if not isinstance(error, dict) or error.get("message") != (
        "The input token count exceeds the maximum number of tokens allowed 131072."
    ):
        return response
    error["message"] = "预设或其他内容被谷歌拦截，并试图路由至降智模型，已帮您拦截降智路由，请自行排查预设或其他内容"
    headers = dict(response.headers)
    headers.pop("content-length", None)
    headers.pop("content-encoding", None)
    return Response(
        content=json.dumps(payload, ensure_ascii=False),
        status_code=400,
        headers=headers,
        media_type="application/json",
    )


# ==================== 重试配置获取 ====================

async def get_retry_config() -> Dict[str, Any]:
    """未开启限制时遍历全部可用凭证；开启后限制总尝试凭证数。"""
    limit_enabled = await get_credential_retry_limit_enabled()
    return {
        "max_credentials": await get_max_retry_credentials()
        if limit_enabled
        else 0,
        "retry_interval": await get_credential_retry_interval(),
    }


def retry_limit_reached(retry_config: Dict[str, Any], attempted_count: int) -> bool:
    maximum = int(retry_config.get("max_credentials", 0) or 0)
    return maximum > 0 and attempted_count >= maximum


# ==================== API调用结果记录 ====================

async def record_api_call_success(
    credential_manager: CredentialManager,
    credential_name: str,
    mode: str = "antigravity",
    model_name: Optional[str] = None,
    observed_at: Optional[float] = None,
) -> None:
    """
    记录API调用成功
    
    Args:
        credential_manager: 凭证管理器实例
        credential_name: 凭证名称
        mode: 模式（antigravity）
        model_name: 模型名称（用于模型级CD）
    """
    if credential_manager and credential_name:
        await credential_manager.record_api_call_result(
            credential_name, True, mode=mode, model_name=model_name,
            observed_at=observed_at,
        )


def record_api_call_success_later(credential_manager, credential_name, *, mode, model_name):
    """Record the first output without blocking streaming; retain its event time."""
    return create_managed_task(
        record_api_call_success(
            credential_manager, credential_name, mode=mode, model_name=model_name,
            observed_at=time.time(),
        ),
        name="record-credential-success",
    )


async def record_api_call_error(
    credential_manager: CredentialManager,
    credential_name: str,
    status_code: int,
    cooldown_until: Optional[float] = None,
    mode: str = "antigravity",
    model_name: Optional[str] = None,
    error_message: Optional[str] = None
) -> None:
    """
    记录API调用错误

    Args:
        credential_manager: 凭证管理器实例
        credential_name: 凭证名称
        status_code: HTTP状态码
        cooldown_until: 冷却截止时间（Unix时间戳）
        mode: 模式（antigravity）
        model_name: 模型名称（用于模型级CD）
        error_message: 错误信息（可选）
    """
    if credential_manager and credential_name:
        if cooldown_until is None and model_name:
            if status_code in (429, 503) and error_message:
                cooldown_until = await parse_and_log_cooldown(
                    error_message, mode=mode
                )
            if cooldown_until is None:
                cooldown_seconds = {
                    401: 24 * 60 * 60,
                    402: 12 * 60 * 60,
                    403: 12 * 60 * 60,
                    404: 12 * 60 * 60,
                    408: 60,
                    429: 5,
                    500: 5,
                    502: 60,
                    503: 5,
                    504: 60,
                }.get(status_code)
                if cooldown_seconds:
                    cooldown_until = time.time() + cooldown_seconds

        await credential_manager.record_api_call_result(
            credential_name,
            False,
            status_code,
            cooldown_until=cooldown_until,
            mode=mode,
            model_name=model_name,
            error_message=error_message
        )


# ==================== 429错误处理 ====================

async def parse_and_log_cooldown(
    error_text: str,
    mode: str = "antigravity"
) -> Optional[float]:
    """
    解析并记录冷却时间

    Args:
        error_text: 错误响应文本
        mode: 模式（antigravity）

    Returns:
        冷却截止时间（Unix时间戳），如果解析失败则返回None
    """
    try:
        error_data = json.loads(error_text)
        cooldown_until = parse_quota_reset_timestamp(error_data, mode=mode)
        if cooldown_until:
            log.info(
                f"[{mode.upper()}] 检测到quota冷却时间: "
                f"{datetime.fromtimestamp(cooldown_until, timezone.utc).isoformat()}"
            )
            return cooldown_until
    except Exception as parse_err:
        log.debug(f"[{mode.upper()}] Failed to parse cooldown time: {parse_err}")
    return None


# ==================== 流式响应收集 ====================

def _text_chunk_kind(part: dict) -> str | None:
    if isinstance(part.get("text"), str) and part.keys() <= {"text", "thought"}:
        return "thought" if part.get("thought") else "text"
    return None


async def collect_streaming_response(stream_generator, *, check_empty_output: bool = True) -> Response:
    """Collect Gemini SSE events into a non-streaming response."""
    merged_response = {}
    candidates_by_index = {}
    line_count = 0
    empty_output_error_enabled = check_empty_output and await get_empty_output_error_enabled()

    try:
        async for line in stream_generator:
            line_count += 1
            if isinstance(line, Response):
                return line
            if isinstance(line, bytes):
                line = line.decode("utf-8", errors="ignore")
            if not isinstance(line, str) or not line.startswith("data: "):
                continue

            raw = line[6:].strip()
            if raw == "[DONE]":
                break
            try:
                chunk = json.loads(raw)
            except ValueError:
                continue
            if not isinstance(chunk, dict):
                continue

            response = chunk.get("response") or chunk
            if not isinstance(response, dict):
                continue
            merged_response.update({
                key: value for key, value in response.items()
                if key not in ("candidates", "usageMetadata", "error")
            })
            usage = response.get("usageMetadata")
            if isinstance(usage, dict) and usage:
                merged_response.setdefault("usageMetadata", {}).update(usage)

            for position, incoming in enumerate(response.get("candidates") or []):
                if not isinstance(incoming, dict):
                    continue
                index = incoming.get("index", position)
                if type(index) is not int:
                    index = position
                candidate = candidates_by_index.get(index)
                if candidate is None:
                    candidate = {"content": {"role": "model", "parts": []}}
                    candidates_by_index[index] = candidate
                candidate.update({key: value for key, value in incoming.items() if key != "content"})
                content = incoming.get("content")
                if isinstance(content, dict):
                    candidate["content"].update({key: value for key, value in content.items() if key != "parts"})
                    candidate["content"]["parts"].extend(
                        part for part in content.get("parts") or [] if isinstance(part, dict)
                    )

    except Exception as error:
        log.error(f"[STREAM COLLECTOR] Error collecting stream after {line_count} lines: {error}")
        return Response(
            content=json.dumps({"error": f"收集流式响应失败: {error}"}),
            status_code=500,
            media_type="application/json",
        )

    candidates = []
    for _, candidate in sorted(candidates_by_index.items()):
        content = candidate["content"]
        merged_parts = []
        for kind, group in groupby(content["parts"], key=_text_chunk_kind):
            if kind is None:
                merged_parts.extend(group)
            else:
                part = {"text": "".join(chunk["text"] for chunk in group)}
                if kind == "thought":
                    part["thought"] = True
                merged_parts.append(part)
        content["parts"] = merged_parts
        candidates.append(candidate)
    if candidates or "promptFeedback" not in merged_response:
        merged_response["candidates"] = candidates

    if empty_output_error_enabled and is_empty_model_output_payload(merged_response):
        log.warning("[STREAM COLLECTOR] Collected stream contains empty model output")
        return build_empty_model_output_response()

    return Response(
        content=json.dumps(merged_response, ensure_ascii=False).encode("utf-8"),
        status_code=200,
        media_type="application/json",
    )


ANTIGRAVITY_RESOURCE_EXHAUSTED_COOLDOWN_SECONDS = 20


def parse_quota_reset_timestamp(
    error_response: dict,
    mode: str = "antigravity",
) -> Optional[float]:
    """
    从Google API错误响应中提取quota重置时间戳

    Args:
        error_response: Google API返回的错误响应字典
        mode: 请求模式

    Returns:
        Unix时间戳（秒），如果无法解析则返回None

    示例错误响应:
    {
      "error": {
        "code": 429,
        "message": "You have exhausted your capacity...",
        "status": "RESOURCE_EXHAUSTED",
        "details": [
          {
            "@type": "type.googleapis.com/google.rpc.ErrorInfo",
            "reason": "QUOTA_EXHAUSTED",
            "metadata": {
              "quotaResetTimeStamp": "2025-11-30T14:57:24Z",
              "quotaResetDelay": "13h19m1.20964964s"
            }
          }
        ]
      }
    }
    """
    try:
        error_obj = error_response.get("error", {})
        details = error_obj.get("details", [])
        is_generic_resource_exhausted = (
            error_obj.get("status") == "RESOURCE_EXHAUSTED"
            and error_obj.get("message") == "Resource has been exhausted (e.g. check quota)."
        )

        for detail in details:
            if detail.get("@type") == "type.googleapis.com/google.rpc.ErrorInfo":
                reset_timestamp_str = detail.get("metadata", {}).get("quotaResetTimeStamp")

                if reset_timestamp_str:
                    if reset_timestamp_str.endswith("Z"):
                        reset_timestamp_str = reset_timestamp_str.replace("Z", "+00:00")

                    reset_dt = datetime.fromisoformat(reset_timestamp_str)
                    if reset_dt.tzinfo is None:
                        reset_dt = reset_dt.replace(tzinfo=timezone.utc)

                    return reset_dt.astimezone(timezone.utc).timestamp()

        # 精准匹配且没有恢复时间时，使用短暂默认冷却
        if is_generic_resource_exhausted:
            return time.time() + ANTIGRAVITY_RESOURCE_EXHAUSTED_COOLDOWN_SECONDS

        return None

    except Exception:
        return None
