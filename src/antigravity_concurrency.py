"""Account limits and Vertex key rotation shared by one instance's workers."""

import asyncio
import json
import os
import secrets
from collections import OrderedDict, defaultdict
from concurrent.futures import Future
from contextlib import asynccontextmanager, contextmanager, suppress
from dataclasses import dataclass, field
from functools import lru_cache
from threading import Thread

from config import get_config_value
from src.storage_adapter import close_storage_adapter, get_storage_adapter


LIMIT_KEY = "antigravity_account_concurrency"
DEFAULT_LIMIT = 3
MAX_LIMIT = 1000
_COORDINATOR_ENV = "_GCLI_ANTIGRAVITY_COORDINATOR"
_CATALOG_SLOTS = 64


class CoordinatorUnavailable(Exception):
    pass


class _VertexRotation:
    """Round-robin within the least-used eligible keys, including pinned retries."""

    def __init__(self, size):
        self.counts = [0] * size
        self.levels = defaultdict(OrderedDict)
        self.levels[0] = OrderedDict.fromkeys(range(size))

    def take(self, used, pinned=None):
        index = pinned
        if index is None:
            excluded = set(used) if used else ()
            index = next(
                i for level in sorted(self.levels)
                for i in self.levels[level] if i not in excluded
            )
        count = self.counts[index]
        group = self.levels[count]
        del group[index]
        if not group:
            del self.levels[count]
        self.counts[index] += 1
        self.levels[count + 1][index] = None
        return index


@dataclass(eq=False, slots=True)
class _Ticket:
    account: str
    ready: asyncio.Future | None = None
    group: "_WaitGroup | None" = None
    number: int = 0
    model: str = ""


@dataclass(slots=True)
class _WaitGroup:
    accounts: frozenset
    tickets: dict = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _Catalog:
    names: tuple
    members: frozenset


class AccountQueue:
    def __init__(self, limit=DEFAULT_LIMIT):
        self.limit = limit
        self.active = {}
        self.waiting = {}
        self.sequence = 0
        self._settings_lock = asyncio.Lock()
        # An in-flight request may still use the previous pool size after a reload.
        self.vertex_rotation = lru_cache(maxsize=8)(_VertexRotation)

    def reserve(self, accounts, wait=True, preferred=None, model=""):
        if isinstance(accounts, _Catalog):
            names, eligible = accounts.names, accounts.members
        else:
            names, eligible = accounts, frozenset(accounts) if len(accounts) > 1 else None
        if not names:
            return None
        if preferred not in (eligible if eligible is not None else names):
            preferred = names[0]
        group = self.waiting.get(eligible) if eligible is not None else None
        # Every account in a group with waiters is already full.
        if group is None:
            active = self.active.get(preferred, 0)
            if active < self.limit:
                self.active[preferred] = active + 1
                return _Ticket(preferred)
            for account in names:
                active = self.active.get(account, 0)
                if active < self.limit:
                    self.active[account] = active + 1
                    return _Ticket(account)
        if not wait:
            return None
        if group is None:
            if eligible is None:
                eligible = frozenset(names)
            group = self.waiting.get(eligible)
            if group is None:
                group = self.waiting[eligible] = _WaitGroup(eligible)
        self.sequence += 1
        ticket = _Ticket(preferred, asyncio.get_running_loop().create_future(), group, self.sequence, model)
        group.tickets[ticket] = None
        return ticket

    def _dequeue(self, ticket):
        group = ticket.group
        del group.tickets[ticket]
        if not group.tickets:
            del self.waiting[group.accounts]
        ticket.group = None

    def release(self, ticket):
        if ticket.group is not None:
            self._dequeue(ticket)
            ticket.ready.cancel()
            return
        account = ticket.account
        self.active[account] -= 1
        self._admit(account)
        if not self.active[account]:
            del self.active[account]

    def _admit(self, account):
        while self.waiting and self.active[account] < self.limit:
            ticket = min(
                (next(iter(group.tickets)) for group in self.waiting.values() if account in group.accounts),
                key=lambda waiting: waiting.number,
                default=None,
            )
            if ticket is None:
                break
            self._dequeue(ticket)
            self.active[account] += 1
            ticket.account = account
            ticket.ready.set_result(account)

    def snapshot(self):
        accounts = {name: [active, 0] for name, active in self.active.items()}
        queued_models = {}
        for group in self.waiting.values():
            for ticket in group.tickets:
                accounts.setdefault(ticket.account, [0, 0])[1] += 1
                if ticket.model:
                    row = queued_models.setdefault(ticket.model, {"queued": 0, "max_candidates": 0})
                    row["queued"] += 1
                    row["max_candidates"] = max(row["max_candidates"], len(group.accounts))
        return {
            "limit": self.limit,
            "active": sum(active for active, _ in accounts.values()),
            "queued": sum(queued for _, queued in accounts.values()),
            "accounts": accounts,
            "queued_models": queued_models,
        }

    async def load(self):
        value = await get_config_value(LIMIT_KEY, DEFAULT_LIMIT)
        self.limit = value if type(value) is int and 1 <= value <= MAX_LIMIT else DEFAULT_LIMIT

    async def configure(self, limit):
        if type(limit) is not int or not 1 <= limit <= MAX_LIMIT:
            raise ValueError("账号并发上限无效")
        async with self._settings_lock:
            if limit == self.limit:
                return
            storage = await get_storage_adapter()
            if not await storage.set_config(LIMIT_KEY, limit):
                raise CoordinatorUnavailable("无法保存 AN 并发上限")
            self.limit = limit
            for account in self.active:
                self._admit(account)


def _send(writer, message):
    writer.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")


async def _serve_worker(reader, writer, queue, token):
    tickets = {}
    catalogs = {}

    def admitted(ready, request_id):
        if not ready.cancelled() and request_id in tickets and not writer.is_closing():
            _send(writer, (request_id, True, ready.result()))

    try:
        async with asyncio.timeout(5):
            supplied = (await reader.readline()).rstrip(b"\r\n")
        if not secrets.compare_digest(supplied, token):
            return
        writer.write(b"ok\n")
        while line := await reader.readline():
            command, request_id, *args = json.loads(line)
            if command == "vertex":
                size, used, pinned = args
                index = queue.vertex_rotation(size).take(used, pinned)
                _send(writer, (request_id, True, index))
            elif command == "acquire":
                accounts, wait, preferred, model = args
                if isinstance(accounts, int):
                    accounts = catalogs[accounts]
                ticket = queue.reserve(accounts, wait, preferred, model)
                if ticket is not None:
                    tickets[request_id] = ticket
                if ticket is None or ticket.group is None:
                    _send(writer, (request_id, True, ticket.account if ticket is not None else None))
                else:
                    ticket.ready.add_done_callback(lambda ready, rid=request_id: admitted(ready, rid))
            elif command == "catalog":
                names = tuple(args[0])
                catalogs[request_id] = _Catalog(names, frozenset(names))
            elif command == "release":
                if ticket := tickets.pop(request_id, None):
                    queue.release(ticket)
            elif command == "snapshot":
                _send(writer, (request_id, True, queue.snapshot()))
            elif command == "configure":
                try:
                    await queue.configure(args[0])
                    _send(writer, (request_id, True, None))
                except (ValueError, CoordinatorUnavailable) as exc:
                    _send(writer, (request_id, False, str(exc)))
            await writer.drain()
    except (OSError, TimeoutError, ValueError):
        pass
    finally:
        for ticket in tickets.values():
            queue.release(ticket)
        tickets.clear()
        writer.close()
        with suppress(OSError):
            await writer.wait_closed()


class AntigravityConcurrency:
    def __init__(self):
        self.queue = AccountQueue()
        self.writer = None
        self.listener = None
        self.sequence = 0
        self.waiting = {}
        self.running = {}
        self.catalogs = {}
        self.remote = False

    async def start(self):
        address = os.environ.get(_COORDINATOR_ENV)
        if not address:
            await self.queue.load()
            return
        port, token = address.split(":", 1)
        self.remote = True
        async with asyncio.timeout(5):
            reader, writer = await asyncio.open_connection("127.0.0.1", int(port), limit=4 * 1024 * 1024)
            try:
                writer.write(token.encode() + b"\n")
                await writer.drain()
                if await reader.readline() != b"ok\n":
                    raise CoordinatorUnavailable("无法连接 AN 并发调度")
            except BaseException:
                writer.close()
                raise
        self.writer = writer
        self.listener = asyncio.create_task(self._listen(reader), name="an-concurrency")

    async def _listen(self, reader):
        try:
            while line := await reader.readline():
                request_id, ok, result = json.loads(line)
                waiter = self.waiting.get(request_id)
                if waiter is not None and not waiter.done():
                    if ok:
                        waiter.set_result(result)
                    else:
                        waiter.set_exception(CoordinatorUnavailable(result))
        except (OSError, ValueError):
            pass
        finally:
            self.writer.close()
            for waiter in self.waiting.values():
                if not waiter.done():
                    waiter.set_exception(CoordinatorUnavailable("AN 并发调度连接已关闭"))
            for task in set(self.running.values()):
                task.cancel()

    async def stop(self):
        if self.listener is not None:
            self.writer.close()
            self.listener.cancel()
            with suppress(asyncio.CancelledError, OSError):
                await self.listener
            with suppress(OSError):
                await self.writer.wait_closed()

    def _submit(self, command, *args):
        if not self.writer or self.writer.is_closing():
            raise CoordinatorUnavailable("AN 并发调度暂不可用")
        self.sequence += 1
        request_id = self.sequence
        waiter = asyncio.get_running_loop().create_future()
        _send(self.writer, (command, request_id, *args))
        self.waiting[request_id] = waiter
        return request_id, waiter

    async def _query(self, command, *args):
        request_id, waiter = self._submit(command, *args)
        try:
            async with asyncio.timeout(10):
                return await waiter
        except TimeoutError as exc:
            raise CoordinatorUnavailable("AN 并发调度响应超时") from exc
        finally:
            self.waiting.pop(request_id, None)

    @asynccontextmanager
    async def slot(self, accounts, *, wait=True, preferred=None, model=""):
        if isinstance(accounts, str):
            accounts = (accounts,)
        if self.remote and (not self.writer or self.writer.is_closing()):
            raise CoordinatorUnavailable("AN 并发调度暂不可用")
        if len(accounts) >= 32:
            key = id(accounts)
            if key not in self.catalogs:
                index = len(self.catalogs)
                if index >= _CATALOG_SLOTS:
                    _, index = self.catalogs.pop(next(iter(self.catalogs)))
                catalog = accounts if self.remote else _Catalog(accounts, frozenset(accounts))
                self.catalogs[key] = (catalog, index)
                if self.remote:
                    _send(self.writer, ("catalog", index, accounts))
            catalog, index = self.catalogs[key]
            accounts = index if self.remote else catalog
        if not self.remote:
            ticket = self.queue.reserve(accounts, wait, preferred, model)
            try:
                if ticket is not None and ticket.group is not None:
                    await asyncio.shield(ticket.ready)
                yield ticket.account if ticket is not None else None
            finally:
                if ticket is not None:
                    self.queue.release(ticket)
            return

        request_id, waiter = self._submit("acquire", accounts, wait, preferred, model)
        try:
            account = await waiter
            self.waiting.pop(request_id, None)
            if self.writer.is_closing():
                raise CoordinatorUnavailable("AN 并发调度暂不可用")
            if account is not None:
                self.running[request_id] = asyncio.current_task()
            yield account
        finally:
            self.waiting.pop(request_id, None)
            self.running.pop(request_id, None)
            if not self.writer.is_closing():
                _send(self.writer, ("release", request_id))

    async def snapshot(self):
        return await self._query("snapshot") if self.remote else self.queue.snapshot()

    async def take_vertex_key(self, size, used, pinned=None):
        if self.remote:
            return await self._query("vertex", size, used, pinned)
        return self.queue.vertex_rotation(size).take(used, pinned)

    async def configure(self, limit):
        if self.remote:
            await self._query("configure", limit)
        else:
            await self.queue.configure(limit)


antigravity_concurrency = AntigravityConcurrency()


@contextmanager
def shared_coordinator():
    """Run the scheduler in the supervisor, so worker restarts keep its state."""
    ready = Future()
    token = secrets.token_hex(32)

    async def run():
        queue = AccountQueue()
        stop = asyncio.Event()
        try:
            await queue.load()
            server = await asyncio.start_server(
                lambda reader, writer: _serve_worker(reader, writer, queue, token.encode()),
                "127.0.0.1", 0, limit=4 * 1024 * 1024,
            )
            async with server:
                ready.set_result((server.sockets[0].getsockname()[1], asyncio.get_running_loop(), stop))
                await stop.wait()
        finally:
            await close_storage_adapter()

    def serve():
        try:
            asyncio.run(run())
        except Exception as exc:
            if not ready.done():
                ready.set_exception(exc)
            else:
                raise

    thread = Thread(target=serve, name="an-concurrency-supervisor", daemon=True)
    thread.start()
    port, loop, stop = ready.result()
    os.environ[_COORDINATOR_ENV] = f"{port}:{token}"
    try:
        yield
    finally:
        os.environ.pop(_COORDINATOR_ENV, None)
        loop.call_soon_threadsafe(stop.set)
        thread.join()
