"""Credential-safe management endpoints for the shared Vertex proxy pool."""

from typing import Annotated

from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel, Field, SecretStr

from src.utils import verify_panel_token
from src.vertex_proxy_pool import vertex_proxy_pool

router = APIRouter(prefix="/vertex/proxy-pool", dependencies=[Depends(verify_panel_token)])


class ImportInput(BaseModel):
    text: SecretStr
    replace: bool = False


class SettingsInput(BaseModel):
    enabled: bool | None = None
    interval_seconds: int | None = Field(default=None, ge=10, le=86400)
    block_after_requests: int | None = Field(default=None, ge=1, le=1000000, strict=True)
    block_failure_percent: float | None = Field(default=None, ge=0, le=100, allow_inf_nan=False)


class DeleteInput(BaseModel):
    ids: list[Annotated[int, Field(strict=True, ge=1)]] = Field(min_length=1, max_length=10000)


@router.get("")
async def status(page: int = Query(1, ge=1, le=200)):
    return await vertex_proxy_pool.status(page)


@router.post("/import")
async def import_proxies(body: ImportInput):
    text = body.text.get_secret_value()
    if len(text) > 4_000_000:
        raise HTTPException(400, "代理清单过大")
    try:
        added = await vertex_proxy_pool.import_proxies(text, body.replace)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return {"added": added}


@router.put("")
async def settings(body: SettingsInput):
    try:
        await vertex_proxy_pool.configure(body.enabled, body.interval_seconds, body.block_after_requests, body.block_failure_percent)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from None
    return await vertex_proxy_pool.status()


@router.post("/rotate")
async def rotate():
    await vertex_proxy_pool.rotate()
    return await vertex_proxy_pool.status()


@router.post("/delete")
async def delete_proxies(body: DeleteInput):
    return {"deleted": await vertex_proxy_pool.delete_proxies(body.ids)}


@router.post("/reset-stats")
async def reset_stats():
    await vertex_proxy_pool.reset_stats()
    return await vertex_proxy_pool.status()
