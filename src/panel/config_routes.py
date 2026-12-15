"""
配置路由模块 - 处理 /config/* 相关的HTTP请求
"""

from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse, Response

import config
from src.api.vertex import KEY_PREFIX as VERTEX_KEY_PREFIX
from src.antigravity_concurrency import (
    DEFAULT_LIMIT, LIMIT_KEY, MAX_LIMIT, CoordinatorUnavailable, antigravity_concurrency,
)
from log import log
from src.keeplive import keepalive_service
from src.models import ConfigSaveRequest
from src.storage_adapter import get_storage_adapter
from src.utils import verify_panel_token
from src.router.request_capture import (
    build_request_capture_zip,
    get_request_capture_status,
    start_request_capture,
    stop_request_capture,
)
from .utils import get_env_locked_keys


# 创建路由器
router = APIRouter(prefix="/config", tags=["config"])

_REMOVED_CREDENTIAL_POLICY_KEYS = {
    "code_assist_endpoint",
    "resource_manager_api_url",
    "service_usage_api_url",
    "auto_ban_enabled",
    "auto_ban_error_codes",
    "calls_per_rotation",
    "retry_429_enabled",
    "retry_429_max_retries",
    "retry_429_interval",
}


def _is_removed_empty_output_retry_key(key: str) -> bool:
    return "empty_output" in key and key.endswith("_max_retries")


def _is_removed_credential_policy_key(key: str) -> bool:
    return key in _REMOVED_CREDENTIAL_POLICY_KEYS


@router.get("/get")
async def get_config(token: str = Depends(verify_panel_token)):
    """获取当前配置"""
    try:
        # 多 Worker 下每次打开设置都从共享存储读取最新配置
        await config.reload_config()

        # 读取当前配置（包括环境变量和TOML文件中的配置）
        current_config = {}

        # 基础配置
        current_config["credentials_dir"] = await config.get_credentials_dir()
        current_config["proxy"] = await config.get_proxy_config() or ""

        # 代理端点配置
        current_config["oauth_proxy_url"] = await config.get_oauth_proxy_url()
        current_config["googleapis_proxy_url"] = await config.get_googleapis_proxy_url()
        current_config["antigravity_api_url"] = await config.get_antigravity_api_url()

        # 凭证重试与粘性配置
        current_config["max_retry_credentials"] = await config.get_max_retry_credentials()
        current_config["credential_retry_limit_enabled"] = await config.get_credential_retry_limit_enabled()
        current_config["credential_retry_interval"] = await config.get_credential_retry_interval()
        current_config["session_affinity_enabled"] = await config.get_session_affinity_enabled()
        current_config["session_affinity_ttl_seconds"] = await config.get_session_affinity_ttl_seconds()
        current_config["empty_output_error_enabled"] = await config.get_empty_output_error_enabled()
        current_config["request_capture_status"] = await get_request_capture_status()
        # 抗截断配置

        # 兼容性配置
        current_config["compatibility_mode_enabled"] = await config.get_compatibility_mode_enabled()

        # 思维链返回配置
        current_config["return_thoughts_to_frontend"] = await config.get_return_thoughts_to_frontend()

        # Antigravity流式转非流式配置
        current_config["antigravity_stream2nostream"] = await config.get_antigravity_stream2nostream()

        # 保活配置
        current_config["keepalive_url"] = await config.get_keepalive_url()
        current_config["keepalive_interval"] = await config.get_keepalive_interval()

        # 服务器配置
        current_config["host"] = await config.get_server_host()
        current_config["port"] = await config.get_server_port()
        current_config["api_password"] = await config.get_api_password()
        current_config["panel_password"] = await config.get_panel_password()
        current_config["password"] = await config.get_server_password()

        # 从存储系统读取配置
        storage_adapter = await get_storage_adapter()
        storage_config = await storage_adapter.get_all_config()

        # 获取环境变量锁定的配置键
        env_locked_keys = get_env_locked_keys()

        # 合并存储系统配置（不覆盖环境变量）
        for key, value in storage_config.items():
            if (
                key.startswith(VERTEX_KEY_PREFIX)
                or _is_removed_empty_output_retry_key(key)
                or _is_removed_credential_policy_key(key)
            ):
                continue
            if key not in env_locked_keys:
                current_config[key] = value

        current_config["empty_output_error_enabled"] = await config.get_empty_output_error_enabled()
        current_config["request_capture_status"] = await get_request_capture_status()
        current_config["vertex_max_retry_credentials"] = await config.get_vertex_max_retry_credentials()
        current_config["vertex_retries_per_key"] = await config.get_vertex_retries_per_key()
        current_config["vertex_429_backoff_step"] = await config.get_vertex_429_backoff_step()
        current_config.setdefault(LIMIT_KEY, DEFAULT_LIMIT)

        return JSONResponse(content={"config": current_config, "env_locked": list(env_locked_keys)})

    except Exception as e:
        log.error(f"获取配置失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.post("/save")
async def save_config(request: ConfigSaveRequest, token: str = Depends(verify_panel_token)):
    """保存配置"""
    try:

        new_config = request.config

        log.debug(f"收到的配置数据: {list(new_config.keys())}")
        log.debug(f"收到的password值: {new_config.get('password', 'NOT_FOUND')}")

        # 验证配置项
        for key in list(new_config):
            if (
                _is_removed_empty_output_retry_key(key)
                or _is_removed_credential_policy_key(key)
            ):
                new_config.pop(key, None)

        if "max_retry_credentials" in new_config:
            if (
                not isinstance(new_config["max_retry_credentials"], int)
                or new_config["max_retry_credentials"] < 1
            ):
                raise HTTPException(status_code=400, detail="最多尝试凭证数必须是大于0的整数")

        if "vertex_max_retry_credentials" in new_config:
            attempts = new_config["vertex_max_retry_credentials"]
            if type(attempts) is not int or attempts < 1:
                raise HTTPException(status_code=400, detail="Vertex 最多尝试 Key 数必须是大于 0 的整数")

        if "vertex_retries_per_key" in new_config:
            retries = new_config["vertex_retries_per_key"]
            if type(retries) is not int or retries < 0:
                raise HTTPException(status_code=400, detail="Vertex 单 Key 重试上限必须是非负整数")

        if "vertex_429_backoff_step" in new_config:
            step = new_config["vertex_429_backoff_step"]
            if type(step) not in (int, float) or not 0 <= step <= 10:
                raise HTTPException(status_code=400, detail="Vertex 429 等待增量须在 0–10 秒之间")

        if "credential_retry_limit_enabled" in new_config:
            if not isinstance(new_config["credential_retry_limit_enabled"], bool):
                raise HTTPException(status_code=400, detail="凭证尝试上限开关必须是布尔值")

        if "session_affinity_enabled" in new_config:
            if not isinstance(new_config["session_affinity_enabled"], bool):
                raise HTTPException(status_code=400, detail="粘性会话开关必须是布尔值")

        if "session_affinity_ttl_seconds" in new_config:
            ttl = new_config["session_affinity_ttl_seconds"]
            if not isinstance(ttl, int) or ttl < 60 or ttl > 604800:
                raise HTTPException(
                    status_code=400,
                    detail="粘性会话有效期必须是60-604800秒之间的整数",
                )

        # 验证新的配置项
        if "credential_retry_interval" in new_config:
            try:
                interval = float(new_config["credential_retry_interval"])
                if interval < 0.01 or interval > 10:
                    raise HTTPException(status_code=400, detail="切换凭证间隔必须在0.01-10秒之间")
            except (ValueError, TypeError):
                raise HTTPException(status_code=400, detail="切换凭证间隔必须是有效的数字")

        if "empty_output_error_enabled" in new_config:
            if not isinstance(new_config["empty_output_error_enabled"], bool):
                raise HTTPException(status_code=400, detail="空回报错开关必须是布尔值")

        if "compatibility_mode_enabled" in new_config:
            if not isinstance(new_config["compatibility_mode_enabled"], bool):
                raise HTTPException(status_code=400, detail="兼容性模式开关必须是布尔值")

        if "return_thoughts_to_frontend" in new_config:
            if not isinstance(new_config["return_thoughts_to_frontend"], bool):
                raise HTTPException(status_code=400, detail="思维链返回开关必须是布尔值")

        if "antigravity_stream2nostream" in new_config:
            if not isinstance(new_config["antigravity_stream2nostream"], bool):
                raise HTTPException(status_code=400, detail="Antigravity流式转非流式开关必须是布尔值")

        # 验证保活配置
        if "keepalive_url" in new_config:
            if not isinstance(new_config["keepalive_url"], str):
                raise HTTPException(status_code=400, detail="保活URL必须是字符串")

        if "keepalive_interval" in new_config:
            try:
                interval = int(new_config["keepalive_interval"])
                if interval < 5 or interval > 86400:
                    raise HTTPException(status_code=400, detail="保活间隔必须在 5-86400 秒之间")
                new_config["keepalive_interval"] = interval
            except (ValueError, TypeError):
                raise HTTPException(status_code=400, detail="保活间隔必须是有效整数")
        # 验证服务器配置
        if "host" in new_config:
            if not isinstance(new_config["host"], str) or not new_config["host"].strip():
                raise HTTPException(status_code=400, detail="服务器主机地址不能为空")

        if "port" in new_config:
            if (
                not isinstance(new_config["port"], int)
                or new_config["port"] < 1
                or new_config["port"] > 65535
            ):
                raise HTTPException(status_code=400, detail="端口号必须是1-65535之间的整数")

        if "api_password" in new_config:
            if not isinstance(new_config["api_password"], str):
                raise HTTPException(status_code=400, detail="API访问密码必须是字符串")

        if "panel_password" in new_config:
            if not isinstance(new_config["panel_password"], str):
                raise HTTPException(status_code=400, detail="控制面板密码必须是字符串")

        if "password" in new_config:
            if not isinstance(new_config["password"], str):
                raise HTTPException(status_code=400, detail="访问密码必须是字符串")

        if LIMIT_KEY in new_config:
            limit = new_config[LIMIT_KEY]
            if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
                raise HTTPException(status_code=400, detail=f"AN 单账号并发上限必须是 1–{MAX_LIMIT} 的整数")
            try:
                await antigravity_concurrency.configure(limit)
            except CoordinatorUnavailable as exc:
                raise HTTPException(status_code=503, detail=str(exc)) from exc

        # 获取环境变量锁定的配置键
        env_locked_keys = get_env_locked_keys()

        # 直接使用存储适配器保存配置
        storage_adapter = await get_storage_adapter()
        for key in _REMOVED_CREDENTIAL_POLICY_KEYS:
            await storage_adapter.delete_config(key)
        for key, value in new_config.items():
            if key != LIMIT_KEY and key not in env_locked_keys and not key.startswith(VERTEX_KEY_PREFIX):
                await storage_adapter.set_config(key, value)
                if key in ("password", "api_password", "panel_password"):
                    log.debug(f"设置{key}字段为: {value}")

        # 重新加载配置缓存（关键！）
        await config.reload_config()

        # 如果保活相关配置发生变化，立即重启保活服务
        keepalive_keys = {"keepalive_url", "keepalive_interval"}
        if keepalive_keys & set(new_config.keys()):
            try:
                await keepalive_service.restart()
            except Exception as e:
                log.warning(f"重启保活服务失败: {e}")

        # 验证保存后的结果
        test_api_password = await config.get_api_password()
        test_panel_password = await config.get_panel_password()
        test_password = await config.get_server_password()
        log.debug(f"保存后立即读取的API密码: {test_api_password}")
        log.debug(f"保存后立即读取的面板密码: {test_panel_password}")
        log.debug(f"保存后立即读取的通用密码: {test_password}")

        # 构建响应消息
        response_data = {
            "message": "配置保存成功",
            "saved_config": {k: v for k, v in new_config.items() if k not in env_locked_keys},
        }

        return JSONResponse(content=response_data)

    except HTTPException:
        raise
    except Exception as e:
        log.error(f"保存配置失败: {e}")
        raise HTTPException(status_code=500, detail=str(e))


@router.get("/request-capture/status")
async def get_request_capture_task_status(token: str = Depends(verify_panel_token)):
    """获取请求体捕捉任务状态。"""
    return JSONResponse(content={"status": await get_request_capture_status()})


@router.post("/request-capture/start")
async def start_request_capture_task(payload: dict[str, Any], token: str = Depends(verify_panel_token)):
    """开始一次请求体捕捉任务。"""
    try:
        capture_type = str(payload.get("capture_type", "400"))
        target_count = int(payload.get("target_count", 3))
        state = await start_request_capture(capture_type, target_count)
        return JSONResponse(content={"status": state})
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


@router.post("/request-capture/stop")
async def stop_request_capture_task(token: str = Depends(verify_panel_token)):
    """停止当前请求体捕捉任务。"""
    return JSONResponse(content={"status": await stop_request_capture()})


@router.get("/request-capture/download")
async def download_request_capture_task(token: str = Depends(verify_panel_token)):
    """下载当前请求体捕捉任务的 zip。"""
    try:
        content, filename = await build_request_capture_zip()
    except FileNotFoundError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc

    return Response(
        content=content,
        media_type="application/zip",
        headers={"Content-Disposition": f'attachment; filename="{filename}"'},
    )
