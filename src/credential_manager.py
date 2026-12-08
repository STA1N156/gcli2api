"""
凭证管理器
"""

import asyncio
import hashlib
import os
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Set, Tuple

from config import (
    get_antigravity_api_url,
    get_session_affinity_enabled,
    get_session_affinity_ttl_seconds,
)
from log import log
from src.antigravity_concurrency import antigravity_concurrency
from src.google_oauth_api import Credentials, fetch_project_id_and_tier, get_user_email
from src.credential_identity import normalize_email
from src.model_cooldown import has_active_model_cooldown
from src.model_support import supports_model
from src.storage_adapter import get_storage_adapter
from src.subscription import normalize_subscription_tier
from src.task_manager import create_managed_task

SESSION_BINDING_MAX_ENTRIES = int(os.getenv("SESSION_BINDING_MAX_ENTRIES", "50000"))
SESSION_BINDING_PRUNE_INTERVAL_SECONDS = 60
SESSION_BINDING_CACHE_SECONDS = 10
SESSION_BINDING_RENEW_SECONDS = 60
ROUND_ROBIN_MAX_KEYS = 4096
GENERATION_CANDIDATES_TTL = 1.0


class CredentialManager:
    """
    统一凭证管理器
    所有存储操作通过storage_adapter进行
    """

    def __init__(self):
        # 核心状态
        self._initialized = False
        self._storage_adapter = None
        self._session_bindings: Dict[str, Tuple[str, float, float]] = {}
        self._session_renewals: Dict[str, asyncio.Task] = {}
        self._round_robin_cursors: Dict[str, int] = {}
        self._generation_states = {}
        self._generation_models = {}
        self._generation_expires = 0.0
        self._generation_lock = asyncio.Lock()
        self._generation_cursor = os.getpid()
        self._session_lock = asyncio.Lock()
        self._last_session_prune = 0.0

        # 并发控制（简化）
        # 后端数据库自行处理并发，credential_manager 不再使用本地锁

    async def _ensure_initialized(self):
        """确保管理器已初始化（内部使用）"""
        if not self._initialized or self._storage_adapter is None:
            await self.initialize()

    async def initialize(self):
        """初始化凭证管理器"""
        if self._initialized and self._storage_adapter is not None:
            return

        # 初始化统一存储适配器
        self._storage_adapter = await get_storage_adapter()
        self._initialized = True

    async def close(self):
        """清理资源"""
        log.debug("Closing credential manager...")
        if self._session_renewals:
            await asyncio.gather(*list(self._session_renewals.values()), return_exceptions=True)
        self._initialized = False
        log.debug("Credential manager closed")

    def _session_binding_key(
        self, mode: str, model_name: Optional[str], session_key: Optional[str]
    ) -> Optional[str]:
        if not session_key:
            return None
        return f"{mode}:{model_name or ''}:{session_key}"

    def _session_log_id(self, binding_key: str) -> str:
        return hashlib.sha256(binding_key.encode("utf-8")).hexdigest()[:12]

    def _shared_session_binding_key(self, binding_key: str) -> str:
        return hashlib.sha256(binding_key.encode("utf-8")).hexdigest()

    def _prune_session_bindings_locked(self, now: float) -> None:
        if (
            now - self._last_session_prune < SESSION_BINDING_PRUNE_INTERVAL_SECONDS
            and len(self._session_bindings) <= SESSION_BINDING_MAX_ENTRIES
        ):
            return

        self._last_session_prune = now
        for key, (_, expires_at, renew_at) in list(self._session_bindings.items()):
            if max(expires_at, renew_at) <= now:
                self._session_bindings.pop(key, None)

        overflow = len(self._session_bindings) - SESSION_BINDING_MAX_ENTRIES
        if overflow > 0:
            for key in list(self._session_bindings)[:overflow]:
                self._session_bindings.pop(key, None)

    async def _get_session_binding(self, binding_key: str, ttl_seconds: int) -> Optional[str]:
        now = time.time()
        async with self._session_lock:
            binding = self._session_bindings.get(binding_key)
            if binding and binding[1] > now:
                return binding[0]
        binding = await self._storage_adapter.get_session_binding(
            self._shared_session_binding_key(binding_key), now
        )
        async with self._session_lock:
            self._prune_session_bindings_locked(now)
            if binding:
                filename, expires_at, updated_at = binding
                self._session_bindings[binding_key] = (
                    filename, min(expires_at, now + SESSION_BINDING_CACHE_SECONDS),
                    updated_at + min(SESSION_BINDING_RENEW_SECONDS, ttl_seconds / 2),
                )
            else:
                self._session_bindings.pop(binding_key, None)
        return binding[0] if binding else None

    async def _renew_session_binding(self, binding_key, filename, expires_at, renew_before, entry):
        saved = False
        try:
            saved = await self._storage_adapter.renew_session_binding(
                self._shared_session_binding_key(binding_key), filename, expires_at, renew_before
            )
        except Exception as exc:
            log.warning(f"Session renewal deferred: {type(exc).__name__}")
        finally:
            self._session_renewals.pop(binding_key, None)
            if not saved:
                async with self._session_lock:
                    if self._session_bindings.get(binding_key) == entry:
                        self._session_bindings.pop(binding_key, None)

    async def _remember_session_binding(
        self, binding_key: Optional[str], filename: str, ttl_seconds: int,
    ) -> None:
        if not binding_key or not filename or SESSION_BINDING_MAX_ENTRIES <= 0:
            return
        now = time.time()
        filename = os.path.basename(filename)
        interval = min(SESSION_BINDING_RENEW_SECONDS, ttl_seconds / 2)
        expires_at = now + ttl_seconds
        async with self._session_lock:
            previous = self._session_bindings.get(binding_key)
            same_account = previous is not None and previous[0] == filename
            if same_account and (previous[2] > now or binding_key in self._session_renewals):
                return
            entry = (filename, previous[1] if same_account else min(expires_at, now + SESSION_BINDING_CACHE_SECONDS),
                     now + interval)
            self._prune_session_bindings_locked(now)
            self._session_bindings[binding_key] = entry
            if same_account:
                self._session_renewals[binding_key] = create_managed_task(
                    self._renew_session_binding(binding_key, filename, expires_at, now - interval, entry),
                    name="renew-session-binding",
                )
                return

        saved = False
        try:
            saved = await self._storage_adapter.set_session_binding(
                self._shared_session_binding_key(binding_key), filename, expires_at
            )
        finally:
            if not saved:
                async with self._session_lock:
                    if self._session_bindings.get(binding_key) == entry:
                        self._session_bindings.pop(binding_key, None)

    async def _forget_session_binding(
        self,
        binding_key: Optional[str],
        expected_filename: Optional[str] = None,
    ) -> None:
        if not binding_key:
            return
        expected_filename = (
            os.path.basename(expected_filename) if expected_filename else None
        )
        shared_delete = getattr(self._storage_adapter, "delete_session_binding", None)
        if callable(shared_delete):
            await shared_delete(
                self._shared_session_binding_key(binding_key), expected_filename
            )
        async with self._session_lock:
            local = self._session_bindings.get(binding_key)
            if expected_filename is None or (local and local[0] == expected_filename):
                self._session_bindings.pop(binding_key, None)

    async def _get_bound_credential_if_available(
        self,
        filename: str,
        *,
        mode: str,
        model_name: Optional[str],
        exclude_credentials: Set[str],
    ) -> Optional[Tuple[str, Dict[str, Any]]]:
        if os.path.basename(filename) in exclude_credentials:
            return None

        result = await self._storage_adapter.get_credential_with_state(filename, mode=mode)
        if result is None:
            return None
        credential_data, state = result
        if not self._credential_state_allows_model(
            state, mode=mode, model_name=model_name
        ):
            return None

        credential_data["enable_credit"] = bool(state.get("enable_credit", False))

        return os.path.basename(filename), credential_data

    def _credential_state_allows_model(
        self,
        state: Dict[str, Any],
        *,
        mode: str,
        model_name: Optional[str],
    ) -> bool:
        if state.get("disabled"):
            return False

        if has_active_model_cooldown(state.get("model_cooldowns"), model_name, mode=mode):
            return False


        return mode != "antigravity" or supports_model(state.get("supported_models"), model_name) is not False

    def _partition_credential_candidates(self, states, mode, model_name, excluded):
        matched, unknown = [], []
        for filename, state in states.items():
            name = os.path.basename(filename)
            if name in excluded or not self._credential_state_allows_model(
                state, mode=mode, model_name=model_name
            ):
                continue
            group = matched if mode != "antigravity" or not model_name or state.get("supported_models") else unknown
            group.append(name)
        return matched, unknown

    async def _get_available_credential(
        self, *, mode: str, model_name: Optional[str], exclude_credentials: Set[str],
        session_fallback_key: Optional[str] = None,
        selection_state: Optional[Dict[str, Any]] = None,
    ) -> Optional[Tuple[str, Dict[str, Any]]]:
        selection_state = {} if selection_state is None else selection_state
        if "candidates" not in selection_state:
            states = await self._storage_adapter.get_all_credential_states(mode=mode)
            matched, unknown = self._partition_credential_candidates(states, mode, model_name, exclude_credentials)
            candidates = matched or unknown
            if session_fallback_key:
                candidates.sort(key=lambda filename: (
                    hashlib.sha256(f"{session_fallback_key}\0{filename}".encode("utf-8")).digest(), filename
                ), reverse=True)
            else:
                candidates.sort()
                if candidates:
                    cursor_key = f"{mode}:{(model_name or '').strip().lower()}"
                    async with self._session_lock:
                        if cursor_key not in self._round_robin_cursors and len(self._round_robin_cursors) >= ROUND_ROBIN_MAX_KEYS:
                            self._round_robin_cursors.clear()
                        start = self._round_robin_cursors.get(cursor_key, 0) % len(candidates)
                        self._round_robin_cursors[cursor_key] = start + 1
                    candidates = candidates[start:] + candidates[:start]
            # Try unprobed accounts only after all confirmed matches are exhausted.
            fallback = sorted(unknown) if matched else []
            selection_state.update(candidates=candidates + fallback, position=0)
        candidates = selection_state["candidates"]
        while selection_state["position"] < len(candidates):
            filename = candidates[selection_state["position"]]
            selection_state["position"] += 1
            result = await self._get_bound_credential_if_available(
                filename, mode=mode, model_name=model_name, exclude_credentials=exclude_credentials,
            )
            if result is not None:
                return result
        return None

    async def _generation_candidates(self, model_name):
        if time.monotonic() >= self._generation_expires:
            async with self._generation_lock:
                if time.monotonic() >= self._generation_expires:
                    self._generation_states = await self._storage_adapter.get_all_credential_states(mode="antigravity")
                    self._generation_models.clear()
                    self._generation_expires = time.monotonic() + GENERATION_CANDIDATES_TTL
        if model_name not in self._generation_models:
            matched, unknown = self._partition_credential_candidates(
                self._generation_states, "antigravity", model_name, (),
            )
            if len(self._generation_models) >= ROUND_ROBIN_MAX_KEYS:
                self._generation_models.clear()
            matches = tuple(sorted(matched))
            candidates = matches + tuple(sorted(unknown))
            self._generation_models[model_name] = (matches or candidates, candidates)
        return self._generation_models[model_name]

    @asynccontextmanager
    async def generation_credential(self, model_name, session_key, attempted):
        await self._ensure_initialized()
        mode = "antigravity"
        binding_key = None
        bound = None
        ttl = 0
        if session_key and await get_session_affinity_enabled():
            binding_key = self._session_binding_key(mode, model_name, session_key)
            ttl = await get_session_affinity_ttl_seconds()
            bound = await self._get_session_binding(binding_key, ttl)

        excluded = set(attempted)
        preferred = bound if bound not in excluded else None
        candidates = None
        if not preferred:
            first_choices, candidates = await self._generation_candidates(model_name)
            if first_choices:
                self._generation_cursor += 1
                start = self._generation_cursor % len(first_choices)
                preferred = first_choices[start]
                if preferred in excluded:
                    preferred = None
        if preferred:
            async with antigravity_concurrency.slot(preferred, wait=False) as filename:
                if filename:
                    result = await self._load_generation_credential(filename, model_name, binding_key, ttl)
                    if result:
                        yield result
                        return
                    excluded.add(filename)

        if candidates is None:
            _, candidates = await self._generation_candidates(model_name)
        if excluded:
            candidates = tuple(name for name in candidates if name not in excluded)
        replacement_binding = None if bound in candidates else binding_key
        while candidates:
            async with antigravity_concurrency.slot(candidates, preferred=preferred, model=model_name) as filename:
                selected_binding = binding_key if filename == bound else replacement_binding
                result = await self._load_generation_credential(filename, model_name, selected_binding, ttl)
                if result:
                    yield result
                    return
            if filename == bound:
                replacement_binding = binding_key
            candidates = tuple(name for name in candidates if name != filename)
        yield None

    async def _load_generation_credential(self, filename, model_name, binding_key, ttl):
        result = await self._get_bound_credential_if_available(
            filename, mode="antigravity", model_name=model_name, exclude_credentials=set(),
        )
        if result:
            _, data = result
            if await self._should_refresh_token(data):
                data = await self._refresh_token(data, filename, mode="antigravity")
            if data:
                token = data.get("access_token") or data.get("token")
                if token and data.get("project_id"):
                    await self._remember_session_binding(binding_key, filename, ttl)
                    return filename, data
                log.warning(f"[ANTIGRAVITY] 禁用缺少令牌或项目 ID 的凭证: {filename}")
                await self.set_cred_disabled(filename, True, mode="antigravity")
        await self._forget_session_binding(binding_key, filename)
        return None

    async def get_valid_credential(
        self,
        mode: str = "antigravity",
        model_name: Optional[str] = None,
        session_key: Optional[str] = None,
        exclude_credential: Optional[str] = None,
        exclude_credentials: Optional[Set[str]] = None,
        selection_state: Optional[Dict[str, Any]] = None,
    ) -> Optional[Tuple[str, Dict[str, Any]]]:
        """
        按 CLIProxy 的方式获取凭证：
        先过滤禁用、模型冷却和本次请求已尝试的凭证，再按模型轮询。
        开启粘性会话后优先复用仍可用的绑定凭证；不可用时自动换下一个。

        Args:
            mode: 凭证模式 ("antigravity")
            model_name: 完整模型名，用于模型级冷却检查和preview筛选
                       - antigravity: 按完整模型名过滤冷却
        """
        await self._ensure_initialized()
        selection_state = {} if selection_state is None else selection_state
        excluded_credentials = {
            os.path.basename(filename)
            for filename in (exclude_credentials or set())
            if filename
        }
        if exclude_credential:
            excluded_credentials.add(os.path.basename(exclude_credential))

        affinity_enabled = bool(session_key) and await get_session_affinity_enabled()
        binding_key = (
            self._session_binding_key(mode, model_name, session_key)
            if affinity_enabled
            else None
        )
        affinity_ttl = (
            await get_session_affinity_ttl_seconds()
            if binding_key
            else 0
        )

        if binding_key:
            bound_filename = await self._get_session_binding(binding_key, affinity_ttl)
            if bound_filename:
                bound_result = await self._get_bound_credential_if_available(
                    bound_filename,
                    mode=mode,
                    model_name=model_name,
                    exclude_credentials=excluded_credentials,
                )
                if bound_result:
                    filename, credential_data = bound_result
                    if await self._should_refresh_token(credential_data):
                        refreshed_data = await self._refresh_token(credential_data, filename, mode=mode)
                        if refreshed_data:
                            if log.is_debug_enabled():
                                log.debug(
                                    "Session route hit after refresh: "
                                    f"session={self._session_log_id(binding_key)}, "
                                    f"credential={filename}, mode={mode}, model={model_name}"
                                )
                            await self._remember_session_binding(
                                binding_key, filename, affinity_ttl
                            )
                            return filename, refreshed_data
                        await self._forget_session_binding(binding_key, filename)
                        excluded_credentials.add(filename)
                    else:
                        if log.is_debug_enabled():
                            log.debug(
                                "Session route hit: "
                                f"session={self._session_log_id(binding_key)}, "
                                f"credential={filename}, mode={mode}, model={model_name}"
                            )
                        await self._remember_session_binding(
                            binding_key, filename, affinity_ttl
                        )
                        return filename, credential_data
                else:
                    await self._forget_session_binding(binding_key, bound_filename)

        while True:
            result = await self._get_available_credential(
                mode=mode,
                model_name=model_name,
                exclude_credentials=excluded_credentials,
                session_fallback_key=binding_key,
                selection_state=selection_state,
            )
            if not result:
                log.warning(f"没有可用凭证 (mode={mode}, model_name={model_name})")
                return None

            filename, credential_data = result
            if await self._should_refresh_token(credential_data):
                log.debug(f"Token需要刷新: {filename} (mode={mode})")
                refreshed_data = await self._refresh_token(credential_data, filename, mode=mode)
                if refreshed_data:
                    credential_data = refreshed_data
                else:
                    excluded_credentials.add(os.path.basename(filename))
                    await self._forget_session_binding(binding_key, filename)
                    continue

            await self._remember_session_binding(
                binding_key, filename, affinity_ttl
            )
            return filename, credential_data


    async def add_antigravity_credential(self, credential_data: Dict[str, Any]):
        """按邮箱导入；同一邮箱更新原账号，不改变启停、冷却或会话绑定。"""
        from src.utils import ANTIGRAVITY_CLIENT_ID, ANTIGRAVITY_CLIENT_SECRET, get_antigravity_user_agent

        if (not isinstance(credential_data, dict)
                or not isinstance(credential_data.get("refresh_token"), str)
                or not credential_data["refresh_token"].strip()):
            raise ValueError("凭证必须包含 refresh_token")
        data = dict(credential_data)
        data["refresh_token"] = data["refresh_token"].strip()
        data["client_id"] = data.get("client_id") or ANTIGRAVITY_CLIENT_ID
        data["client_secret"] = data.get("client_secret") or ANTIGRAVITY_CLIENT_SECRET
        data["access_token"] = data.pop("token", None) or data.get("access_token", "")
        email = normalize_email(data.get("email") or data.get("user_email"))
        tier = normalize_subscription_tier(data.get("tier") or data.get("subscription_tier"))
        if not data["access_token"] or not email or not data.get("project_id"):
            credentials = Credentials.from_dict(data)
            if credentials.access_token:
                await credentials.refresh_if_needed()
            else:
                await credentials.refresh()
            email = email or normalize_email(await get_user_email(credentials))
            if not email:
                raise ValueError("无法获取账号邮箱，未导入")
            if not data.get("project_id"):
                project_id, fetched_tier = await fetch_project_id_and_tier(
                    credentials.access_token, get_antigravity_user_agent(), await get_antigravity_api_url(),
                    http_options=credentials.http_options,
                )
                if not project_id:
                    raise ValueError("无法获取账号项目，未导入")
                data["project_id"] = project_id
                tier = tier or normalize_subscription_tier(fetched_tier)
            data.update({key: value for key, value in credentials.to_dict().items() if value is not None})
        # 新凭证没有过期时间时，不沿用旧 access_token 的有效期。
        data.setdefault("expiry", None)
        data["email"] = email
        if tier:
            data["subscription_tier"] = tier
        await self._ensure_initialized()
        return await self._storage_adapter.import_credential(email, data, tier)

    async def remove_credential(self, credential_name: str, mode: str = "antigravity") -> bool:
        """删除一个凭证"""
        await self._ensure_initialized()
        try:
            await self._storage_adapter.delete_credential(credential_name, mode=mode)
            log.info(f"Credential removed: {credential_name} (mode={mode})")
            return True
        except Exception as e:
            log.error(f"Error removing credential {credential_name}: {e}")
            return False

    async def update_credential_state(self, credential_name: str, state_updates: Dict[str, Any], mode: str = "antigravity"):
        """更新凭证状态"""
        await self._ensure_initialized()
        try:
            success = await self._storage_adapter.update_credential_state(
                credential_name, state_updates, mode=mode
            )
            if not success:
                log.warning(f"Failed to update credential state: {credential_name} (mode={mode})")
            return success
        except Exception as e:
            log.error(f"Error updating credential state {credential_name}: {e}")
            return False

    async def set_cred_disabled(self, credential_name: str, disabled: bool, mode: str = "antigravity"):
        """设置凭证的启用/禁用状态"""
        try:
            success = await self.update_credential_state(
                credential_name, {"disabled": disabled}, mode=mode
            )
            if success:
                action = "disabled" if disabled else "enabled"
                log.info(f"Credential {action}: {credential_name} (mode={mode})")
            return success
        except Exception as e:
            log.error(f"Error setting credential disabled state {credential_name}: {e}")
            return False

    async def get_creds_status(self) -> Dict[str, Dict[str, Any]]:
        """获取所有凭证的状态"""
        await self._ensure_initialized()
        try:
            return await self._storage_adapter.get_all_credential_states()
        except Exception as e:
            log.error(f"Error getting credential statuses: {e}")
            return {}

    async def get_creds_summary(self) -> List[Dict[str, Any]]:
        """
        获取所有凭证的摘要信息（轻量级，不包含完整凭证数据）
        使用后端的高性能查询
        """
        await self._ensure_initialized()
        try:
            return await self._storage_adapter._backend.get_credentials_summary()
        except Exception as e:
            log.error(f"Error getting credentials summary: {e}")
            return []

    async def get_or_fetch_user_email(self, credential_name: str, mode: str = "antigravity") -> Optional[str]:
        """获取或获取用户邮箱地址"""
        try:
            # 确保已初始化
            await self._ensure_initialized()
            
            # 从状态中获取缓存的邮箱
            state = await self._storage_adapter.get_credential_state(credential_name, mode=mode)
            cached_email = state.get("user_email") if state else None

            if cached_email:
                return cached_email

            # 如果没有缓存，从凭证数据获取
            credential_data = await self._storage_adapter.get_credential(credential_name, mode=mode)
            if not credential_data:
                return None

            email = normalize_email(credential_data.get("email") or credential_data.get("user_email"))
            if email:
                await self._storage_adapter.update_credential_state(credential_name, {"user_email": email}, mode=mode)
                return email

            # 创建凭证对象并自动刷新 token
            credentials = Credentials.from_dict(credential_data)
            if not credentials:
                return None

            # 自动刷新 token（如果需要）
            token_refreshed = await credentials.refresh_if_needed()

            # 如果 token 被刷新了，更新存储
            if token_refreshed:
                log.info(f"Token已自动刷新: {credential_name} (mode={mode})")
                updated_data = {**credential_data, **credentials.to_dict()}
                updated_data.pop("token", None)
                await self._storage_adapter.store_credential(credential_name, updated_data, mode=mode)

            # 获取邮箱
            email = await get_user_email(credentials)

            if email:
                # 缓存邮箱地址
                await self._storage_adapter.update_credential_state(
                    credential_name, {"user_email": email}, mode=mode
                )
                return email

            return None

        except Exception as e:
            log.error(f"Error fetching user email for {credential_name}: {e}")
            return None

    async def record_api_call_result(
        self,
        credential_name: str,
        success: bool,
        error_code: Optional[int] = None,
        cooldown_until: Optional[float] = None,
        mode: str = "antigravity",
        model_name: Optional[str] = None,
        error_message: Optional[str] = None,
        observed_at: Optional[float] = None,
    ):
        """
        记录API调用结果

        Args:
            credential_name: 凭证名称
            success: 是否成功
            error_code: 错误码（如果失败）
            cooldown_until: 冷却截止时间戳（Unix时间戳，针对429 QUOTA_EXHAUSTED）
            mode: 凭证模式 ("antigravity")
            model_name: 模型名（用于设置模型级冷却）
            error_message: 错误信息（如果失败）
        """
        await self._ensure_initialized()
        try:
            if success:
                # 存储层按成功发生时间和状态版本校验，旧成功不能清除新错误。
                await self._storage_adapter._backend.record_success(
                    credential_name, model_name=model_name, mode=mode,
                    observed_at=observed_at,
                )

            elif error_code:
                # 记录错误码和错误信息
                error_messages = {}
                if error_message:
                    error_messages[str(error_code)] = error_message

                state_updates = {
                    "error_codes": [error_code],
                    "error_messages": error_messages,
                }

                if cooldown_until is not None and model_name:
                    await self._storage_adapter._backend.set_model_cooldown(
                        credential_name, model_name, cooldown_until, mode=mode,
                        error_code=error_code, error_message=error_message,
                    )
                else:
                    await self.update_credential_state(credential_name, state_updates, mode=mode)

        except Exception as e:
            log.error(f"Error recording API call result for {credential_name}: {e}")

    async def refresh_credential(
        self,
        credential_name: str,
        mode: str = "antigravity",
    ) -> Optional[Dict[str, Any]]:
        """收到 401 后强制刷新一次当前凭证。"""
        await self._ensure_initialized()
        credential_data = await self._storage_adapter.get_credential(
            credential_name, mode=mode
        )
        if not credential_data:
            return None
        return await self._refresh_token(
            credential_data, credential_name, mode=mode
        )

    async def _should_refresh_token(self, credential_data: Dict[str, Any]) -> bool:
        """检查token是否需要刷新"""
        try:
            # 如果没有access_token或过期时间，需要刷新
            if not credential_data.get("access_token") and not credential_data.get("token"):
                log.debug("没有access_token，需要刷新")
                return True

            expiry_str = credential_data.get("expiry")
            if not expiry_str:
                log.debug("没有过期时间，需要刷新")
                return True

            # 解析过期时间
            try:
                if isinstance(expiry_str, str):
                    if "+" in expiry_str:
                        file_expiry = datetime.fromisoformat(expiry_str)
                    elif expiry_str.endswith("Z"):
                        file_expiry = datetime.fromisoformat(expiry_str.replace("Z", "+00:00"))
                    else:
                        file_expiry = datetime.fromisoformat(expiry_str)
                else:
                    log.debug("过期时间格式无效，需要刷新")
                    return True

                # 确保时区信息
                if file_expiry.tzinfo is None:
                    file_expiry = file_expiry.replace(tzinfo=timezone.utc)

                # 检查是否还有至少5分钟有效期
                now = datetime.now(timezone.utc)
                time_left = (file_expiry - now).total_seconds()

                log.debug(
                    f"Token时间检查: "
                    f"当前UTC时间={now.isoformat()}, "
                    f"过期时间={file_expiry.isoformat()}, "
                    f"剩余时间={int(time_left/60)}分{int(time_left%60)}秒"
                )

                if time_left > 300:  # 5分钟缓冲
                    return False
                else:
                    log.debug(f"Token即将过期（剩余{int(time_left/60)}分钟），需要刷新")
                    return True

            except Exception as e:
                log.warning(f"解析过期时间失败: {e}，需要刷新")
                return True

        except Exception as e:
            log.error(f"检查token过期时出错: {e}")
            return True

    async def _refresh_token(
        self, credential_data: Dict[str, Any], filename: str, mode: str = "antigravity"
    ) -> Optional[Dict[str, Any]]:
        """刷新token并更新存储"""
        await self._ensure_initialized()
        try:
            # 创建Credentials对象
            creds = Credentials.from_dict(credential_data)

            # 检查是否可以刷新
            if not creds.refresh_token:
                log.error(f"没有refresh_token，无法刷新: {filename} (mode={mode})")
                # 自动禁用没有refresh_token的凭证
                try:
                    await self.update_credential_state(filename, {"disabled": True}, mode=mode)
                    log.warning(f"凭证已自动禁用（缺少refresh_token）: {filename}")
                except Exception as e:
                    log.error(f"禁用凭证失败 {filename}: {e}")
                return None

            # 刷新token
            log.debug(f"正在刷新token: {filename} (mode={mode})")
            await creds.refresh()

            # 更新凭证数据
            if creds.access_token:
                credential_data["access_token"] = creds.access_token
                # 保持兼容性
                credential_data["token"] = creds.access_token

            if creds.expires_at:
                credential_data["expiry"] = creds.expires_at.isoformat()

            # 保存到存储
            await self._storage_adapter.store_credential(filename, credential_data, mode=mode)
            log.info(f"Token刷新成功并已保存: {filename} (mode={mode})")

            return credential_data

        except Exception as e:
            error_msg = str(e)
            log.error(f"Token刷新失败 {filename} (mode={mode}): {error_msg}")

            # 尝试提取HTTP状态码（TokenError可能携带status_code属性）
            status_code = None
            if hasattr(e, 'status_code'):
                status_code = e.status_code

            # 仅明确的 OAuth 吊销/失效信息才永久禁用，不能只凭 HTTP 状态码判断。
            is_permanent_failure = self._is_permanent_refresh_failure(error_msg)

            if is_permanent_failure:
                log.warning(f"检测到凭证永久失效 (HTTP {status_code}): {filename}")
                # 记录失效状态
                if status_code:
                    await self.record_api_call_result(filename, False, status_code, mode=mode)
                else:
                    await self.record_api_call_result(filename, False, 400, mode=mode)

                # 禁用失效凭证
                try:
                    disabled_ok = await self.update_credential_state(filename, {"disabled": True}, mode=mode)
                    if disabled_ok:
                        log.warning(f"永久失效凭证已禁用: {filename}")
                    else:
                        log.warning("永久失效凭证禁用失败，将由上层逻辑继续处理")
                except Exception as e2:
                    log.error(f"禁用永久失效凭证时出错 {filename}: {e2}")
            else:
                # 网络错误或其他临时性错误，不封禁凭证
                log.warning(f"Token刷新失败但非永久性错误 (HTTP {status_code})，不封禁凭证: {filename}")

            return None

    def _is_permanent_refresh_failure(self, error_msg: str) -> bool:
        """
        判断是否是凭证永久失效的错误

        Args:
            error_msg: 错误信息
        Returns:
            True表示凭证永久失效应封禁，False表示临时错误不应封禁
        """
        permanent_error_patterns = [
            "invalid_grant",
            "refresh_token_expired",
            "invalid_refresh_token",
            "unauthorized_client",
            "invalid_client",
            "token has been expired or revoked",
            "access_denied",
        ]

        error_msg_lower = error_msg.lower()
        for pattern in permanent_error_patterns:
            if pattern.lower() in error_msg_lower:
                log.debug(f"错误信息匹配到永久失效模式: {pattern}")
                return True

        # 默认认为是临时错误（如网络问题），不应封禁凭证
        log.debug("未匹配到明确的永久失效模式，判定为临时错误")
        return False

class _CredentialManagerSingleton:
    """单例包装器，支持懒加载和自动初始化"""

    _instance: Optional[CredentialManager] = None
    _lock = None

    def __init__(self):
        self._manager = None

    async def _get_or_create(self) -> CredentialManager:
        """获取或创建单例实例（线程安全）"""
        if self._instance is None:
            # 简单的实例创建（异步环境下一般不需要复杂的锁）
            if self._instance is None:
                self._instance = CredentialManager()
                await self._instance.initialize()
                log.debug("CredentialManager singleton initialized")

        return self._instance

    @asynccontextmanager
    async def generation_credential(self, model_name, session_key, attempted):
        manager = await self._get_or_create()
        async with manager.generation_credential(model_name, session_key, attempted) as selected:
            yield selected

    def __getattr__(self, name):
        """代理所有方法调用到真实的 CredentialManager 实例"""
        async def _async_wrapper(*args, **kwargs):
            manager = await self._get_or_create()
            method = getattr(manager, name)
            return await method(*args, **kwargs)

        return _async_wrapper


# 全局单例实例 - 直接导入即可使用
credential_manager = _CredentialManagerSingleton()
