"""Ordered Vertex proxies, coordinated across workers without request-time SQL."""

import asyncio
import contextlib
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
_STATS_FIELDS = ("attempts", "successes", "throttled", "connection_errors", "response_ms_sum")
_STATS_SELECT = ", ".join(_STATS_FIELDS)
_STATS_UPDATE = "UPDATE proxies SET " + ", ".join(f"{key}={key}+?" for key in _STATS_FIELDS) + " WHERE url=?"


def _request_stats(row):
    stats = {field: row[field] for field in _STATS_FIELDS}
    responses = stats["attempts"] - stats["connection_errors"]
    elapsed = stats.pop("response_ms_sum")
    stats["avg_response_ms"] = round(elapsed / responses) if responses else None
    return stats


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
        self._stats_task = None
        self._stopping = asyncio.Event()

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
                last_error TEXT NOT NULL DEFAULT ''
            );
            INSERT OR IGNORE INTO pool(id) VALUES(1);
        """))
        def migrate(db):
            db.execute("BEGIN IMMEDIATE")
            if "interval_seconds" not in {row[1] for row in db.execute("PRAGMA table_info(pool)")}:
                db.execute("ALTER TABLE pool ADD COLUMN interval_seconds INTEGER NOT NULL DEFAULT 180")
            existing = {row["name"] for row in db.execute("PRAGMA table_info(proxies)")}
            for field in _STATS_FIELDS:
                if field not in existing:
                    db.execute(f"ALTER TABLE proxies ADD COLUMN {field} INTEGER NOT NULL DEFAULT 0")
        await self._db(migrate)
        if os.name != "nt":
            os.chmod(self.path, 0o600)
        await self.refresh()
        self._stopping.clear()
        self._task = asyncio.create_task(self._run(), name="vertex_proxy_pool")

    async def refresh(self):
        self.state = await self._db(lambda db: dict(db.execute("SELECT * FROM pool").fetchone()))
        await self._retire_clients()

    async def import_proxies(self, text, replace=False):
        urls = parse_proxies(text)

        def save(db):
            db.execute("BEGIN IMMEDIATE")
            if replace:
                db.execute("DELETE FROM proxies")
                # Keep the old working proxy until its checked replacement is ready.
                db.execute("UPDATE pool SET current_index=NULL, next_index=1, rounds=0, "
                           "next_at=0, retry_at=0, owner='', lease_until=0, checking=NULL")
            existing = {row[0] for row in db.execute("SELECT url FROM proxies")}
            new = [url for url in urls if url not in existing]
            if len(existing) + len(new) > 10000:
                raise ValueError("代理池最多保存 10000 条代理")
            db.executemany("INSERT INTO proxies(url) VALUES(?)", [(url,) for url in new])
            return len(new)
        added = await self._db(save)
        await self.refresh()
        return added

    async def configure(self, enabled=None, interval_seconds=None):
        if interval_seconds is not None and not 10 <= interval_seconds <= 86400:
            raise ValueError("轮换间隔须为 10～86400 秒")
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
        await self._db(save)
        await self.refresh()

    async def rotate(self):
        await self._db(lambda db: db.execute("UPDATE pool SET next_at=0, retry_at=0 WHERE enabled=1"))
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
            state.pop("current_url")
            state.pop("owner")
            state.pop("lease_until")
            return {**state, "counts": counts, "total": sum(counts.values()), "items": items,
                    "page": page, "server_time": time.time()}
        return await self._db(read)

    def _record_attempt(self, proxy, status, elapsed_ms):
        stats = self._pending_stats[proxy]
        stats["attempts"] += 1
        if status is None:
            stats["connection_errors"] += 1
        else:
            stats["successes"] += 200 <= status < 300
            stats["throttled"] += status == 429
            stats["response_ms_sum"] += elapsed_ms
        if self._stats_task is None:
            self._stats_task = asyncio.create_task(self._write_stats(), name="vertex_proxy_stats")

    async def _write_stats(self):
        # Only the event loop mutates counters. Each worker adds its batch atomically.
        try:
            while self._pending_stats:
                with contextlib.suppress(TimeoutError):
                    await asyncio.wait_for(self._stopping.wait(), timeout=3)
                batch, self._pending_stats = self._pending_stats, defaultdict(Counter)
                rows = [(*(counts[key] for key in _STATS_FIELDS), proxy) for proxy, counts in batch.items()]
                try:
                    await self._db(lambda db: db.executemany(_STATS_UPDATE, rows))
                except sqlite3.Error:
                    for proxy, counts in batch.items():
                        self._pending_stats[proxy].update(counts)
                    log.warning("[VERTEX] 代理统计写入失败，稍后重试")
                    if self._stopping.is_set():
                        break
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
                    db.execute("UPDATE pool SET current_url=?, current_index=?, next_at=?, retry_at=0, "
                               "owner='', lease_until=0, checking=NULL, rotations=rotations+1, last_error='' WHERE owner=?",
                               (row["url"], row["id"], time.time() + state["interval_seconds"], self.owner))
                else:
                    db.execute("UPDATE pool SET last_error=? WHERE owner=?", (error, self.owner))
                return True
            if not await self._db(finish) or ok:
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
    async def stream(self, fallback_proxy, timeout, url, **kwargs):
        # Capture the same pool entry as get_client, even when a rotation happens mid-request.
        proxy = self.state["current_url"] if self.state["enabled"] else ""
        async with self.get_client(fallback_proxy, timeout) as client:
            started = time.monotonic()
            received = False
            try:
                async with client.stream("POST", url, **kwargs) as response:
                    received = True
                    if proxy:
                        self._record_attempt(proxy, response.status_code, round((time.monotonic() - started) * 1000))
                    yield response
            except httpx.HTTPError:
                if proxy and not received:
                    self._record_attempt(proxy, None, 0)
                raise

    @contextlib.asynccontextmanager
    async def get_client(self, fallback_proxy, timeout):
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
        try:
            yield item[0]
        except (httpx.ConnectError, httpx.ConnectTimeout, httpx.ProxyError):
            # A broken current proxy should not wait for the next timed rotation.
            await self._db(lambda db: db.execute(
                "UPDATE pool SET next_at=0, retry_at=0, last_error='当前代理连接失败，正在检查下一个' "
                "WHERE enabled=1 AND current_url=?", (url,),
            ))
            raise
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
