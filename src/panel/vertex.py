"""Panel management of Vertex credentials and safety filters."""

import hashlib
import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, SecretStr, StrictBool

from config import reload_config
from src.agy_transport import normalize_proxy_url
from src.api.vertex import (
    KEY_PREFIX,
    SAFETY_CATEGORIES,
    SAFETY_FILTERS_CONFIG_KEY,
    get_keys,
    get_safety_filters,
    model_ids,
)
from src.storage_adapter import get_storage_adapter
from src.utils import verify_panel_token
from src.vertex_proxy_pool import vertex_proxy_pool


router = APIRouter(prefix="/vertex", dependencies=[Depends(verify_panel_token)])


class ProjectInput(BaseModel):
    project_id: str
    proxy_url: SecretStr | None = None


class KeyInput(ProjectInput):
    key: SecretStr


@router.get("/usage")
async def usage(minutes: int = 60):
    if minutes not in (15, 60, 1440):
        raise HTTPException(400, "统计时段须为 15、60 或 1440 分钟")
    return await vertex_proxy_pool.usage(minutes)


@router.get("/keys")
async def list_keys():
    return {
        "keys": [
            {
                "id": key_id,
                "suffix": entry["key"][-4:],
                "project_id": entry.get("project_id", ""),
                "has_proxy": bool(entry.get("proxy_url")),
            }
            for key_id, entry in (await get_keys()).items()
        ],
        "models": await model_ids(),
        "safety_filters": await get_safety_filters(),
    }


@router.put("/safety-settings")
async def save_safety_settings(filters: dict[str, StrictBool]):
    if filters.keys() - SAFETY_CATEGORIES:
        raise HTTPException(400, "未知的 Vertex 安全过滤类别")
    settings = {category: filters.get(category, False) for category in SAFETY_CATEGORIES}
    storage = await get_storage_adapter()
    if not await storage.set_config(SAFETY_FILTERS_CONFIG_KEY, settings):
        raise HTTPException(500, "无法保存 Vertex 安全过滤设置")
    await reload_config()
    return {"safety_filters": settings}


async def _save_key(key_id: str, key: str, request: ProjectInput):
    project_id = request.project_id.strip()
    if not re.fullmatch(r"(?:[a-z][a-z0-9-]{4,28}[a-z0-9]|[0-9]{6,20})", project_id):
        raise HTTPException(400, "请输入有效的 Google Cloud Project ID 或项目编号")
    if request.proxy_url is None:
        proxy_url = (await get_keys()).get(key_id, {}).get("proxy_url", "")
    else:
        try:
            proxy_url = normalize_proxy_url(request.proxy_url.get_secret_value())
            if proxy_url == "direct":
                raise ValueError("留空使用全局代理，或填写专属代理地址")
        except ValueError as exc:
            raise HTTPException(400, detail=str(exc)) from None
    entry = {"key": key, "project_id": project_id}
    if proxy_url:
        entry["proxy_url"] = proxy_url
    storage = await get_storage_adapter()
    if not await storage.set_config(KEY_PREFIX + key_id, entry):
        raise HTTPException(500, "无法保存 Vertex API Key")
    await reload_config()
    return await list_keys()


@router.post("/keys")
async def add_key(request: KeyInput):
    key = request.key.get_secret_value().strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{16,256}", key):
        raise HTTPException(400, "请输入有效格式的 Vertex API Key")
    key_id = hashlib.sha256(key.encode()).hexdigest()
    return await _save_key(key_id, key, request)


@router.patch("/keys/{key_id}")
async def set_project(key_id: str, request: ProjectInput):
    await reload_config()
    entry = (await get_keys()).get(key_id)
    if entry is None:
        raise HTTPException(404, "Vertex API Key 不存在")
    return await _save_key(key_id, entry["key"], request)


@router.delete("/keys/{key_id}")
async def remove_key(key_id: str):
    if not re.fullmatch(r"[0-9a-f]{64}", key_id):
        raise HTTPException(404, "Vertex API Key 不存在")
    storage = await get_storage_adapter()
    if not await storage.delete_config(KEY_PREFIX + key_id):
        raise HTTPException(500, "无法删除 Vertex API Key")
    await reload_config()
    return await list_keys()
