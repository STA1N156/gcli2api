"""Ordered Vertex proxies, coordinated across workers without request-time SQL."""

import asyncio
import contextlib
import hashlib
import os
import sqlite3
import time
import uuid
from collections import Counter, defaultdict
from pathlib import Path
from urllib.parse import quote, urlsplit

import httpx

from config import get_credentials_dir
from log import log
from src.agy_transport import normalize_proxy_url
from src.httpx_client import http_client

PROBE_AHEAD_SECONDS = 15
SKIP_AFTER_REQUESTS = 100
_STATS_FIELDS = ("attempts", "successes", "throttled", "connection_errors", "final_requests", "final_successes")
_STATS_SELECT = ", ".join(_STATS_FIELDS)
_STATS_UPDATE = "UPDATE proxies SET " + ", ".join(f"{key}={key}+?" for key in _STATS_FIELDS) + " WHERE url=?"
_USAGE_FIELDS = ("requests", "succeeded", "final_429", "attempts", "throttled", "quota", "exhausted", "recovered")
_USAGE_UPDATE = (
    f"INSERT INTO vertex_usage (minute,model,{','.join(_USAGE_FIELDS)}) "
    f"VALUES(?,?,{','.join('?' for _ in _USAGE_FIELDS)}) ON CONFLICT(minute,model) DO UPDATE SET "
    + ", ".join(f"{key}={key}+excluded.{key}" for key in _USAGE_FIELDS)
)


def _request_stats(row):
    return {field: row[field] for field in _STATS_FIELDS}


def _counted_as_success(status):
    return 200 <= status < 300 or status == 400


def _skip_failing_proxy(db):
    current = db.execute(
        "SELECT p.current_url, p.block_after_requests, p.block_failure_percent, "
        "v.attempts-p.sample_attempts AS attempts, "
        "v.throttled+v.connection_errors-p.sample_failures AS failures, "
        "v.connection_errors-p.sample_connection_errors AS connection_errors "
        "FROM pool p JOIN proxies v ON v.url=p.current_url "
        "WHERE p.enabled=1 AND v.status='healthy'"
    ).fetchone()
    if current is None:
        return False
    connection_limit = current["connection_errors"] > 5
    rate_limit = (current["attempts"] >= current["block_after_requests"]
                  and current["failures"] * 100 > current["attempts"] * current["block_failure_percent"])
    if not connection_limit and not rate_limit:
        return False
    reason = "本轮连接失败超过 5 次，已跳过" if connection_limit else "本轮失败率超过阈值，已跳过"
    db.execute("UPDATE proxies SET status='skipped', error=? WHERE url=?", (reason, current["current_url"]))
    # Keep the old connection alive until the checked replacement is ready.
    db.execute("UPDATE pool SET next_at=0, retry_at=0, last_error=?", (reason.replace("已跳过", "正在切换"),))
    return True


def parse_proxies(text: str) -> list[str]:
    proxies = []
    for line_number, line in enumerate(text.splitlines(), 1):
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        try:
            if "://" not in line:
                host, port, *credentials = line.split(":", 2)
                auth = ""
                if credentials:
                    username, password = credentials[0].split(":", 1)
                    auth = f"{quote(username, safe='')}:{quote(password, safe='')}@"
                line = f"http://{auth}{host}:{port}"
            proxy = normalize_proxy_url(line)
            if not proxy or proxy == "direct":
                raise ValueError
            proxies.append(proxy)
        except (ValueError, TypeError):
            raise ValueError(f"第 {line_number} 行代理格式不正确") from None
    proxies = list(dict.fromkeys(proxies))
    if not proxies or len(proxies) > 10000:
        raise ValueError("请导入 1～10000 条代理")
    return proxies


class PoolUnavailable(Exception):
    pass


class VertexProxyPool:
    def __init__(self, path=None):
        self.path = path
        self.owner = uuid.uuid4().hex
        self.state = {"enabled": False, "current_url": ""}
        self._task = None
        self._clients = {}
        self._client_lock = asyncio.Lock()
        self._pending_stats = defaultdict(Counter)
        self._pending_usage = defaultdict(Counter)
        self._last_status = {}
        self._stats_task = None
        self._stopping = asyncio.Event()
        self._stats_epoch = 0

    async def _db(self, operation):
        def run():
            with contextlib.closing(sqlite3.connect(self.path, timeout=5)) as db:
                db.row_factory = sqlite3.Row
                with db:
                    return operation(db)
        return await asyncio.to_thread(run)

    async def start(self):
        if self._task is not None:
            return
        if self.path is None:
            directory = Path(await get_credentials_dir())
            directory.mkdir(parents=True, exist_ok=True)
            self.path = str(directory / ".vertex-proxy-pool.sqlite3")
        await self._db(lambda db: db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS vertex_usage (
                minute INTEGER, model TEXT, requests INTEGER, succeeded INTEGER, final_429 INTEGER,
                attempts INTEGER, throttled INTEGER, quota INTEGER, exhausted INTEGER, recovered INTEGER,
                PRIMARY KEY(minute, model)
            );
            CREATE TABLE IF NOT EXISTS vertex_outcomes (
                model TEXT, ref BLOB, ok INTEGER, limited INTEGER, denied INTEGER,
                PRIMARY KEY(model, ref)
            );
            CREATE TABLE IF NOT EXISTS proxies (
                id INTEGER PRIMARY KEY, url TEXT NOT NULL UNIQUE,
                status TEXT NOT NULL DEFAULT 'pending', checked_at REAL NOT NULL DEFAULT 0,
                latency_ms INTEGER, error TEXT NOT NULL DEFAULT ''
            );
            CREATE TABLE IF NOT EXISTS pool (
                id INTEGER PRIMARY KEY CHECK(id=1), enabled INTEGER NOT NULL DEFAULT 0,
                current_url TEXT NOT NULL DEFAULT '', current_index INTEGER,
                next_index INTEGER NOT NULL DEFAULT 1, next_at REAL NOT NULL DEFAULT 0,
                retry_at REAL NOT NULL DEFAULT 0, owner TEXT NOT NULL DEFAULT '',
                lease_until REAL NOT NULL DEFAULT 0, checking INTEGER,
                rounds INTEGER NOT NULL DEFAULT 0, rotations INTEGER NOT NULL DEFAULT 0,
                interval_seconds INTEGER NOT NULL DEFAULT 180,
                stats_epoch INTEGER NOT NULL DEFAULT 0,
                last_error TEXT NOT NULL DEFAULT ''
            );
            INSERT OR IGNORE INTO pool(id) VALUES(1);
        """))
        def migrate(db):
            db.execute("BEGIN IMMEDIATE")
            pool_columns = {row[1] for row in db.execute("PRAGMA table_info(pool)")}
            if "interval_seconds" not in pool_columns:
                db.execute("ALTER TABLE pool ADD COLUMN interval_seconds INTEGER NOT NULL DEFAULT 180")
            if "block_after_requests" not in pool_columns:
                db.execute(f"ALTER TABLE pool ADD COLUMN block_after_requests INTEGER NOT NULL DEFAULT {SKIP_AFTER_REQUESTS}")
            if "block_failure_percent" not in pool_columns:
                db.execute("ALTER TABLE pool ADD COLUMN block_failure_percent REAL NOT NULL DEFAULT 75")
            if "stats_epoch" not in pool_columns:
                db.execute("ALTER TABLE pool ADD COLUMN stats_epoch INTEGER NOT NULL DEFAULT 0")
            existing = {row["name"] for row in db.execute("PRAGMA table_info(proxies)")}
            for field in _STATS_FIELDS:
                if field not in existing:
                    db.execute(f"ALTER TABLE proxies ADD COLUMN {field} INTEGER NOT NULL DEFAULT 0")
            for field in ("sample_attempts", "sample_failures", "sample_connection_errors"):
                if field not in pool_columns:
                    db.execute(f"ALTER TABLE pool ADD COLUMN {field} INTEGER NOT NULL DEFAULT 0")
            if "sample_attempts" not in pool_columns:
                db.execute("UPDATE pool SET sample_attempts=COALESCE((SELECT attempts FROM proxies WHERE url=current_url),0), "
                           "sample_failures=COALESCE((SELECT throttled+connection_errors FROM proxies WHERE url=current_url),0)")
            if "sample_connection_errors" not in pool_columns:
                db.execute("UPDATE pool SET sample_connection_errors=COALESCE((SELECT connection_errors FROM proxies WHERE url=current_url),0)")
            released = db.execute("UPDATE proxies SET status='pending', checked_at=0, latency_ms=NULL, error='' WHERE status='blocked'").rowcount
            if released:
                db.execute("UPDATE pool SET retry_at=0, next_at=CASE WHEN current_url='' THEN 0 ELSE next_at END")
        await self._db(migrate)
        if os.name != "nt":
            os.chmod(self.path, 0o600)
        await self.refresh()
        self._stopping.clear()
        self._task = asyncio.create_task(self._run(), name="vertex_proxy_pool")

    async def refresh(self):
        self.state = await self._db(lambda db: dict(db.execute("SELECT * FROM pool").fetchone()))
        self._stats_epoch = int(self.state.get("stats_epoch", 0))
        await self._retire_clients()

    async def import_proxies(self, text, replace=False):
        urls = parse_proxies(text)

        def save(db):
            db.execute("BEGIN IMMEDIATE")
            if replace:
                db.execute("DELETE FROM proxies")
                # Keep the old working proxy until its checked replacement is ready.
                db.execute("UPDATE pool SET current_index=NULL, next_index=1, rounds=0, "
                           "next_at=0, retry_at=0, owner='', lease_until=0, checking=NULL, sample_attempts=0, sample_failures=0, sample_connection_errors=0")
            existing = {row[0] for row in db.execute("SELECT url FROM proxies")}
            new = [url for url in urls if url not in existing]
            if len(existing) + len(new) > 10000:
                raise ValueError("代理池最多保存 10000 条代理")
            db.executemany("INSERT INTO proxies(url) VALUES(?)", [(url,) for url in new])
            return len(new)
        added = await self._db(save)
        await self.refresh()
        return added

    async def configure(self, enabled=None, interval_seconds=None, block_after_requests=None, block_failure_percent=None):
        if interval_seconds is not None and not 10 <= interval_seconds <= 86400:
            raise ValueError("轮换间隔须为 10～86400 秒")
        if block_after_requests is not None and (type(block_after_requests) is not int or not 1 <= block_after_requests <= 1000000):
            raise ValueError("跳过评估次数须为 1～1000000 的整数")
        if block_failure_percent is not None and (type(block_failure_percent) not in (int, float) or not 0 <= block_failure_percent <= 100):
            raise ValueError("失败率阈值须在 0～100% 之间")
        def save(db):
            db.execute("BEGIN IMMEDIATE")
            if enabled and not db.execute("SELECT 1 FROM proxies LIMIT 1").fetchone():
                raise ValueError("请先导入代理")
            if enabled is not None:
                db.execute("UPDATE pool SET enabled=?, next_at=0, retry_at=0, owner='', "
                           "lease_until=0, checking=NULL WHERE enabled<>?", (int(enabled), int(enabled)))
            if interval_seconds is not None:
                db.execute("UPDATE pool SET next_at=CASE WHEN next_at>0 THEN next_at-interval_seconds+? "
                           "ELSE next_at END, interval_seconds=?", (interval_seconds, interval_seconds))
            if block_after_requests is not None:
                db.execute("UPDATE pool SET block_after_requests=? WHERE id=1", (block_after_requests,))
            if block_failure_percent is not None:
                db.execute("UPDATE pool SET block_failure_percent=? WHERE id=1", (block_failure_percent,))
            if block_after_requests is not None or block_failure_percent is not None:
                _skip_failing_proxy(db)
        await self._db(save)
        await self.refresh()

    async def rotate(self):
        await self._db(lambda db: db.execute("UPDATE pool SET next_at=0, retry_at=0 WHERE enabled=1"))
        await self.refresh()

    async def delete_proxies(self, ids):
        ids = set(ids)

        def delete(db):
            db.execute("BEGIN IMMEDIATE")
            state = db.execute("SELECT current_index, checking FROM pool WHERE id=1").fetchone()
            deleted = 0
            values = sorted(ids)
            for offset in range(0, len(values), 500):
                batch = values[offset:offset + 500]
                deleted += db.execute("DELETE FROM proxies WHERE id IN (" + ",".join("?" for _ in batch) + ")", batch).rowcount
            if not db.execute("SELECT 1 FROM proxies LIMIT 1").fetchone():
                db.execute("UPDATE pool SET enabled=0, current_url='', current_index=NULL, next_index=1, "
                           "next_at=0, retry_at=0, owner='', lease_until=0, checking=NULL")
            elif state["current_index"] in ids:
                # Keep in-flight requests alive while the next proxy is checked.
                db.execute("UPDATE pool SET current_index=NULL, next_at=0, retry_at=0, "
                           "owner='', lease_until=0, checking=NULL")
            elif state["checking"] in ids:
                db.execute("UPDATE pool SET owner='', lease_until=0, checking=NULL")
            return deleted

        deleted = await self._db(delete)
        await self.refresh()
        return deleted

    async def reset_stats(self):
        def reset(db):
            db.execute("BEGIN IMMEDIATE")
            db.execute("UPDATE proxies SET attempts=0, successes=0, throttled=0, connection_errors=0, final_requests=0, final_successes=0")
            db.execute("DELETE FROM vertex_usage")
            db.execute("DELETE FROM vertex_outcomes")
            db.execute("UPDATE pool SET stats_epoch=stats_epoch+1, sample_attempts=0, sample_failures=0, sample_connection_errors=0")
        await self._db(reset)
        self._pending_stats.clear()
        self._pending_usage.clear()
        self._last_status.clear()
        await self.refresh()

    async def status(self, page=1):
        def read(db):
            db.execute("BEGIN")
            state = dict(db.execute("SELECT * FROM pool").fetchone())
            counts = dict(db.execute("SELECT status, COUNT(*) FROM proxies GROUP BY status").fetchall())
            rows = db.execute(f"SELECT id, url, status, checked_at, latency_ms, error, {_STATS_SELECT} "
                              "FROM proxies ORDER BY id LIMIT 50 OFFSET ?", ((page - 1) * 50,)).fetchall()
            items = []
            for row in rows:
                item = {key: row[key] for key in ("id", "status", "checked_at", "latency_ms", "error")}
                item["stats"] = _request_stats(row)
                url = urlsplit(row["url"])
                item["address"] = f"{url.scheme}://{url.hostname}:{url.port}"
                items.append(item)
            current = db.execute(f"SELECT {_STATS_SELECT} FROM proxies WHERE id=?", (state["current_index"],)).fetchone()
            state["current_stats"] = _request_stats(current) if current else None
            preceding = db.execute("SELECT COUNT(*) FROM proxies WHERE id<?", (state["current_index"],)).fetchone()[0]
            state["current_position"] = preceding + 1 if current else None
            state["current_page"] = preceding // 50 + 1
            state.pop("current_url")
            state.pop("owner")
            state.pop("lease_until")
            return {**state, "counts": counts, "total": sum(counts.values()), "items": items,
                    "page": page, "server_time": time.time()}
        return await self._db(read)

    def _record_attempt(self, proxy, status):
        stats = self._pending_stats[proxy]
        stats["attempts"] += 1
        if status is None:
            stats["connection_errors"] += 1
        else:
            stats["successes"] += _counted_as_success(status)
            stats["throttled"] += status == 429
        self._schedule_flush()

    def record_result(self, proxy, status):
        if not proxy or self.path is None:
            return
        stats = self._pending_stats[proxy]
        stats["final_requests"] += 1
        stats["final_successes"] += _counted_as_success(status)
        self._schedule_flush()

    def record_usage(self, model, status, attempts, throttled, quota, exhausted):
        # One terminal outcome per generation. Never retain payloads or key identifiers.
        if self.path is None:
            return
        success = _counted_as_success(status)
        counts = self._pending_usage[(int(time.time()) // 60, model)]
        counts.update(requests=1, succeeded=success, final_429=status == 429, attempts=attempts,
                      throttled=throttled, quota=quota, exhausted=exhausted, recovered=success and throttled > 0)
        self._schedule_flush()

    def observe_key(self, model, key_id, status):
        if self.path is None or not (200 <= status < 300 or status in (401, 403, 429)):
            return
        ref = hashlib.blake2s(str(key_id).encode(), digest_size=12).digest()
        times = self._last_status.setdefault((model, ref), [0, 0, 0])
        times[0 if status < 300 else 1 if status == 429 else 2] = int(time.time()) // 60
        self._schedule_flush()

    async def usage(self, minutes):
        now = int(time.time())
        first = now // 60 - minutes + 1
        step = 30 if minutes == 1440 else 1
        sums = ", ".join(f"SUM({key}) AS {key}" for key in _USAGE_FIELDS)
        def read(db):
            db.execute("BEGIN")
            rows = [dict(row) for row in db.execute(
                f"SELECT (minute-?)/? AS bucket, model, {sums} FROM vertex_usage "
                "WHERE minute BETWEEN ? AND ? GROUP BY bucket, model ORDER BY bucket, model",
                (first, step, first, now // 60),
            )]
            # Return counts only. A key may receive both 2xx and 429 in the same window.
            outcomes = [dict(row) for row in db.execute(
                "SELECT model, COUNT(*) AS seen, SUM(ok>=?1) AS ok, SUM(limited>=?1) AS limited, "
                "SUM(ok>=?1 AND limited>=?1) AS mixed, SUM(denied>=?1) AS denied "
                "FROM vertex_outcomes WHERE MAX(ok,limited,denied)>=?1 GROUP BY model", (first,),
            )]
            return {"time": now, "start": first * 60, "minutes": minutes, "step": step,
                    "rows": rows, "outcomes": outcomes}
        return await self._db(read)

    def _schedule_flush(self):
        if self._stats_task is None:
            self._stats_task = asyncio.create_task(self._write_stats(), name="vertex_proxy_stats")

    async def _write_stats(self):
        # Only the event loop mutates counters. Each worker adds its batch atomically.
        try:
            while self._pending_stats or self._pending_usage or self._last_status:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stopping.wait(), timeout=3)
                batch, self._pending_stats = self._pending_stats, defaultdict(Counter)
                usage, self._pending_usage = self._pending_usage, defaultdict(Counter)
                outcomes, self._last_status = self._last_status, {}

                def save(db):
                    epoch = db.execute("SELECT stats_epoch FROM pool WHERE id=1").fetchone()[0]
                    if epoch != self._stats_epoch:
                        return ("stale", epoch)
                    if batch:
                        db.executemany(_STATS_UPDATE, [(*(c[k] for k in _STATS_FIELDS), p) for p, c in batch.items()])
                    skipped = _skip_failing_proxy(db)
                    if usage:
                        db.executemany(_USAGE_UPDATE, [(*key, *(c[k] for k in _USAGE_FIELDS)) for key, c in usage.items()])
                    if outcomes:
                        db.executemany(
                            "INSERT INTO vertex_outcomes VALUES(?,?,?,?,?) ON CONFLICT(model,ref) DO UPDATE SET "
                            "ok=MAX(ok,excluded.ok),limited=MAX(limited,excluded.limited),denied=MAX(denied,excluded.denied)",
                            [(*key, *times) for key, times in outcomes.items()],
                        )
                    if usage or outcomes:
                        cutoff = int(time.time()) // 60 - 1440
                        db.execute("DELETE FROM vertex_usage WHERE minute <= ?", (cutoff,))
                        db.execute("DELETE FROM vertex_outcomes WHERE MAX(ok,limited,denied) <= ?", (cutoff,))
                    return skipped
                try:
                    save_result = await self._db(save)
                    if isinstance(save_result, tuple):
                        self._stats_epoch = save_result[1]
                        continue
                    skipped = save_result
                except sqlite3.Error:
                    for proxy, counts in batch.items():
                        self._pending_stats[proxy].update(counts)
                    for key, counts in usage.items():
                        self._pending_usage[key].update(counts)
                    for key, times in outcomes.items():
                        self._last_status[key] = list(map(max, times, self._last_status.get(key, times)))
                    log.warning("[VERTEX] 请求统计写入失败，稍后重试")
                    if self._stopping.is_set():
                        break
                else:
                    if skipped:
                        await self.refresh()
        finally:
            self._stats_task = None

    async def _probe(self, url):
        started = time.monotonic()
        try:
            async with httpx.AsyncClient(proxy=url, trust_env=False, timeout=6) as client:
                response = await client.head("https://aiplatform.googleapis.com/")
                if response.status_code == 407 or response.status_code >= 500:
                    return False, None, f"HTTP {response.status_code}"
            return True, round((time.monotonic() - started) * 1000), ""
        except httpx.TimeoutException:
            return False, None, "连接超时"
        except (httpx.HTTPError, OSError):
            return False, None, "代理连接失败"

    async def _claim(self):
        now = time.time()
        def claim(db):
            return db.execute(
                "UPDATE pool SET owner=?, lease_until=? WHERE enabled=1 AND retry_at<=? "
                "AND next_at<=? AND (owner='' OR lease_until<?)",
                (self.owner, now + 30, now, now + PROBE_AHEAD_SECONDS, now),
            ).rowcount == 1
        return await self._db(claim)

    async def _rotate(self):
        visited = 0
        while True:
            def candidate(db):
                state = db.execute("SELECT * FROM pool WHERE owner=? AND enabled=1", (self.owner,)).fetchone()
                if state is None:
                    return None
                count = db.execute("SELECT COUNT(*) FROM proxies").fetchone()[0]
                if visited >= count:
                    db.execute("UPDATE pool SET owner='', lease_until=0, checking=NULL, retry_at=?, "
                               "last_error='所有候选代理检查失败，30 秒后重试' WHERE owner=?",
                               (time.time() + 30, self.owner))
                    return None
                row = db.execute("SELECT * FROM proxies WHERE id>=? ORDER BY id LIMIT 1",
                                 (state["next_index"],)).fetchone()
                if row is None:
                    row = db.execute("SELECT * FROM proxies ORDER BY id LIMIT 1").fetchone()
                db.execute("UPDATE pool SET checking=?, lease_until=? WHERE owner=?",
                           (row["id"], time.time() + 30, self.owner))
                return dict(row)
            row = await self._db(candidate)
            if row is None:
                return
            ok, latency, error = await self._probe(row["url"])
            visited += 1
            # Wait for the scheduled boundary only after a successful preflight.
            while ok:
                state = await self._db(lambda db: dict(db.execute("SELECT * FROM pool").fetchone()))
                if state["owner"] != self.owner or not state["enabled"]:
                    return
                wait = state["next_at"] - time.time()
                if wait <= 0:
                    break
                if wait > PROBE_AHEAD_SECONDS:
                    await self._db(lambda db: db.execute(
                        "UPDATE pool SET owner='', lease_until=0, checking=NULL WHERE owner=?", (self.owner,),
                    ))
                    return
                await asyncio.sleep(min(wait, 1))

            def finish(db):
                db.execute("BEGIN IMMEDIATE")
                state = db.execute("SELECT * FROM pool WHERE owner=? AND enabled=1", (self.owner,)).fetchone()
                if state is None:
                    return False
                db.execute("UPDATE proxies SET status=?, checked_at=?, latency_ms=?, error=? WHERE id=?",
                           ("healthy" if ok else "failed", time.time(), latency, error, row["id"]))
                following = db.execute("SELECT id FROM proxies WHERE id>? ORDER BY id LIMIT 1", (row["id"],)).fetchone()
                next_index = following[0] if following else 1
                db.execute("UPDATE pool SET next_index=?, rounds=rounds+? WHERE owner=?",
                           (next_index, int(not following), self.owner))
                if ok:
                    sample = db.execute("SELECT attempts, throttled+connection_errors, connection_errors FROM proxies WHERE id=?", (row["id"],)).fetchone()
                    db.execute("UPDATE pool SET current_url=?, current_index=?, next_at=?, retry_at=0, "
                               "owner='', lease_until=0, checking=NULL, rotations=rotations+1, last_error='', "
                               "sample_attempts=?, sample_failures=?, sample_connection_errors=? WHERE owner=?",
                               (row["url"], row["id"], time.time() + state["interval_seconds"], sample[0], sample[1], sample[2], self.owner))
                else:
                    db.execute("UPDATE pool SET last_error=? WHERE owner=?", (error, self.owner))
                return ok
            selected = await self._db(finish)
            if selected:
                return

    async def _run(self):
        while True:
            try:
                await self.refresh()
                state, now = self.state, time.time()
                due = (state["enabled"] and state["next_at"] <= now + PROBE_AHEAD_SECONDS
                       and state["retry_at"] <= now and state["lease_until"] < now)
                if due and await self._claim():
                    await self._rotate()
                    await self.refresh()
            except asyncio.CancelledError:
                raise
            except Exception:
                log.warning("[VERTEX] 代理池维护暂时失败，稍后自动重试")
            await asyncio.sleep(1)

    async def _retire_clients(self):
        current = self.state["current_url"] if self.state["enabled"] else None
        retired = []
        for url, item in list(self._clients.items()):
            if url != current and item[1] == 0:
                del self._clients[url]
                retired.append(item[0])
        for client in retired:
            with contextlib.suppress(httpx.HTTPError, OSError):
                await client.aclose()

    @contextlib.asynccontextmanager
    async def stream(self, fallback_proxy, timeout, url, proxy_context=None, **kwargs):
        proxy_context = {} if proxy_context is None else proxy_context
        async with self.get_client(fallback_proxy, timeout, proxy_context) as client:
            proxy = proxy_context.get("proxy")
            received = False
            try:
                async with client.stream("POST", url, **kwargs) as response:
                    received = True
                    if proxy:
                        self._record_attempt(proxy, response.status_code)
                    yield response
            except httpx.HTTPError:
                if proxy:
                    if not received:
                        self._record_attempt(proxy, None)
                    elif response.status_code != 429:
                        self._pending_stats[proxy]["connection_errors"] += 1
                        self._schedule_flush()
                raise

    @contextlib.asynccontextmanager
    async def get_client(self, fallback_proxy, timeout, proxy_context=None):
        state = self.state
        if not state["enabled"] or (not state["current_url"] and fallback_proxy):
            async with http_client.get_client(timeout=timeout, use_native_transport=False, http2=True,
                                              proxy=fallback_proxy, trust_env=False) as client:
                yield client
            return
        url = state["current_url"]
        if not url:
            raise PoolUnavailable("Vertex 代理池正在检查可用代理，请稍后重试")
        item = self._clients.get(url)
        if item is None:
            async with self._client_lock:
                item = self._clients.get(url)
                if item is None:
                    kwargs = await http_client.get_client_kwargs(timeout=timeout, proxy=url,
                                                                 http2=True, trust_env=False)
                    item = [httpx.AsyncClient(**kwargs), 0]
                    item[0].headers["User-Agent"] = "python-httpx/0.28.1"
                    item[0].headers["Accept-Encoding"] = "gzip"
                    item[0].headers.pop("Accept", None)
                    item[0].headers.pop("Connection", None)
                    self._clients[url] = item
        item[1] += 1
        if proxy_context is not None:
            proxy_context["proxy"] = url
        try:
            yield item[0]
        finally:
            item[1] -= 1
            await self._retire_clients()

    async def stop(self):
        self._stopping.set()
        if self._stats_task is not None:
            await self._stats_task
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
            await self._db(lambda db: db.execute("UPDATE pool SET owner='', lease_until=0, checking=NULL WHERE owner=?", (self.owner,)))
        clients, self._clients = self._clients, {}
        for client, _ in clients.values():
            await client.aclose()


vertex_proxy_pool = VertexProxyPool()
