"""
Anthropic Router - Handles Anthropic/Claude format API requests via Antigravity
通过Antigravity处理Anthropic/Claude格式请求的路由模块
"""

import sys
from pathlib import Path

# 添加项目根目录到Python路径
project_root = Path(__file__).resolve().parent.parent.parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

# 标准库
import json

# 第三方库
from contextlib import aclosing

from fastapi import APIRouter, Depends, HTTPException, Request
from fastapi.responses import JSONResponse

# 本地模块 - 配置和日志
from config import get_api_password
from log import log
from src.api import antigravity, vertex
from src.converter.image_input import ImageInputError

# 本地模块 - 工具和认证
from src.utils import (
    get_base_model_from_feature_model,
    is_anti_truncation_model,
    authenticate_bearer,
)

# 本地模块 - 基础路由工具
from src.router.hi_check import is_health_check_request, create_health_check_response
from src.router.stream_passthrough import (
    build_streaming_response_or_error,
    prepend_async_item,
    read_first_async_item,
)

# 本地模块 - 数据模型
from src.router.anthropic_request import parse_anthropic_messages_request
from src.session_affinity import extract_cache_session_key

# 本地模块 - 任务管理
from src.task_manager import create_managed_task

# 本地模块 - Token估算
from src.token_estimator import estimate_input_tokens


# ==================== 路由器初始化 ====================

router = APIRouter()


# ==================== API 路由 ====================

@router.post("/antigravity/v1/messages")
async def messages(
    request: Request,
    _token: str = Depends(authenticate_bearer)
):
    """
    处理Anthropic/Claude格式的消息请求（流式和非流式）

    Args:
        claude_request: Anthropic/Claude格式的请求体
        token: Bearer认证令牌
    """
    normalized_dict = await parse_anthropic_messages_request(request)
    model_name = normalized_dict["model"]

    log.debug(f"[ANTIGRAVITY-ANTHROPIC] Request for model: {model_name}")

    # 健康检查
    if not vertex.is_vertex_model(model_name) and is_health_check_request(normalized_dict, format="anthropic"):
        response = create_health_check_response(format="anthropic")
        return JSONResponse(content=response)

    # 处理模型名称和功能检测
    use_vertex = vertex.is_vertex_model(model_name)
    backend = vertex if use_vertex else antigravity
    use_anti_truncation = not use_vertex and is_anti_truncation_model(model_name)
    real_model = vertex.base_model(model_name) if use_vertex else get_base_model_from_feature_model(model_name)

    response_model = model_name if use_vertex else real_model

    # 获取流式标志
    is_streaming = bool(normalized_dict.get("stream", False))

    # 对于抗截断模型的非流式请求，后端会使用工具正文抗截断并收集为非流式响应
    if use_anti_truncation and not is_streaming:
        log.info("非流式请求启用抗截断，将收集工具正文后返回完整响应")

    # 更新模型名为真实模型名
    normalized_dict["model"] = real_model

    # 转换为 Gemini 格式 (使用 converter)
    from src.converter.anthropic2gemini import anthropic_to_gemini_request
    gemini_dict = await anthropic_to_gemini_request(normalized_dict)

    # anthropic_to_gemini_request 不包含 model 字段，需要手动添加
    gemini_dict["model"] = real_model

    # 规范化 Gemini 请求 (使用 antigravity 模式)
    from src.converter.antigravity_fix import normalize_antigravity_request
    try:
        if not use_vertex:
            gemini_dict = await normalize_antigravity_request(gemini_dict)
    except ImageInputError as exc:
        raise HTTPException(status_code=400, detail=f"Invalid image input: {exc}") from exc

    # 准备API请求格式 - 提取model并将其他字段放入request中
    cache_session_key = extract_cache_session_key(normalized_dict, request.headers, gemini_request=gemini_dict)
    upstream_model = gemini_dict.pop("model")
    api_request = {
        "model": response_model if use_vertex else upstream_model,
        "request": gemini_dict,
        "cache_session_key": cache_session_key
    }

    # ========== 非流式请求 ==========
    if not is_streaming:
        if use_anti_truncation:
            from src.router.anti_truncation import collect_anti_truncation_response

            response = await collect_anti_truncation_response(api_request, backend.stream_request)
        else:
            # 调用 API 层的非流式请求
            response = await backend.non_stream_request(body=api_request)

        # 检查响应状态码
        status_code = getattr(response, "status_code", 200)

        # 提取响应体
        if hasattr(response, "body"):
            response_body = response.body.decode() if isinstance(response.body, bytes) else response.body
        elif hasattr(response, "content"):
            response_body = response.content.decode() if isinstance(response.content, bytes) else response.content
        else:
            response_body = str(response)

        try:
            gemini_response = json.loads(response_body)
        except Exception as e:
            log.error(f"Failed to parse Gemini response: {e}")
            raise HTTPException(status_code=500, detail="Response parsing failed")

        # 转换为 Anthropic 格式
        from src.converter.anthropic2gemini import gemini_to_anthropic_response
        anthropic_response = gemini_to_anthropic_response(
            gemini_response,
            response_model,
            status_code
        )

        return JSONResponse(content=anthropic_response, status_code=status_code)

    # ========== 流式请求 ==========

    # 流式和非流式抗截断共用工具正文转换。
    async def stream_generator():
        from fastapi import Response
        from src.converter.anthropic2gemini import gemini_stream_to_anthropic_stream

        # 调用 API 层的流式请求（不使用 native 模式）
        if use_anti_truncation:
            from src.router.anti_truncation import anti_truncation_gemini_stream

            stream_gen = anti_truncation_gemini_stream(api_request, backend.stream_request)
        else:
            stream_gen = backend.stream_request(body=api_request, native=False)
        async with aclosing(stream_gen):
            try:
                first_chunk = await read_first_async_item(stream_gen)
            except StopAsyncIteration:
                return

            if isinstance(first_chunk, Response):
                yield first_chunk
                return

            # 包装流式生成器以处理错误响应
            async def gemini_chunk_wrapper():
                async for chunk in prepend_async_item(first_chunk, stream_gen):
                    # 检查是否是Response对象（错误情况）
                    if isinstance(chunk, Response):
                        # 错误响应，不进行转换，直接传递
                        try:
                            error_content = chunk.body if isinstance(chunk.body, bytes) else (chunk.body or b'').encode('utf-8')
                            gemini_error = json.loads(error_content.decode('utf-8'))
                            from src.converter.anthropic2gemini import gemini_to_anthropic_response
                            anthropic_error = gemini_to_anthropic_response(
                                gemini_error,
                                response_model,
                                chunk.status_code
                            )
                            yield f"data: {json.dumps(anthropic_error)}\n\n".encode('utf-8')
                        except Exception:
                            yield f"data: {json.dumps({'type': 'error', 'error': {'type': 'api_error', 'message': 'Stream error'}})}\n\n".encode('utf-8')
                        yield b"data: [DONE]\n\n"
                        return
                    else:
                        # 确保是bytes类型
                        if isinstance(chunk, str):
                            yield chunk.encode('utf-8')
                        else:
                            yield chunk

            # 使用转换器处理整个流
            async for anthropic_chunk in gemini_stream_to_anthropic_stream(
                gemini_chunk_wrapper(),
                response_model,
                200
            ):
                if anthropic_chunk:
                    yield anthropic_chunk

    return await build_streaming_response_or_error(stream_generator())


@router.post("/antigravity/v1/messages/count_tokens")
async def count_tokens(
    request: Request,
    _token: str = Depends(authenticate_bearer)
):
    """
    处理Anthropic格式的token计数请求
    
    Args:
        request: FastAPI请求对象
        _token: Bearer认证令牌（由Depends验证）
    
    Returns:
        JSONResponse: 包含input_tokens的响应
    """
    try:
        payload = await request.json()
    except Exception as e:
        return JSONResponse(
            status_code=400,
            content={"type": "error", "error": {"type": "invalid_request_error", "message": f"JSON 解析失败: {str(e)}"}}
        )

    if not isinstance(payload, dict):
        return JSONResponse(
            status_code=400,
            content={"type": "error", "error": {"type": "invalid_request_error", "message": "请求体必须为 JSON object"}}
        )

    if not payload.get("model") or not isinstance(payload.get("messages"), list):
        return JSONResponse(
            status_code=400,
            content={"type": "error", "error": {"type": "invalid_request_error", "message": "缺少必填字段：model / messages"}}
        )

    try:
        client_host = request.client.host if request.client else "unknown"
        client_port = request.client.port if request.client else "unknown"
    except Exception:
        client_host = "unknown"
        client_port = "unknown"

    thinking_present = "thinking" in payload
    thinking_value = payload.get("thinking")
    thinking_summary = None
    if thinking_present:
        if isinstance(thinking_value, dict):
            thinking_summary = {
                "type": thinking_value.get("type"),
                "budget_tokens": thinking_value.get("budget_tokens"),
            }
        else:
            thinking_summary = thinking_value

    user_agent = request.headers.get("user-agent", "")
    log.info(
        f"[ANTIGRAVITY-ANTHROPIC] /messages/count_tokens 收到请求: client={client_host}:{client_port}, "
        f"model={payload.get('model')}, messages={len(payload.get('messages') or [])}, "
        f"thinking_present={thinking_present}, thinking={thinking_summary}, ua={user_agent}"
    )

    # 简单估算
    input_tokens = 0
    try:
        input_tokens = estimate_input_tokens(payload)
    except Exception as e:
        log.error(f"[ANTIGRAVITY-ANTHROPIC] token 估算失败: {e}")

    return JSONResponse(content={"input_tokens": input_tokens})


# ==================== 测试代码 ====================
