import json
import unittest
from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import httpx
from fastapi import Response

from src.api import vertex
from src.converter.anthropic2gemini import _anthropic_usage_from_metadata, gemini_stream_to_anthropic_stream
from src.converter.openai2gemini import _convert_usage_metadata, convert_gemini_to_openai_stream


class VertexEmptyUsageTests(unittest.IsolatedAsyncioTestCase):
    async def request(self, data, *, streaming, prefix="vertex/", check_empty=True):
        content = ("data: " + json.dumps(data) + "\n\n").encode()

        @asynccontextmanager
        async def upstream(*args, **kwargs):
            transport = httpx.MockTransport(lambda request: httpx.Response(200, content=content) if streaming else httpx.Response(200, json=data))
            async with httpx.AsyncClient(transport=transport) as client:
                async with client.stream("POST", "https://example.test") as response:
                    yield response

        pool = SimpleNamespace(stream=upstream, observe_key=lambda *args: None,
                               record_result=lambda *args: None, record_usage=lambda *args: None)
        with patch.multiple(vertex,
                            vertex_proxy_pool=pool,
                            get_config_entries=AsyncMock(return_value={"test": {"key": "test", "project_id": "test"}}),
                            get_vertex_max_retry_credentials=AsyncMock(return_value=1),
                            get_vertex_retries_per_key=AsyncMock(return_value=0),
                            get_vertex_429_backoff_step=AsyncMock(return_value=0),
                            get_config_value=AsyncMock(return_value=False),
                            get_proxy_config=AsyncMock(return_value=None),
                            get_return_thoughts_to_frontend=AsyncMock(return_value=True),
                            get_empty_output_error_enabled=AsyncMock(return_value=check_empty),
                            get_safety_filters=AsyncMock(return_value={})), patch.object(vertex, "log"):
            body = {"model": prefix + "gemini-3.7-flash", "request": {"contents": [{"role": "user", "parts": [{"text": "OK"}]}]}}
            if streaming:
                return [chunk async for chunk in vertex.stream_request(body)]
            return await vertex.non_stream_request(body)

    async def test_empty_response_is_rejected_in_all_vertex_paths(self):
        data = {"candidates": [], "usageMetadata": {"totalTokenCount": 0}}
        for streaming in (False, True):
            for prefix in ("vertex/", "流式抗截断/"):
                with self.subTest(streaming=streaming, prefix=prefix):
                    result = await self.request(data, streaming=streaming, prefix=prefix)
                    error = result[-1] if streaming else result
                    self.assertIsInstance(error, Response)
                    self.assertEqual(error.status_code, 400)
                    self.assertEqual(json.loads(error.body)["error"]["status"], "EMPTY_MODEL_OUTPUT")

    async def test_thought_only_does_not_finish_as_a_successful_empty_reply(self):
        data = {"candidates": [{"content": {"parts": [{"text": "A brief summary", "thought": True}]}, "finishReason": "STOP"}]}
        result = await self.request(data, streaming=True)
        self.assertEqual(result[-1].status_code, 400)

    async def test_nonempty_response_and_disabled_empty_check_are_preserved(self):
        data = {"candidates": [{"content": {"parts": [{"text": "OK"}]}, "finishReason": "STOP"}], "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 1}}
        self.assertEqual((await self.request(data, streaming=False)).status_code, 200)
        chunks = await self.request(data, streaming=True)
        self.assertIn(b'"text": "OK"', chunks[0])
        self.assertEqual(chunks[-1], b"data: [DONE]\n\n")
        self.assertEqual((await self.request({"candidates": []}, streaming=False, check_empty=False)).status_code, 200)

    async def test_anthropic_reads_usage_after_finish(self):
        async def upstream():
            yield b'data: {"candidates":[{"content":{"parts":[{"text":"O"}]},"finishReason":"FINISH_REASON_UNSPECIFIED"}]}\n\n'
            yield b'data: {"candidates":[{"content":{"parts":[{"text":"K"}]},"finishReason":"STOP"}]}\n\n'
            yield b'data: {"usageMetadata":{"promptTokenCount":9,"candidatesTokenCount":4,"thoughtsTokenCount":2}}\n\n'
            yield b'data: [DONE]\n\n'

        chunks = [c async for c in gemini_stream_to_anthropic_stream(upstream(), "test")]
        events = [json.loads(line[6:]) for c in chunks for line in c.splitlines() if line.startswith(b"data: ")]
        self.assertEqual("".join(event.get("delta", {}).get("text", "") for event in events), "OK")
        delta, = [event for event in events if event["type"] == "message_delta"]
        self.assertEqual(delta["usage"], {"input_tokens": 9, "output_tokens": 6})
        self.assertEqual(delta["delta"]["stop_reason"], "end_turn")

    def test_reasoning_tokens_are_counted_as_output(self):
        metadata = {"promptTokenCount": 10, "candidatesTokenCount": 0, "thoughtsTokenCount": 8, "totalTokenCount": 18}
        self.assertEqual(_convert_usage_metadata(metadata), {
            "prompt_tokens": 10, "completion_tokens": 8, "total_tokens": 18,
            "completion_tokens_details": {"reasoning_tokens": 8},
        })
        self.assertEqual(_anthropic_usage_from_metadata(metadata)["output_tokens"], 8)

    def test_zero_placeholder_is_dropped_and_real_interim_usage_is_forwarded(self):
        state = {}
        zero = "data: " + json.dumps({"usageMetadata": {"totalTokenCount": 0}})
        self.assertIsNone(convert_gemini_to_openai_stream(zero, "test", "id", model_state=state, forward_usage_only=True))
        chunk = "data: " + json.dumps({
            "candidates": [{"content": {"parts": [{"text": "OK"}]}}],
            "usageMetadata": {"promptTokenCount": 5, "candidatesTokenCount": 1, "totalTokenCount": 6},
        })
        converted = convert_gemini_to_openai_stream(chunk, "test", "id", model_state=state, forward_usage_only=True)
        payload = json.loads(converted[6:])
        self.assertEqual(payload["choices"][0]["delta"]["content"], "OK")
        self.assertEqual(payload["usage"]["completion_tokens"], 1)
        self.assertIsNone(payload["choices"][0]["finish_reason"])


if __name__ == "__main__":
    unittest.main()
