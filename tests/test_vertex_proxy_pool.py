import asyncio
import contextlib
import tempfile
import time
import unittest
from pathlib import Path
from unittest.mock import AsyncMock, call, patch

import httpx

from src.api import vertex
from src.antigravity_concurrency import AccountQueue, AntigravityConcurrency, shared_coordinator
from src.vertex_proxy_pool import VertexProxyPool, parse_proxies


class ProxyPoolTests(unittest.IsolatedAsyncioTestCase):
    async def asyncSetUp(self):
        self.directory = tempfile.TemporaryDirectory()
        self.pool = VertexProxyPool(str(Path(self.directory.name) / "pool.sqlite3"))
        await self.pool.start()
        self.pool._task.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await self.pool._task
        self.pool._task = None
        await self.pool.import_proxies("one.test:8001:user:pass\ntwo.test:8002:user:pass\nthree.test:8003:user:pass")
        await self.pool.configure(True)

    async def asyncTearDown(self):
        await self.pool.stop()
        self.directory.cleanup()

    def test_import_encoding_deduplication_and_safe_errors(self):
        urls = parse_proxies("server.test:80:user:p@ss:word\nserver.test:80:user:p@ss:word")
        self.assertEqual(urls, ["http://user:p%40ss%3Aword@server.test:80"])
        with self.assertRaisesRegex(ValueError, "第 1 行代理格式不正确") as error:
            parse_proxies("http://secret:password@server.test:99999")
        self.assertNotIn("password", str(error.exception))

    async def test_counts_400_as_success_without_changing_other_failures(self):
        proxy = "http://user:pass@one.test:8001"
        for status in (200, 400, 429, 502):
            self.pool._record_attempt(proxy, status)
            self.pool.record_result(proxy, status)
            self.pool.record_usage("gemini-3.7-flash", status, 1, int(status == 429), 0, 0)
        await self.pool.stop()
        stats = (await self.pool.status())["items"][0]["stats"]
        self.assertEqual((stats["attempts"], stats["successes"], stats["throttled"]), (4, 2, 1))
        self.assertEqual((stats["final_requests"], stats["final_successes"]), (4, 2))
        rows = (await self.pool.usage(15))["rows"]
        self.assertEqual(sum(row["requests"] for row in rows), 4)
        self.assertEqual(sum(row["succeeded"] for row in rows), 2)
        self.assertEqual(sum(row["final_429"] for row in rows), 1)

    async def test_workers_share_order_skip_bad_and_wrap(self):
        worker = VertexProxyPool(self.pool.path)
        worker._probe = self.pool._probe = AsyncMock(side_effect=lambda url: ("two.test" not in url, 20, ""))
        claims = await asyncio.gather(self.pool._claim(), worker._claim())
        self.assertEqual(sum(claims), 1)
        leader = self.pool if claims[0] else worker
        await leader._rotate()
        self.assertEqual((await self.pool.status())["current_index"], 1)
        await self.pool.rotate()
        self.assertTrue(await worker._claim())
        await worker._rotate()
        status = await self.pool.status()
        self.assertEqual(status["current_index"], 3)
        self.assertEqual(status["counts"], {"healthy": 2, "failed": 1})
        self.assertNotIn("password", str(status))
        self.assertNotIn("url", status["items"][0])
        await self.pool.rotate()
        self.assertTrue(await self.pool._claim())
        await self.pool._rotate()
        self.assertEqual((await worker.status())["current_index"], 1)

    async def test_preflight_keeps_current_until_deadline_and_all_bad_keeps_current(self):
        self.pool._probe = AsyncMock(return_value=(True, 10, ""))
        self.assertTrue(await self.pool._claim())
        await self.pool._rotate()
        await self.pool._db(lambda db: db.execute("UPDATE pool SET next_at=?", (time.time() + .15,)))
        self.assertTrue(await self.pool._claim())
        rotation = asyncio.create_task(self.pool._rotate())
        await asyncio.sleep(.04)
        self.assertEqual((await self.pool.status())["current_index"], 1)
        await rotation
        self.assertEqual((await self.pool.status())["current_index"], 2)
        self.pool._probe = AsyncMock(return_value=(False, None, "连接超时"))
        await self.pool.rotate()
        self.assertTrue(await self.pool._claim())
        await self.pool._rotate()
        status = await self.pool.status()
        self.assertEqual(status["current_index"], 2)
        self.assertGreater(status["retry_at"], time.time())

    async def test_replace_revokes_old_probe_and_hides_credentials(self):
        self.assertTrue(await self.pool._claim())
        self.assertEqual(await self.pool.import_proxies("new.test:9000:user:secret", replace=True), 1)
        self.pool._probe = AsyncMock(return_value=(True, 1, ""))
        await self.pool._rotate()
        self.pool._probe.assert_not_awaited()
        status = await self.pool.status()
        self.assertEqual(status["total"], 1)
        self.assertEqual(status["items"][0]["id"], 1)
        self.assertNotIn("secret", str(status))

    async def test_interval_change_keeps_current_and_adjusts_deadline(self):
        self.pool._probe = AsyncMock(return_value=(True, 10, ""))
        self.assertTrue(await self.pool._claim())
        await self.pool._rotate()
        original = await self.pool.status()
        await self.pool.configure(interval_seconds=60)
        updated = await self.pool.status()
        self.assertEqual(updated["interval_seconds"], 60)
        self.assertTrue(updated["enabled"])
        self.assertEqual(updated["current_index"], original["current_index"])
        self.assertAlmostEqual(updated["next_at"], original["next_at"] - 120)

    async def test_existing_locks_are_released_without_losing_stats(self):
        await self.pool._db(lambda db: db.execute(
            "UPDATE proxies SET status='blocked', attempts=150, throttled=140 WHERE id=2"))
        worker = VertexProxyPool(self.pool.path)
        await worker.start()
        await worker.stop()
        row = (await self.pool.status())["items"][1]
        self.assertEqual(row["status"], "pending")
        self.assertEqual(row["stats"]["attempts"], 150)
        self.assertEqual(row["stats"]["throttled"], 140)

    async def test_delete_selected_preserves_stats_order_and_rotation(self):
        self.pool._probe = AsyncMock(return_value=(True, 10, ""))
        self.assertTrue(await self.pool._claim())
        await self.pool._rotate()
        await self.pool._db(lambda db: db.execute("UPDATE proxies SET attempts=9, successes=7 WHERE id=1"))
        before = await self.pool.status()
        self.assertEqual(await self.pool.delete_proxies([2, 2, 999]), 1)
        after = await self.pool.status()
        self.assertEqual([row["id"] for row in after["items"]], [1, 3])
        self.assertEqual(after["items"][0]["stats"], before["items"][0]["stats"])
        for field in ("current_index", "next_index", "next_at", "interval_seconds"):
            self.assertEqual(after[field], before[field])

    async def test_delete_current_revokes_probe_and_moves_to_next(self):
        self.pool._probe = AsyncMock(return_value=(True, 10, ""))
        self.assertTrue(await self.pool._claim())
        await self.pool._rotate()
        await self.pool.rotate()
        self.assertTrue(await self.pool._claim())
        old_url = self.pool.state["current_url"]
        self.assertEqual(await self.pool.delete_proxies([1]), 1)
        self.assertEqual(self.pool.state["current_url"], old_url)
        self.assertIsNone(self.pool.state["current_index"])
        self.pool._probe.reset_mock()
        await self.pool._rotate()
        self.pool._probe.assert_not_awaited()
        self.assertTrue(await self.pool._claim())
        await self.pool._rotate()
        self.assertEqual((await self.pool.status())["current_index"], 2)

    async def test_delete_all_disables_empty_pool(self):
        self.assertEqual(await self.pool.delete_proxies([1, 2, 3]), 3)
        state = await self.pool.status()
        self.assertEqual(state["total"], 0)
        self.assertFalse(state["enabled"])
        self.assertIsNone(state["current_index"])

    async def test_skip_uses_current_visit_and_combines_connection_failures(self):
        await self.pool._db(lambda db: db.execute(
            "UPDATE proxies SET attempts=1000, throttled=900 WHERE id=1"))
        self.pool._probe = AsyncMock(return_value=(True, 10, ""))
        self.assertTrue(await self.pool._claim())
        await self.pool._rotate()
        await self.pool._db(lambda db: db.execute(
            "UPDATE proxies SET attempts=1099, throttled=972, connection_errors=5 WHERE id=1"))
        await self.pool.configure(block_after_requests=100)
        self.assertEqual((await self.pool.status())["items"][0]["status"], "healthy")
        await self.pool._db(lambda db: db.execute("UPDATE proxies SET attempts=1100 WHERE id=1"))
        await self.pool.configure(block_after_requests=100)
        state = await self.pool.status()
        self.assertEqual(state["items"][0]["status"], "skipped")
        self.assertEqual(state["current_index"], 1)
        self.assertEqual(state["next_at"], 0)
        self.assertEqual(state["items"][0]["stats"]["attempts"], 1100)

    async def test_six_connection_failures_skip_current_visit_across_workers(self):
        await self.pool._db(lambda db: db.execute(
            "UPDATE proxies SET attempts=10000, successes=9900, connection_errors=100 WHERE id=1"))
        self.pool._probe = AsyncMock(return_value=(True, 10, ""))
        self.assertTrue(await self.pool._claim())
        await self.pool._rotate()
        await self.pool._db(lambda db: db.execute(
            "UPDATE proxies SET attempts=10005, connection_errors=105 WHERE id=1"))
        await self.pool.configure(block_after_requests=1000000)
        self.assertEqual((await self.pool.status())["items"][0]["status"], "healthy")
        other = VertexProxyPool(self.pool.path)
        other._record_attempt(self.pool.state["current_url"], None)
        await other.stop()
        state = await self.pool.status()
        self.assertEqual(state["items"][0]["status"], "skipped")
        self.assertIn("连接失败超过 5 次", state["items"][0]["error"])
        self.assertEqual(state["next_at"], 0)
        self.assertEqual(state["current_index"], 1)
        for expected in (2, 3, 1):
            self.assertTrue(await self.pool._claim())
            await self.pool._rotate()
            self.assertEqual((await self.pool.status())["current_index"], expected)
            await self.pool.rotate()
        await self.pool.configure(block_after_requests=1000000)
        self.assertEqual((await self.pool.status())["items"][0]["status"], "healthy")

    async def test_current_page_accounts_for_deleted_proxies(self):
        await self.pool.import_proxies("\n".join(f"proxy{i}.test:8080" for i in range(60)), replace=True)
        await self.pool._db(lambda db: db.execute("UPDATE pool SET current_index=60"))
        self.assertEqual((await self.pool.status())["current_page"], 2)
        await self.pool._db(lambda db: db.execute("DELETE FROM proxies WHERE id<=20"))
        self.assertEqual((await self.pool.status())["current_page"], 1)

    async def test_connection_retry_stops_once_output_is_emitted(self):
        class BrokenStream(httpx.AsyncByteStream):
            def __init__(self, chunk):
                self.chunk = chunk

            async def __aiter__(self):
                yield self.chunk
                raise httpx.ReadError("Disconnected")

        output = b'data: {"candidates":[{"content":{"parts":[{"text":"OK"}]}}]}\n\n'
        metadata = b'data: {"responseId":"discarded-attempt"}\n\n'
        proxy = "http://user:pass@one.test:8001"
        for prefix, streaming, after_output in [
            ("vertex/", False, False), ("vertex/", True, False),
            ("流式抗截断/", True, False), ("vertex/", True, True),
        ]:
            calls = []

            def upstream(request):
                calls.append(request)
                if len(calls) == 1:
                    if not streaming:
                        raise httpx.ConnectError("Disconnected")
                    return httpx.Response(200, stream=BrokenStream(output if after_output else metadata))
                return httpx.Response(200, content=output) if streaming else httpx.Response(200, json={
                    "candidates": [{"content": {"parts": [{"text": "OK"}]}}],
                })

            self.pool.state.update(current_url=proxy)
            previous = self.pool._clients.pop(proxy, None)
            if previous:
                await previous[0].aclose()
            self.pool._clients[proxy] = [httpx.AsyncClient(transport=httpx.MockTransport(upstream)), 0]
            body = {"model": prefix + "gemini-4-argon", "request": {"contents": []}}
            with patch.multiple(
                vertex, vertex_proxy_pool=self.pool,
                get_config_entries=AsyncMock(return_value={i: {"key": str(i), "project_id": "test"} for i in range(2)}),
                get_vertex_max_retry_credentials=AsyncMock(return_value=2),
                get_vertex_retries_per_key=AsyncMock(return_value=0),
                get_credential_retry_interval=AsyncMock(return_value=0),
                get_vertex_429_backoff_step=AsyncMock(return_value=.5),
                get_config_value=AsyncMock(return_value=False),
                get_empty_output_error_enabled=AsyncMock(return_value=True),
                get_return_thoughts_to_frontend=AsyncMock(return_value=False),
                get_proxy_config=AsyncMock(return_value=None), get_safety_filters=AsyncMock(return_value={}),
            ):
                if streaming:
                    events = [event async for event in vertex.stream_request(body)]
                    text = b"".join(event for event in events if isinstance(event, bytes))
                    self.assertEqual(text.count(b'OK'), 1)
                    self.assertNotIn(b"discarded-attempt", text)
                    if after_output:
                        self.assertEqual(events[-1].status_code, 502)
                else:
                    self.assertEqual((await vertex.non_stream_request(body)).status_code, 200)
            self.assertEqual(len(calls), 1 if after_output else 2)
        await self.pool.stop()
        stats = (await self.pool.status())["items"][0]["stats"]
        self.assertEqual((stats["final_requests"], stats["final_successes"]), (4, 3))
        self.assertEqual(stats["connection_errors"], 4)

    async def test_stream_survives_switch_and_old_connections_drain(self):
        class Stream(httpx.AsyncByteStream):
            async def __aiter__(self):
                yield b"first"
                yield b"second"

        old_url = "http://one.test:8001"
        old = httpx.AsyncClient(transport=httpx.MockTransport(lambda request: httpx.Response(200, stream=Stream())))
        self.pool.state = {"enabled": True, "current_url": old_url}
        self.pool._clients[old_url] = [old, 0]
        # The normal request path must not wait for the client-creation lock or SQL.
        async with self.pool._client_lock:
            async with asyncio.timeout(.2), self.pool.get_client(None, 30) as client:
                self.assertIs(client, old)
        async with self.pool.get_client(None, 30) as client:
            async with client.stream("POST", "https://aiplatform.googleapis.com/") as response:
                chunks = response.aiter_bytes()
                self.assertEqual(await anext(chunks), b"first")
                self.pool.state = {"enabled": True, "current_url": "http://new.test:9000"}
                await self.pool._retire_clients()
                self.assertFalse(old.is_closed)
                with patch("src.vertex_proxy_pool.http_client.get_client_kwargs", new=AsyncMock(return_value={
                    "transport": httpx.MockTransport(lambda request: httpx.Response(200, text="new")),
                })):
                    async with self.pool.get_client(None, 30) as new:
                        self.assertEqual((await new.get("https://aiplatform.googleapis.com/")).text, "new")
                        self.assertIsNot(new, old)
                self.assertEqual(await anext(chunks), b"second")
        self.assertTrue(old.is_closed)
        self.assertNotIn(old_url, self.pool._clients)

    async def test_first_enable_keeps_existing_proxy_until_pool_ready(self):
        self.pool.state = {"enabled": True, "current_url": ""}
        existing = object()
        with patch("src.vertex_proxy_pool.http_client._get_or_create_client", new=AsyncMock(return_value=existing)) as create:
            async with self.pool.get_client("http://existing.test:8000", 30) as client:
                self.assertIs(client, existing)
            self.assertEqual(create.call_args.kwargs["proxy"], "http://existing.test:8000")

    async def test_workers_merge_attempt_stats_after_rotation(self):
        other = VertexProxyPool(self.pool.path)
        self.pool._probe = AsyncMock(return_value=(True, 10, ""))
        self.assertTrue(await self.pool._claim())
        await self.pool._rotate()
        await self.pool.refresh()
        url = self.pool.state["current_url"]
        self.pool._record_attempt(url, 200)
        other._record_attempt(url, 429)
        other._record_attempt(url, None)
        await self.pool.rotate()
        self.assertTrue(await self.pool._claim())
        await self.pool._rotate()
        await asyncio.gather(self.pool.stop(), other.stop())
        state = await self.pool.status()
        self.assertEqual(state["items"][0]["stats"], {
            "attempts": 3, "successes": 1, "throttled": 1, "connection_errors": 1,
            "final_requests": 0, "final_successes": 0,
        })
        self.assertEqual(state["current_stats"]["attempts"], 0)
        self.assertNotIn("avg_response_ms", state["current_stats"])

    async def test_high_429_rate_skips_across_workers_and_reuses_next_round(self):
        other = VertexProxyPool(self.pool.path)
        self.pool._probe = AsyncMock(return_value=(True, 10, ""))
        self.assertTrue(await self.pool._claim())
        await self.pool._rotate()
        await self.pool.refresh()
        url = self.pool.state["current_url"]
        for _ in range(37):
            self.pool._record_attempt(url, 429)
            other._record_attempt(url, 429)
        for _ in range(12):
            self.pool._record_attempt(url, 200)
            other._record_attempt(url, 200)
        self.pool._record_attempt(url, 429)
        other._record_attempt(url, 200)
        await asyncio.gather(self.pool._stats_task, other._stats_task)
        self.assertEqual((await self.pool.status())["items"][0]["status"], "healthy")

        other._record_attempt(url, 429)
        await other._stats_task
        state = await self.pool.status()
        self.assertEqual(state["items"][0]["status"], "skipped")
        self.assertEqual(state["items"][0]["stats"]["attempts"], 101)
        self.assertEqual(state["current_index"], 1)

        for expected in (2, 3, 1):
            self.assertTrue(await self.pool._claim())
            await self.pool._rotate()
            self.assertEqual((await self.pool.status())["current_index"], expected)
            await self.pool.rotate()
        await self.pool.configure(block_after_requests=100)
        state = await self.pool.status()
        self.assertEqual(state["items"][0]["status"], "healthy")
        self.assertEqual(state["items"][0]["stats"]["attempts"], 101)
        await other.stop()

    async def test_429_waits_increase_and_respect_retry_after(self):
        async def upstream(request):
            headers = {"Retry-After": "4"} if len(calls) == 2 else {}
            calls.append(request)
            details = [{"@type": "type.googleapis.com/google.rpc.RetryInfo", "retryDelay": "3.5s"}] if len(calls) == 7 else []
            return httpx.Response(429, headers=headers, json={"error": {"message": "Resource exhausted", "details": details}})

        calls = []
        proxy = "http://user:pass@one.test:8001"
        self.pool.state.update(current_url=proxy)
        self.pool._clients[proxy] = [httpx.AsyncClient(transport=httpx.MockTransport(upstream)), 0]
        body = {"model": "vertex/gemini-4-argon", "request": {"contents": []}}
        with patch.multiple(
            vertex, vertex_proxy_pool=self.pool,
            get_config_entries=AsyncMock(return_value={i: {"key": str(i), "project_id": "test"} for i in range(6)}),
            get_vertex_max_retry_credentials=AsyncMock(return_value=5),
            get_vertex_retries_per_key=AsyncMock(return_value=0),
            get_credential_retry_interval=AsyncMock(return_value=.5),
            get_vertex_429_backoff_step=AsyncMock(return_value=.5),
            get_config_value=AsyncMock(return_value=False),
            get_empty_output_error_enabled=AsyncMock(return_value=True),
            get_return_thoughts_to_frontend=AsyncMock(return_value=False),
            get_proxy_config=AsyncMock(return_value=None), get_safety_filters=AsyncMock(return_value={}),
        ), patch("src.api.vertex.asyncio.sleep", new_callable=AsyncMock) as sleep:
            result = await vertex.non_stream_request(body)
            self.assertEqual(result.status_code, 429)
            self.assertEqual(len(calls), 5)
            self.assertEqual(sleep.await_args_list, [call(.5), call(1), call(4), call(2)])
            vertex.get_config_value.return_value = True
            sleep.reset_mock()
            with patch("src.api.vertex.uniform", return_value=.25):
                result = await vertex.non_stream_request(body)
        self.assertEqual(result.status_code, 429)
        self.assertEqual(len(calls), 8)
        ids = [r.headers["x-goog-api-key"] for r in calls]
        self.assertEqual(len(set(ids[:6])), 6)
        self.assertEqual(ids[6:], ids[:2])
        self.assertEqual(sleep.await_args_list, [call(1.25), call(3.75)])
        await self.pool.stop()
        self.assertEqual((await self.pool.status())["items"][0]["stats"]["throttled"], 8)
        row, = (await self.pool.usage(15))["rows"]
        self.assertEqual((row["requests"], row["final_429"], row["attempts"], row["exhausted"]), (2, 2, 8, 8))

    async def test_usage_merges_workers_and_separates_recovery_from_failure(self):
        other = VertexProxyPool(self.pool.path)
        self.pool.observe_key("model", "one", 200)
        other.observe_key("model", "one", 429)
        other.observe_key("model", "two", 403)
        self.pool.record_usage("model", 200, 2, 1, 1, 0)
        other.record_usage("model", 429, 3, 3, 0, 3)
        await asyncio.gather(self.pool.stop(), other.stop())
        row, = (await self.pool.usage(1440))["rows"]
        self.assertEqual((row["requests"], row["succeeded"], row["recovered"], row["final_429"]), (2, 1, 1, 1))
        self.assertEqual((row["attempts"], row["throttled"], row["quota"], row["exhausted"]), (5, 4, 1, 3))
        self.assertEqual((await self.pool.usage(15))["outcomes"], [
            {"model": "model", "seen": 2, "ok": 1, "limited": 1, "mixed": 1, "denied": 1},
        ])


class VertexRotationTests(unittest.IsolatedAsyncioTestCase):
    async def test_shared_progress_with_pinned_retries_and_exclusions(self):
        a, b = AntigravityConcurrency(), AntigravityConcurrency()
        with patch.object(AccountQueue, "load", AsyncMock()), shared_coordinator():
            await asyncio.gather(a.start(), b.start())
            try:
                first = await a.take_vertex_key(3, [])
                self.assertEqual(await a.take_vertex_key(3, [first], first), first)
                picks = [await w.take_vertex_key(3, []) for w in (b, a, b, a)]
                self.assertEqual(picks, [1, 2, 1, 2])
                self.assertEqual(await b.take_vertex_key(3, [first]), 1)
                self.assertEqual(await a.take_vertex_key(3, []), first)
            finally:
                await asyncio.gather(a.stop(), b.stop())


if __name__ == "__main__":
    unittest.main()
