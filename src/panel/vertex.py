"""Panel management of Vertex credentials and safety filters."""

import hashlib
import re

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, SecretStr, StrictBool

from config import reload_config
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


router = APIRouter(prefix="/vertex", dependencies=[Depends(verify_panel_token)])


class ProjectInput(BaseModel):
    project_id: str


class KeyInput(ProjectInput):
    key: SecretStr


@router.get("/keys")
async def list_keys():
    return {
        "keys": [
            {"id": key_id, "suffix": entry["key"][-4:], "project_id": entry.get("project_id", "")}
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


async def _save_key(key_id: str, key: str, project_id: str):
    project_id = project_id.strip()
    if not re.fullmatch(r"(?:[a-z][a-z0-9-]{4,28}[a-z0-9]|[0-9]{6,20})", project_id):
        raise HTTPException(400, "请输入有效的 Google Cloud Project ID 或项目编号")
    storage = await get_storage_adapter()
    if not await storage.set_config(KEY_PREFIX + key_id, {"key": key, "project_id": project_id}):
        raise HTTPException(500, "无法保存 Vertex API Key")
    await reload_config()
    return await list_keys()


@router.post("/keys")
async def add_key(request: KeyInput):
    key = request.key.get_secret_value().strip()
    if not re.fullmatch(r"[A-Za-z0-9._-]{16,256}", key):
        raise HTTPException(400, "请输入有效格式的 Vertex API Key")
    key_id = hashlib.sha256(key.encode()).hexdigest()
    return await _save_key(key_id, key, request.project_id)


@router.patch("/keys/{key_id}")
async def set_project(key_id: str, request: ProjectInput):
    await reload_config()
    entry = (await get_keys()).get(key_id)
    if entry is None:
        raise HTTPException(404, "Vertex API Key 不存在")
    return await _save_key(key_id, entry["key"], request.project_id)


@router.delete("/keys/{key_id}")
async def remove_key(key_id: str):
    if not re.fullmatch(r"[0-9a-f]{64}", key_id):
        raise HTTPException(404, "Vertex Express API Key 不存在")
    storage = await get_storage_adapter()
    if not await storage.delete_config(KEY_PREFIX + key_id):
        raise HTTPException(500, "无法删除 Vertex Express API Key")
    await reload_config()
    return await list_keys()
