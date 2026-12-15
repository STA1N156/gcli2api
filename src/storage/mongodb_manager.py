"""
MongoDB 存储管理器
"""

import json
import os
import time
from typing import Any, Dict, List, Optional, Tuple

from motor.motor_asyncio import AsyncIOMotorClient, AsyncIOMotorDatabase

from log import log
from src.credential_identity import email_filename
from src.subscription import SUBSCRIPTION_TIERS, normalize_subscription_tier
from src.credential_status import (
    add_status_stats,
    credential_status_flags,
    matches_cooldown_filter,
    matches_status_filter,
    new_status_stats,
)


class MongoDBManager:
    """MongoDB 数据库管理器"""

    # 状态字段常量
    STATE_FIELDS = {
        "error_codes",
        "error_messages",
        "disabled",
        "last_success",
        "user_email",
        "model_cooldowns",
        "preview",
        "tier",
        "enable_credit",
        "supported_models",
    }

    @staticmethod
    def _escape_model_name(model_name: str) -> str:
        """
        转义模型名中的点号,避免 MongoDB 将其解释为嵌套结构

        Args:
            model_name: 原始模型名 (如 "gemini-2.5-flash")

        Returns:
            转义后的模型名 (如 "gemini-2-5-flash")
        """
        return model_name.replace(".", "-")

    def __init__(self):
        self._client: Optional[AsyncIOMotorClient] = None
        self._db: Optional[AsyncIOMotorDatabase] = None
        self._initialized = False

        # 内存配置缓存 - 初始化时加载一次
        self._config_cache: Dict[str, Any] = {}
        self._config_loaded = False

        # Redis 缓存（仅当 REDIS_URL 环境变量存在时启用）
        self._redis = None
        self._redis_enabled: bool = False

    async def initialize(self) -> None:
        """初始化 MongoDB 连接"""
        if self._initialized:
            return

        try:
            mongodb_uri = os.getenv("MONGODB_URI")
            if not mongodb_uri:
                raise ValueError("MONGODB_URI environment variable not set")

            database_name = os.getenv("MONGODB_DATABASE", "gcli2api")

            self._client = AsyncIOMotorClient(mongodb_uri)
            self._db = self._client[database_name]

            # 测试连接
            await self._db.command("ping")

            # 创建索引
            await self._create_indexes()

            # 加载配置到内存
            await self._load_config_cache()

            self._initialized = True
            log.info(f"MongoDB storage initialized (database: {database_name})")

            # 尝试初始化 Redis（可选）
            await self._init_redis()

        except Exception as e:
            log.error(f"Error initializing MongoDB: {e}")
            raise

    async def _create_indexes(self):
        """
        创建索引
        """
        from pymongo import ASCENDING, IndexModel

        credentials_collection = self._db["credentials"]
        antigravity_credentials_collection = self._db["antigravity_credentials"]
        session_bindings_collection = self._db["session_bindings"]

        # ===== Geminicli 凭证索引 =====
        geminicli_indexes = [
            # 唯一索引 - 用于所有按文件名的精确查询
            IndexModel([("filename", ASCENDING)], unique=True, name="idx_filename_unique"),

            # 复合索引 - 用于可用凭证列表
            # 查询模式: {disabled: False} + sort by rotation_order
            IndexModel(
                [("disabled", ASCENDING), ("rotation_order", ASCENDING)],
                name="idx_disabled_rotation"
            ),

            # 单字段索引 - 用于 get_credentials_summary 的错误筛选
            IndexModel([("error_codes", ASCENDING)], name="idx_error_codes"),

            # 单字段索引 - 用于 get_duplicate_credentials_by_email 的去重查询
            IndexModel([("user_email", ASCENDING)], name="idx_user_email"),
        ]

        # ===== Antigravity 凭证索引 =====
        antigravity_indexes = [
            # 唯一索引
            IndexModel([("filename", ASCENDING)], unique=True, name="idx_filename_unique"),
            
            # 复合索引 - 查询模式: {disabled: False} + sort by rotation_order
            # 查询模式: {disabled: False} + 可选 sort by rotation_order
            IndexModel(
                [("disabled", ASCENDING), ("rotation_order", ASCENDING)],
                name="idx_disabled_rotation"
            ),
            
            # 单字段索引 - 错误筛选
            IndexModel([("error_codes", ASCENDING)], name="idx_error_codes"),
            
            # 单字段索引 - 去重查询
            IndexModel([("user_email", ASCENDING)], name="idx_user_email"),
        ]

        # 并行创建新索引
        try:
            await credentials_collection.create_indexes(geminicli_indexes)
            await antigravity_credentials_collection.create_indexes(antigravity_indexes)
            await session_bindings_collection.create_index(
                [("expires_at", ASCENDING)], name="idx_session_bindings_expires_at"
            )
            log.debug("MongoDB indexes created successfully")
        except Exception as e:
            # 如果索引已存在，忽略错误
            if "already exists" not in str(e).lower():
                log.warning(f"Index creation warning: {e}")

    async def _load_config_cache(self):
        """加载配置到内存缓存（仅在初始化时调用一次）"""
        if self._config_loaded:
            return

        try:
            config_collection = self._db["config"]
            cursor = config_collection.find({})

            async for doc in cursor:
                self._config_cache[doc["key"]] = doc.get("value")

            self._config_loaded = True
            log.debug(f"Loaded {len(self._config_cache)} config items into cache")

        except Exception as e:
            log.error(f"Error loading config cache: {e}")
            self._config_cache = {}

    # ============ Redis 缓存（可选，仅当 REDIS_URL 存在时启用）============

    async def _init_redis(self) -> None:
        """初始化 Redis 连接并重建凭证池缓存（若 REDIS_URL 存在）"""
        redis_url = os.getenv("REDIS_URL")
        if not redis_url:
            return

        try:
            import redis.asyncio as aioredis  # type: ignore
        except ImportError:
            log.warning("redis package not installed, Redis cache disabled. Run: pip install redis")
            return

        try:
            self._redis = aioredis.from_url(redis_url, decode_responses=True)
            await self._redis.ping()
            self._redis_enabled = True
            log.info("Redis connected, rebuilding credential pool cache...")

            # 并行重建两个 mode 的缓存及配置缓存
            import asyncio
            await asyncio.gather(
                self._rebuild_redis_cache("geminicli"),
                self._rebuild_redis_cache("antigravity"),
                self._load_config_to_redis(),
            )
            log.info("Redis credential pool cache ready")
        except Exception as e:
            log.warning(f"Redis init failed, falling back to MongoDB-only mode: {e}")
            self._redis = None
            self._redis_enabled = False

    # ---- Redis key 工具 ----

    def _rk_avail(self, mode: str) -> str:
        """所有未禁用凭证的 Redis Set key"""
        return f"gcli:avail:{mode}"

    def _rk_tier(self, mode: str, tier: str) -> str:
        """按 tier 分桶的未禁用凭证 Redis Set key"""
        return f"gcli:tier:{mode}:{tier}"

    def _rk_preview(self, mode: str) -> str:
        """preview=True 凭证的 Redis Set key"""
        return f"gcli:preview:{mode}"

    def _rk_cd(self, mode: str, filename: str, escaped_model: str) -> str:
        """模型冷却 Redis key（带 TTL）"""
        return f"gcli:cd:{mode}:{filename}:{escaped_model}"

    # ---- Redis 缓存维护 ----

    async def _rebuild_redis_cache(self, mode: str) -> None:
        """
        从 MongoDB 重建指定 mode 的 Redis 凭证池缓存。

        使用临时 key + RENAME 原子替换
        """
        if not self._redis:
            return
        try:
            collection = self._db[self._get_collection_name(mode)]
            # 同时投影 model_cooldowns、tier、preview，以便重建缓存
            projection: Dict[str, Any] = {"filename": 1, "disabled": 1, "model_cooldowns": 1, "tier": 1, "preview": 1, "_id": 0}

            avail: List[str] = []
            tier_buckets: Dict[str, List[str]] = {}  # tier -> [filename, ...]
            preview_members: List[str] = []
            cooldown_entries: List[tuple] = []  # (cd_key, ttl_seconds, value)
            current_time = time.time()

            async for doc in collection.find({}, projection=projection):
                if not doc.get("disabled", False):
                    filename = doc["filename"]
                    avail.append(filename)

                    # 按 tier 分桶
                    tier = normalize_subscription_tier(doc.get("tier")) or "unknown"
                    tier_buckets.setdefault(tier, []).append(filename)

                    # preview 分桶（仅 geminicli）
                    if mode == "geminicli" and doc.get("preview", True):
                        preview_members.append(filename)

                    # 收集未过期的模型冷却，重建 Redis TTL Key
                    model_cooldowns = doc.get("model_cooldowns") or {}
                    for escaped_model, cooldown_until in model_cooldowns.items():
                        if isinstance(cooldown_until, (int, float)) and cooldown_until > current_time:
                            ttl = int(cooldown_until - current_time)
                            if ttl > 0:
                                cd_key = self._rk_cd(mode, filename, escaped_model)
                                cooldown_entries.append((cd_key, ttl, str(cooldown_until)))

            tmp_avail = self._rk_avail(mode) + ":tmp"

            pipe = self._redis.pipeline()
            # 先写临时 key（此时正式 key 仍完整可用）
            pipe.delete(tmp_avail)
            if avail:
                pipe.sadd(tmp_avail, *avail)
            await pipe.execute()

            # RENAME 是原子操作：瞬间切换，不存在空窗
            pipe2 = self._redis.pipeline()
            if avail:
                pipe2.rename(tmp_avail, self._rk_avail(mode))
            else:
                pipe2.delete(self._rk_avail(mode))
                pipe2.delete(tmp_avail)
            await pipe2.execute()

            # 重建 tier 分桶 Set（原子替换）
            all_tiers = SUBSCRIPTION_TIERS
            pipe3 = self._redis.pipeline()
            for tier in all_tiers:
                tier_key = self._rk_tier(mode, tier)
                tmp_tier_key = tier_key + ":tmp"
                pipe3.delete(tmp_tier_key)
                members = tier_buckets.get(tier, [])
                if members:
                    pipe3.sadd(tmp_tier_key, *members)
            await pipe3.execute()

            pipe4 = self._redis.pipeline()
            for tier in all_tiers:
                tier_key = self._rk_tier(mode, tier)
                tmp_tier_key = tier_key + ":tmp"
                members = tier_buckets.get(tier, [])
                if members:
                    pipe4.rename(tmp_tier_key, tier_key)
                else:
                    pipe4.delete(tier_key)
                    pipe4.delete(tmp_tier_key)
            await pipe4.execute()

            # 重建 preview 分桶（仅 geminicli）
            preview_key = self._rk_preview(mode)
            tmp_preview_key = preview_key + ":tmp"
            pipe5 = self._redis.pipeline()
            pipe5.delete(tmp_preview_key)
            if preview_members:
                pipe5.sadd(tmp_preview_key, *preview_members)
            await pipe5.execute()
            pipe6 = self._redis.pipeline()
            if preview_members:
                pipe6.rename(tmp_preview_key, preview_key)
            else:
                pipe6.delete(preview_key)
                pipe6.delete(tmp_preview_key)
            await pipe6.execute()

            # 批量恢复未过期的模型冷却 TTL Key
            if cooldown_entries:
                pipe7 = self._redis.pipeline()
                for cd_key, ttl, value in cooldown_entries:
                    pipe7.setex(cd_key, ttl, value)
                await pipe7.execute()

            log.debug(
                f"Redis cache rebuilt [{mode}]: {len(avail)} avail, "
                f"tiers={{{', '.join(f'{t}:{len(tier_buckets.get(t, []))}' for t in all_tiers)}}}, "
                f"preview={len(preview_members)}, "
                f"{len(cooldown_entries)} cooldown key(s) restored"
            )
        except Exception as e:
            log.warning(f"Redis rebuild cache error [{mode}]: {e}")

    async def _redis_add_cred(self, mode: str, filename: str, tier: str = "pro", preview: bool = True) -> None:
        """将凭证加入 Redis 可用池及对应 tier 分桶、preview 分桶"""
        if not self._redis_enabled:
            return
        try:
            pipe = self._redis.pipeline()
            pipe.sadd(self._rk_avail(mode), filename)
            pipe.sadd(self._rk_tier(mode, tier), filename)
            if mode == "geminicli" and preview:
                pipe.sadd(self._rk_preview(mode), filename)
            await pipe.execute()
        except Exception as e:
            log.warning(f"Redis add_cred error: {e}")

    async def _redis_remove_cred(self, mode: str, filename: str, tier: Optional[str] = None) -> None:
        """从 Redis 所有池中移除凭证"""
        if not self._redis_enabled:
            return
        try:
            pipe = self._redis.pipeline()
            pipe.srem(self._rk_avail(mode), filename)
            if tier:
                pipe.srem(self._rk_tier(mode, tier), filename)
            else:
                # tier 未知时从所有分桶中移除
                for t in SUBSCRIPTION_TIERS:
                    pipe.srem(self._rk_tier(mode, t), filename)
            pipe.srem(self._rk_preview(mode), filename)
            await pipe.execute()
        except Exception as e:
            log.warning(f"Redis remove_cred error: {e}")

    async def _redis_sync_cred(self, mode: str, filename: str, disabled: bool, tier: str = "pro", preview: bool = True) -> None:
        """根据最新状态同步单个凭证在 Redis 中的集合成员"""
        if not self._redis_enabled:
            return
        try:
            pipe = self._redis.pipeline()
            if disabled:
                pipe.srem(self._rk_avail(mode), filename)
                for t in SUBSCRIPTION_TIERS:
                    pipe.srem(self._rk_tier(mode, t), filename)
                pipe.srem(self._rk_preview(mode), filename)
            else:
                pipe.sadd(self._rk_avail(mode), filename)
                for previous_tier in SUBSCRIPTION_TIERS:
                    if previous_tier != tier:
                        pipe.srem(self._rk_tier(mode, previous_tier), filename)
                pipe.sadd(self._rk_tier(mode, tier), filename)
                if mode == "geminicli" and preview:
                    pipe.sadd(self._rk_preview(mode), filename)
                else:
                    pipe.srem(self._rk_preview(mode), filename)
            await pipe.execute()
        except Exception as e:
            log.warning(f"Redis sync_cred error: {e}")

    async def close(self) -> None:
        """关闭 MongoDB 连接"""
        if self._redis:
            await self._redis.aclose()
            self._redis = None
            self._redis_enabled = False
        if self._client:
            self._client.close()
            self._client = None
            self._db = None
        self._initialized = False
        log.debug("MongoDB storage closed")

    def _ensure_initialized(self):
        """确保已初始化"""
        if not self._initialized:
            raise RuntimeError("MongoDB manager not initialized")

    def _get_collection_name(self, mode: str) -> str:
        """根据 mode 获取对应的集合名"""
        if mode == "antigravity":
            return "antigravity_credentials"
        elif mode == "geminicli":
            return "credentials"
        else:
            raise ValueError(f"Invalid mode: {mode}. Must be 'geminicli' or 'antigravity'")

    # ============ SQL 方法 ============

    async def import_credential(self, email: str, credential_data: Dict[str, Any], tier: Optional[str]) -> Dict[str, Any]:
        import re
        from pymongo.errors import DuplicateKeyError

        self._ensure_initialized()
        collection = self._db["antigravity_credentials"]
        pattern = {"$regex": r"^\s*" + re.escape(email) + r"\s*$", "$options": "i"}
        existing = await collection.find_one(
            {"$or": [{field: pattern} for field in ("user_email", "credential_data.email", "credential_data.user_email")]
             + [{"filename": email_filename(email)}]},
            {"filename": 1}, sort=[("created_at", 1), ("filename", 1)],
        )
        filename = existing["filename"] if existing else email_filename(email)
        now = time.time()
        last = await collection.find_one({}, {"rotation_order": 1}, sort=[("rotation_order", -1)]) if not existing else None
        updates = {f"credential_data.{key}": value for key, value in {**credential_data, "email": email}.items()}
        updates.update(user_email=email, updated_at=now)
        defaults = {"filename": filename, "disabled": False, "error_codes": [], "error_messages": [],
                    "last_success": now, "model_cooldowns": {}, "enable_credit": False,
                    "rotation_order": (last or {}).get("rotation_order", -1) + 1,
                    "call_count": 0, "created_at": now}
        if tier:
            updates["tier"] = tier
        else:
            defaults["tier"] = "pro"
        try:
            result = await collection.update_one(
                {"filename": filename}, {"$set": updates, "$setOnInsert": defaults,
                                         "$unset": {"credential_data.token": ""}}, upsert=True,
            )
            created = result.upserted_id is not None
        except DuplicateKeyError:
            await collection.update_one({"filename": filename}, {"$set": updates, "$unset": {"credential_data.token": ""}})
            created = False
        state = await self.get_credential_state(filename, mode="antigravity")
        await self._redis_sync_cred("antigravity", filename, state.get("disabled", False), state.get("tier", "pro"))
        return {"filename": filename, "email": email, "created": created}

    async def store_credential(self, filename: str, credential_data: Dict[str, Any], mode: str = "antigravity") -> bool:
        """存储或更新凭证"""
        self._ensure_initialized()

        # 统一使用 basename 处理文件名
        filename = os.path.basename(filename)

        try:
            collection_name = self._get_collection_name(mode)
            collection = self._db[collection_name]
            current_ts = time.time()

            # 使用 upsert + $setOnInsert
            # 如果文档存在，只更新 credential_data 和 updated_at
            # 如果文档不存在，设置所有默认字段

            # 先尝试更新现有文档
            result = await collection.update_one(
                {"filename": filename},
                {
                    "$set": {
                        "credential_data": credential_data,
                        "updated_at": current_ts,
                    }
                }
            )

            # 如果没有匹配到（新凭证），需要插入
            if result.matched_count == 0:
                # 获取下一个 rotation_order
                pipeline = [
                    {"$group": {"_id": None, "max_order": {"$max": "$rotation_order"}}},
                    {"$project": {"_id": 0, "next_order": {"$add": ["$max_order", 1]}}}
                ]

                result_list = await collection.aggregate(pipeline).to_list(length=1)
                next_order = result_list[0]["next_order"] if result_list else 0

                # 插入新凭证（使用 insert_one，因为我们已经确认不存在）
                try:
                    new_credential = {
                        "filename": filename,
                        "credential_data": credential_data,
                        "disabled": False,
                        "error_codes": [],
                        "error_messages": [],
                        "last_success": current_ts,
                        "user_email": None,
                        "model_cooldowns": {},
                        "preview": True,
                        "tier": "pro",
                        "rotation_order": next_order,
                        "call_count": 0,
                        "created_at": current_ts,
                        "updated_at": current_ts,
                    }

                    if mode == "antigravity":
                        new_credential["enable_credit"] = False

                    await collection.insert_one(new_credential)
                    # 新凭证插入成功，添加到 Redis 可用池
                    await self._redis_add_cred(mode, filename)
                except Exception as insert_error:
                    # 处理并发插入导致的重复键错误
                    if "duplicate key" in str(insert_error).lower():
                        # 重试更新（已存在的凭证，无需更新 Redis）
                        await collection.update_one(
                            {"filename": filename},
                            {"$set": {"credential_data": credential_data, "updated_at": current_ts}}
                        )
                    else:
                        raise

            log.debug(f"Stored credential: {filename} (mode={mode})")
            return True

        except Exception as e:
            log.error(f"Error storing credential {filename}: {e}")
            return False

    async def get_credential(self, filename: str, mode: str = "antigravity") -> Optional[Dict[str, Any]]:
        """获取凭证数据"""
        self._ensure_initialized()

        # 统一使用 basename 处理文件名
        filename = os.path.basename(filename)

        try:
            collection_name = self._get_collection_name(mode)
            collection = self._db[collection_name]

            # 精确匹配，只投影需要的字段
            doc = await collection.find_one(
                {"filename": filename},
                {"credential_data": 1, "_id": 0}
            )
            if doc:
                return doc.get("credential_data")

            return None

        except Exception as e:
            log.error(f"Error getting credential {filename}: {e}")
            return None

    async def list_credentials(self, mode: str = "antigravity") -> List[str]:
        """列出所有凭证文件名"""
        self._ensure_initialized()

        try:
            collection_name = self._get_collection_name(mode)
            collection = self._db[collection_name]

            # 使用聚合管道
            pipeline = [
                {"$sort": {"rotation_order": 1}},
                {"$project": {"filename": 1, "_id": 0}}
            ]

            docs = await collection.aggregate(pipeline).to_list(length=None)
            return [doc["filename"] for doc in docs]

        except Exception as e:
            log.error(f"Error listing credentials: {e}")
            return []

    async def delete_credential(self, filename: str, mode: str = "antigravity") -> bool:
        """删除凭证"""
        self._ensure_initialized()

        # 统一使用 basename 处理文件名
        filename = os.path.basename(filename)

        try:
            collection_name = self._get_collection_name(mode)
            collection = self._db[collection_name]

            # 精确匹配删除
            result = await collection.delete_one({"filename": filename})
            deleted_count = result.deleted_count

            if deleted_count > 0:
                # 从 Redis 池中移除
                await self._redis_remove_cred(mode, filename)
                log.debug(f"Deleted {deleted_count} credential(s): {filename} (mode={mode})")
                return True
            else:
                log.warning(f"No credential found to delete: {filename} (mode={mode})")
                return False

        except Exception as e:
            log.error(f"Error deleting credential {filename}: {e}")
            return False

    async def get_duplicate_credentials_by_email(self, mode: str = "antigravity") -> Dict[str, Any]:
        """
        获取按邮箱分组的重复凭证信息（只查询邮箱和文件名，不加载完整凭证数据）
        用于去重操作

        Args:
            mode: 凭证模式 ("geminicli" 或 "antigravity")

        Returns:
            包含 email_groups（邮箱分组）、duplicate_count（重复数量）、no_email_count（无邮箱数量）的字典
        """
        self._ensure_initialized()

        try:
            collection_name = self._get_collection_name(mode)
            collection = self._db[collection_name]

            # 使用聚合管道，只查询 filename 和 user_email 字段
            pipeline = [
                {
                    "$project": {
                        "filename": 1,
                        "user_email": 1,
                        "_id": 0
                    }
                },
                {
                    "$sort": {"filename": 1}
                }
            ]

            docs = await collection.aggregate(pipeline).to_list(length=None)

            # 按邮箱分组
            email_to_files = {}
            no_email_files = []

            for doc in docs:
                filename = doc.get("filename")
                user_email = doc.get("user_email")

                if user_email:
                    if user_email not in email_to_files:
                        email_to_files[user_email] = []
                    email_to_files[user_email].append(filename)
                else:
                    no_email_files.append(filename)

            # 找出重复的邮箱组
            duplicate_groups = []
            total_duplicate_count = 0

            for email, files in email_to_files.items():
                if len(files) > 1:
                    # 保留第一个文件，其他为重复
                    duplicate_groups.append({
                        "email": email,
                        "kept_file": files[0],
                        "duplicate_files": files[1:],
                        "duplicate_count": len(files) - 1,
                    })
                    total_duplicate_count += len(files) - 1

            return {
                "email_groups": email_to_files,
                "duplicate_groups": duplicate_groups,
                "duplicate_count": total_duplicate_count,
                "no_email_files": no_email_files,
                "no_email_count": len(no_email_files),
                "unique_email_count": len(email_to_files),
                "total_count": len(docs),
            }

        except Exception as e:
            log.error(f"Error getting duplicate credentials by email: {e}")
            return {
                "email_groups": {},
                "duplicate_groups": [],
                "duplicate_count": 0,
                "no_email_files": [],
                "no_email_count": 0,
                "unique_email_count": 0,
                "total_count": 0,
            }

    async def update_credential_state(
        self, filename: str, state_updates: Dict[str, Any], mode: str = "antigravity"
    ) -> bool:
        """更新凭证状态"""
        self._ensure_initialized()

        # 统一使用 basename 处理文件名
        filename = os.path.basename(filename)

        try:
            collection_name = self._get_collection_name(mode)
            collection = self._db[collection_name]

            # 过滤只更新状态字段
            valid_updates = {
                k: v for k, v in state_updates.items() if k in self.STATE_FIELDS
            }

            if mode != "antigravity":
                valid_updates.pop("enable_credit", None)
                valid_updates.pop("supported_models", None)

            if not valid_updates:
                return True

            valid_updates["updated_at"] = time.time()

            # 精确匹配更新
            result = await collection.update_one(
                {"filename": filename}, {"$set": valid_updates}
            )
            updated_count = result.modified_count + result.matched_count

            # 如果 disabled 发生变化，同步 Redis 池成员关系
            if self._redis_enabled and "disabled" in valid_updates:
                if valid_updates["disabled"]:
                    # 直接禁用：从集合中移除
                    await self._redis_remove_cred(mode, filename)
                else:
                    # 重新启用：需要读取当前 tier/preview 以正确放入分桶
                    doc = await collection.find_one(
                        {"filename": filename},
                        projection={"tier": 1, "preview": 1, "_id": 0},
                    )
                    tier_val = (doc or {}).get("tier", "pro") or "pro"
                    preview_val = (doc or {}).get("preview", True)
                    await self._redis_sync_cred(mode, filename, disabled=False, tier=tier_val, preview=preview_val)
            elif self._redis_enabled and ("tier" in valid_updates or "preview" in valid_updates):
                # tier 或 preview 更新：重新同步分桶（只在凭证未禁用时）
                doc = await collection.find_one(
                    {"filename": filename},
                    projection={"disabled": 1, "tier": 1, "preview": 1, "_id": 0},
                )
                if doc and not doc.get("disabled", False):
                    tier_val = doc.get("tier", "pro") or "pro"
                    preview_val = doc.get("preview", True)
                    await self._redis_sync_cred(mode, filename, disabled=False, tier=tier_val, preview=preview_val)

            return updated_count > 0

        except Exception as e:
            log.error(f"Error updating credential state {filename}: {e}")
            return False

    async def get_credential_state(self, filename: str, mode: str = "antigravity") -> Dict[str, Any]:
        """获取凭证状态（不包含error_messages）"""
        self._ensure_initialized()

        # 统一使用 basename 处理文件名
        filename = os.path.basename(filename)

        try:
            collection_name = self._get_collection_name(mode)
            collection = self._db[collection_name]
            current_time = time.time()

            # 精确匹配
            doc = await collection.find_one({"filename": filename})

            if doc:
                model_cooldowns = doc.get("model_cooldowns", {})
                # 过滤掉损坏的数据(dict类型)和过期的冷却
                if model_cooldowns:
                    model_cooldowns = {
                        k: v for k, v in model_cooldowns.items()
                        if isinstance(v, (int, float)) and v > current_time
                    }

                state = {
                    "disabled": doc.get("disabled", False),
                    "error_codes": doc.get("error_codes", []),
                    "last_success": doc.get("last_success", current_time),
                    "user_email": doc.get("user_email"),
                    "model_cooldowns": model_cooldowns,
                    "preview": doc.get("preview", True),
                    "tier": doc.get("tier", "pro"),
                }
                if mode == "antigravity":
                    state["enable_credit"] = doc.get("enable_credit", False)
                    state["supported_models"] = doc.get("supported_models", [])
                return state

            # 返回默认状态
            default_state = {
                "disabled": False,
                "error_codes": [],
                "last_success": current_time,
                "user_email": None,
                "model_cooldowns": {},
                "preview": True,
                "tier": "pro",
            }
            if mode == "antigravity":
                default_state["enable_credit"] = False
            return default_state

        except Exception as e:
            log.error(f"Error getting credential state {filename}: {e}")
            return {}

    async def get_all_credential_states(self, mode: str = "antigravity") -> Dict[str, Dict[str, Any]]:
        """获取所有凭证状态（不包含error_messages）"""
        self._ensure_initialized()

        try:
            collection_name = self._get_collection_name(mode)
            collection = self._db[collection_name]

            # 使用投影只获取需要的字段（不包含error_messages）
            projection = {
                "filename": 1,
                "disabled": 1,
                "error_codes": 1,
                "last_success": 1,
                "user_email": 1,
                "model_cooldowns": 1,
                "preview": 1,
                "tier": 1,
                "enable_credit": 1,
                "supported_models": 1,
                "_id": 0
            }

            cursor = collection.find({}, projection=projection)

            states = {}
            current_time = time.time()

            async for doc in cursor:
                filename = doc["filename"]
                model_cooldowns = doc.get("model_cooldowns", {})

                # 自动过滤掉已过期的模型CD
                if model_cooldowns:
                    model_cooldowns = {
                        k: v for k, v in model_cooldowns.items()
                        if isinstance(v, (int, float)) and v > current_time
                    }

                state = {
                    "disabled": doc.get("disabled", False),
                    "error_codes": doc.get("error_codes", []),
                    "last_success": doc.get("last_success", time.time()),
                    "user_email": doc.get("user_email"),
                    "model_cooldowns": model_cooldowns,
                    "preview": doc.get("preview", True),
                    "tier": doc.get("tier", "pro"),
                }
                if mode == "antigravity":
                    state["enable_credit"] = doc.get("enable_credit", False)
                    state["supported_models"] = doc.get("supported_models", [])
                states[filename] = state

            return states

        except Exception as e:
            log.error(f"Error getting all credential states: {e}")
            return {}

    async def get_credentials_summary(
        self,
        offset: int = 0,
        limit: Optional[int] = None,
        status_filter: str = "all",
        mode: str = "antigravity",
        error_code_filter: Optional[str] = None,
        cooldown_filter: Optional[str] = None,
        preview_filter: Optional[str] = None,
        tier_filter: Optional[str] = None,
        search: str = "",
    ) -> Dict[str, Any]:
        """
        获取凭证的摘要信息（不包含完整凭证数据）- 支持分页和状态筛选

        Args:
            offset: 跳过的记录数（默认0）
            limit: 返回的最大记录数（None表示返回所有）
            status_filter: 状态筛选（all/normal/abnormal/claude_abnormal/gemini_abnormal）
            mode: 凭证模式 ("geminicli" 或 "antigravity")
            error_code_filter: 错误码筛选（格式如"400"或"403"，筛选包含该错误码的凭证）
            cooldown_filter: 冷却状态筛选（全部冷却、Claude冷却、Gemini冷却或未冷却）
            preview_filter: Preview筛选（"preview"=支持preview, "no_preview"=不支持preview，仅geminicli模式有效）
            tier_filter: tier筛选（"free", "pro", "ultra"）

        Returns:
            包含 items（凭证列表）、total（总数）、offset、limit 的字典
        """
        self._ensure_initialized()

        try:
            # 根据 mode 选择集合名
            collection_name = self._get_collection_name(mode)
            collection = self._db[collection_name]

            query = {}
            filter_none = False
            filter_value = None
            filter_int = None
            if error_code_filter and str(error_code_filter).strip().lower() != "all":
                if str(error_code_filter).strip().lower() == "none":
                    filter_none = True
                else:
                    filter_value = str(error_code_filter).strip()
                    try:
                        filter_int = int(filter_value)
                    except ValueError:
                        filter_int = None

            global_stats = new_status_stats()

            # 获取所有匹配的文档（用于冷却筛选，因为需要在Python中判断）
            projection = {
                "filename": 1,
                "disabled": 1,
                "error_codes": 1,
                "last_success": 1,
                "user_email": 1,
                "rotation_order": 1,
                "model_cooldowns": 1,
                "preview": 1,
                "tier": 1,
                "enable_credit": 1,
                "_id": 0
            }

            cursor = collection.find(query, projection=projection).sort("rotation_order", 1)

            all_summaries = []
            current_time = time.time()

            async for doc in cursor:
                model_cooldowns = doc.get("model_cooldowns", {})

                # 自动过滤掉已过期的模型CD
                active_cooldowns = {}
                if model_cooldowns:
                    active_cooldowns = {
                        k: v for k, v in model_cooldowns.items()
                        if isinstance(v, (int, float)) and v > current_time
                    }

                error_codes = doc.get("error_codes") or []
                if isinstance(error_codes, str):
                    try:
                        error_codes = json.loads(error_codes)
                    except (TypeError, ValueError):
                        error_codes = []
                flags = credential_status_flags(
                    bool(doc.get("disabled")), error_codes, active_cooldowns, mode
                )
                add_status_stats(global_stats, flags)

                if not matches_status_filter(status_filter, flags):
                    continue
                if filter_none and error_codes:
                    continue
                if filter_value and not any(
                    code == filter_value or code == filter_int
                    for code in error_codes
                ):
                    continue

                summary = {
                    "filename": doc["filename"],
                    "disabled": doc.get("disabled", False),
                    "error_codes": error_codes,
                    "last_success": doc.get("last_success", current_time),
                    "user_email": doc.get("user_email"),
                    "rotation_order": doc.get("rotation_order", 0),
                    "model_cooldowns": active_cooldowns,
                    "preview": doc.get("preview", True),
                    "tier": doc.get("tier", "pro"),
                }

                if mode == "antigravity":
                    summary["enable_credit"] = bool(doc.get("enable_credit", False))

                if mode == "geminicli" and preview_filter:
                    preview_value = summary.get("preview", True)
                    if preview_filter == "preview" and not preview_value:
                        continue
                    if preview_filter == "no_preview" and preview_value:
                        continue

                # 应用tier筛选
                if search and search not in f"{summary['filename']} {summary['user_email'] or ''}".casefold():
                    continue
                summary["tier"] = normalize_subscription_tier(summary["tier"])
                if tier_filter and tier_filter in SUBSCRIPTION_TIERS:
                    if summary["tier"] != tier_filter:
                        continue

                # 应用冷却筛选
                if matches_cooldown_filter(cooldown_filter, active_cooldowns):
                    all_summaries.append(summary)

            # 应用分页
            total_count = len(all_summaries)
            if limit is not None:
                summaries = all_summaries[offset:offset + limit]
            else:
                summaries = all_summaries[offset:]

            return {
                "items": summaries,
                "total": total_count,
                "offset": offset,
                "limit": limit,
                "stats": global_stats,
            }

        except Exception as e:
            log.error(f"Error getting credentials summary: {e}")
            return {
                "items": [],
                "total": 0,
                "offset": offset,
                "limit": limit,
                "stats": new_status_stats(),
            }

    # ============ 粘性会话绑定 ============

    async def get_session_binding(self, binding_key: str, now: float) -> Optional[Tuple[str, float, float]]:
        self._ensure_initialized()
        doc = await self._db["session_bindings"].find_one(
            {"_id": binding_key, "expires_at": {"$gt": now}},
            {"filename": 1, "expires_at": 1, "updated_at": 1},
        )
        return (doc["filename"], doc["expires_at"], doc["updated_at"]) if doc else None

    async def renew_session_binding(self, binding_key: str, filename: str, expires_at: float, renew_before: float) -> bool:
        self._ensure_initialized()
        now = time.time()
        result = await self._db["session_bindings"].update_one(
            {"_id": binding_key, "filename": filename, "updated_at": {"$lte": renew_before},
             "expires_at": {"$gt": now, "$lt": expires_at}},
            {"$set": {"expires_at": expires_at, "updated_at": now}},
        )
        return result.modified_count > 0

    async def set_session_binding(
        self, binding_key: str, filename: str, expires_at: float
    ) -> bool:
        self._ensure_initialized()
        try:
            collection = self._db["session_bindings"]
            await collection.delete_many({"expires_at": {"$lte": time.time()}})
            await collection.update_one(
                {"_id": binding_key},
                {"$set": {
                    "filename": filename,
                    "expires_at": expires_at,
                    "updated_at": time.time(),
                }},
                upsert=True,
            )
            return True
        except Exception as e:
            log.error(f"Error setting session binding: {e}")
            return False

    async def delete_session_binding(
        self, binding_key: str, expected_filename: Optional[str] = None
    ) -> bool:
        self._ensure_initialized()
        try:
            query = {"_id": binding_key}
            if expected_filename is not None:
                query["filename"] = expected_filename
            await self._db["session_bindings"].delete_one(query)
            return True
        except Exception as e:
            log.error(f"Error deleting session binding: {e}")
            return False

    # ============ 配置管理（内存缓存 + 可选 Redis）============

    def _rk_config(self, key: str) -> str:
        """配置项的 Redis key"""
        return f"gcli:config:{key}"

    def _rk_config_all(self) -> str:
        """所有配置的 Redis Hash key"""
        return "gcli:config"

    async def _load_config_to_redis(self) -> None:
        """将所有配置从 MongoDB 同步到 Redis Hash"""
        if not self._redis_enabled:
            return
        try:
            config_collection = self._db["config"]
            cursor = config_collection.find({})
            mapping = {}
            async for doc in cursor:
                mapping[doc["key"]] = json.dumps(doc.get("value"))
            pipe = self._redis.pipeline()
            pipe.delete(self._rk_config_all())
            if mapping:
                pipe.hset(self._rk_config_all(), mapping=mapping)
            await pipe.execute()
            log.debug(f"Synced {len(mapping)} config items to Redis")
        except Exception as e:
            log.warning(f"Failed to sync config to Redis: {e}")

    async def set_config(self, key: str, value: Any) -> bool:
        """设置配置（写入数据库；Redis 启用时写 Redis，否则更新内存缓存）"""
        self._ensure_initialized()

        try:
            config_collection = self._db["config"]
            await config_collection.update_one(
                {"key": key},
                {"$set": {"value": value, "updated_at": time.time()}},
                upsert=True,
            )

            if self._redis_enabled:
                try:
                    await self._redis.hset(self._rk_config_all(), key, json.dumps(value))
                except Exception as e:
                    log.warning(f"Redis config set error for key={key}: {e}")
            else:
                self._config_cache[key] = value

            return True

        except Exception as e:
            log.error(f"Error setting config {key}: {e}")
            return False

    async def reload_config_cache(self):
        """重新加载配置缓存（在批量修改配置后调用）"""
        self._ensure_initialized()
        if self._redis_enabled:
            await self._load_config_to_redis()
        else:
            self._config_loaded = False
            await self._load_config_cache()
        log.info("Config cache reloaded from database")

    async def get_config(self, key: str, default: Any = None) -> Any:
        """获取配置（Redis 启用时从 Redis 读取，否则从内存缓存）"""
        self._ensure_initialized()

        if self._redis_enabled:
            try:
                raw = await self._redis.hget(self._rk_config_all(), key)
                if raw is not None:
                    return json.loads(raw)
                return default
            except Exception as e:
                log.warning(f"Redis config get error for key={key}: {e}")
                return default

        return self._config_cache.get(key, default)

    async def get_all_config(self) -> Dict[str, Any]:
        """获取所有配置（Redis 启用时从 Redis 读取，否则从内存缓存）"""
        self._ensure_initialized()

        if self._redis_enabled:
            try:
                raw_map = await self._redis.hgetall(self._rk_config_all())
                return {k: json.loads(v) for k, v in raw_map.items()}
            except Exception as e:
                log.warning(f"Redis config getall error: {e}")
                return {}

        return self._config_cache.copy()

    async def delete_config(self, key: str) -> bool:
        """删除配置"""
        self._ensure_initialized()

        try:
            config_collection = self._db["config"]
            result = await config_collection.delete_one({"key": key})

            if self._redis_enabled:
                try:
                    await self._redis.hdel(self._rk_config_all(), key)
                except Exception as e:
                    log.warning(f"Redis config delete error for key={key}: {e}")
            else:
                self._config_cache.pop(key, None)

            return result.deleted_count > 0

        except Exception as e:
            log.error(f"Error deleting config {key}: {e}")
            return False

    async def get_credential_errors(self, filename: str, mode: str = "antigravity") -> Dict[str, Any]:
        """
        专门获取凭证的错误信息（包含 error_codes 和 error_messages）

        Args:
            filename: 凭证文件名
            mode: 凭证模式 ("geminicli" 或 "antigravity")

        Returns:
            包含 error_codes 和 error_messages 的字典
        """
        self._ensure_initialized()

        # 统一使用 basename 处理文件名
        filename = os.path.basename(filename)

        try:
            collection_name = self._get_collection_name(mode)
            collection = self._db[collection_name]

            # 精确匹配
            doc = await collection.find_one(
                {"filename": filename},
                {"error_codes": 1, "error_messages": 1, "_id": 0}
            )

            if doc:
                return {
                    "filename": filename,
                    "error_codes": doc.get("error_codes", []),
                    "error_messages": doc.get("error_messages", []),
                }

            # 凭证不存在，返回空错误信息
            return {
                "filename": filename,
                "error_codes": [],
                "error_messages": [],
            }

        except Exception as e:
            log.error(f"Error getting credential errors {filename}: {e}")
            return {
                "filename": filename,
                "error_codes": [],
                "error_messages": [],
                "error": str(e)
            }

    # ============ 模型级冷却管理 ============

    async def set_model_cooldown(
        self,
        filename: str,
        model_name: str,
        cooldown_until: Optional[float],
        mode: str = "antigravity",
        error_code: Optional[int] = None,
        error_message: Optional[str] = None,
    ) -> bool:
        """
        设置特定模型的冷却时间

        Args:
            filename: 凭证文件名
            model_name: 模型名（完整模型名，如 "gemini-2.0-flash-exp"）
            cooldown_until: 冷却截止时间戳（None 表示清除冷却）
            mode: 凭证模式 ("geminicli" 或 "antigravity")

        Returns:
            是否成功
        """
        self._ensure_initialized()

        # 统一使用 basename 处理文件名
        filename = os.path.basename(filename)

        try:
            collection_name = self._get_collection_name(mode)
            collection = self._db[collection_name]

            # 转义模型名中的点号
            escaped_model_name = self._escape_model_name(model_name)
            state_updates = {"updated_at": time.time()}
            if error_code is not None:
                state_updates.update(error_codes=[error_code], error_messages={str(error_code): error_message} if error_message else {})

            # 使用原子操作直接更新，避免竞态条件
            if cooldown_until is None:
                # 删除指定模型的冷却
                result = await collection.update_one(
                    {"filename": filename},
                    {
                        "$unset": {f"model_cooldowns.{escaped_model_name}": ""},
                        "$set": state_updates
                    }
                )
            else:
                # 设置冷却时间
                result = await collection.update_one(
                    {"filename": filename},
                    {
                        "$set": {
                            f"model_cooldowns.{escaped_model_name}": cooldown_until,
                            **state_updates
                        }
                    }
                )

            if result.matched_count == 0:
                log.warning(f"Credential {filename} not found")
                return False

            # 同步写入 Redis TTL key
            if self._redis_enabled:
                cd_key = self._rk_cd(mode, filename, escaped_model_name)
                if cooldown_until is None:
                    await self._redis.delete(cd_key)
                else:
                    ttl = int(cooldown_until - time.time())
                    if ttl > 0:
                        await self._redis.setex(cd_key, ttl, str(cooldown_until))
                    else:
                        # 冷却已经过期，确保清除
                        await self._redis.delete(cd_key)

            log.debug(f"Set model cooldown: {filename}, model_name={model_name}, cooldown_until={cooldown_until}")
            return True

        except Exception as e:
            log.error(f"Error setting model cooldown for {filename}: {e}")
            return False

    async def clear_all_model_cooldowns(
        self,
        filename: str,
        mode: str = "antigravity"
    ) -> bool:
        """
        清除某个凭证的所有模型冷却时间

        Args:
            filename: 凭证文件名
            mode: 凭证模式 ("geminicli" 或 "antigravity")

        Returns:
            是否成功
        """
        self._ensure_initialized()

        filename = os.path.basename(filename)

        try:
            collection_name = self._get_collection_name(mode)
            collection = self._db[collection_name]

            doc = await collection.find_one(
                {"filename": filename},
                {"model_cooldowns": 1, "_id": 0}
            )
            if not doc:
                log.warning(f"Credential {filename} not found")
                return False

            model_cooldowns = doc.get("model_cooldowns") or {}

            await collection.update_one(
                {"filename": filename},
                {
                    "$set": {
                        "model_cooldowns": {},
                        "updated_at": time.time(),
                    }
                }
            )

            if self._redis_enabled and isinstance(model_cooldowns, dict) and model_cooldowns:
                redis_keys = [self._rk_cd(mode, filename, escaped_model) for escaped_model in model_cooldowns.keys()]
                await self._redis.delete(*redis_keys)

            log.debug(f"Cleared all model cooldowns: {filename} (mode={mode})")
            return True

        except Exception as e:
            log.error(f"Error clearing all model cooldowns for {filename}: {e}")
            return False

    async def record_success(
        self,
        filename: str,
        model_name: Optional[str] = None,
        mode: str = "antigravity",
        observed_at: Optional[float] = None,
    ) -> None:
        """
        成功调用后的条件写入：
        - 只有当前 error_codes 非空时才清除错误并写 last_success
        - 只有当前存在该模型的冷却键时才清除
        通过 MongoDB 服务端条件匹配实现
        """
        self._ensure_initialized()
        filename = os.path.basename(filename)

        try:
            collection_name = self._get_collection_name(mode)
            collection = self._db[collection_name]
            observed_at = time.time() if observed_at is None else observed_at
            escaped = self._escape_model_name(model_name) if model_name else None
            dirty = [{"error_codes": {"$ne": []}}]
            updates = {"$set": {
                "last_success": observed_at,
                "error_codes": [],
                "error_messages": {},
                "updated_at": time.time(),
            }}
            if escaped:
                dirty.append({f"model_cooldowns.{escaped}": {"$exists": True}})
                updates["$unset"] = {f"model_cooldowns.{escaped}": ""}
            # 时间条件和状态清理在同一次原子更新中检查，避免晚到的成功覆盖新错误。
            previous = await collection.find_one_and_update(
                {"filename": filename, "$and": [
                    {"$or": dirty},
                    {"$or": [{"updated_at": {"$lte": observed_at}},
                             {"updated_at": {"$exists": False}}]},
                ]},
                updates,
                projection={"model_cooldowns": 1},
            )
            old_cooldown = (previous.get("model_cooldowns") or {}).get(escaped) if previous else None
            if self._redis_enabled and old_cooldown is not None:
                # Redis 也只删除旧值；更新期间写入的新冷却必须保留。
                await self._redis.eval(
                    "if redis.call('get', KEYS[1]) == ARGV[1] then "
                    "return redis.call('del', KEYS[1]) end return 0",
                    1, self._rk_cd(mode, filename, escaped), str(old_cooldown),
                )

        except Exception as e:
            log.error(f"Error recording success for {filename}: {e}")
