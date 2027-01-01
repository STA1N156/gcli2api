import copy
import unittest
from unittest.mock import AsyncMock, patch

from src.api.antigravity import wrap_cli_request, build_antigravity_headers
from src.antigravity_identity import order_request, update_model_enums
from src.converter.antigravity_fix import normalize_antigravity_request

class AntigravityIdentityTests(unittest.IsolatedAsyncioTestCase):
    async def normalized(self, payload):
        with patch("config.get_return_thoughts_to_frontend", AsyncMock(return_value=True)):
            out = await normalize_antigravity_request(copy.deepcopy(payload))
        model = out.pop("model")
        result, _ = await wrap_cli_request(out, model, "project")
        return order_request(result)

    async def test_bare_models_resolve_to_account_catalog_ids(self):
        for requested, level, expected in (
            ("gemini-4-hydrogen", None, "gemini-4-hydrogen-high"),
            ("gemini-4-hydrogen", "MEDIUM", "gemini-4-hydrogen-medium"),
            ("gemini-4-neon", "XHIGH", "gemini-4-neon-xhigh"),
            ("gemini-4-carbon", None, "gemini-4-carbon-high"),
            ("gemini-3.8-flash", None, "gemini-3.8-flash-tiered"),
            ("gemini-4-hydrogen-tiered-xhigh", None, "gemini-4-hydrogen-tiered-xhigh"),
        ):
            with self.subTest(model=requested, level=level):
                payload = {"model": requested}
                if level:
                    payload["thinkingConfig"] = {"thinkingLevel": level}
                self.assertEqual((await self.normalized(payload))["model"], expected)

    async def test_cli_agent_keeps_tools_and_thinking(self):
        body = await self.normalized({"model":"gemini-3.8-flash-medium","contents":[{"role":"user","parts":[{"text":"Hi"}]}],
            "tools":[{"functionDeclarations":[{"name":"a","parameters":{"type":"object"}},{"name":"b","parameters":{"type":"object"}}]}]})
        self.assertEqual(body["requestType"],"agent")
        request=body["request"]
        self.assertEqual(len(request["tools"]),1)
        self.assertEqual(len(request["tools"][0]["functionDeclarations"]),2)
        self.assertEqual(request["tools"][0]["functionDeclarations"][0]["parameters"]["type"],"OBJECT")
        self.assertEqual(request["generationConfig"]["thinkingConfig"],{"thinkingLevel":"MEDIUM","includeThoughts":True})
        self.assertEqual(len(request["labels"]),10)
        self.assertEqual(request["labels"]["trajectory_source"], "CORTEX_TRAJECTORY_SOURCE_CLI")
        self.assertEqual(request["labels"]["cascade_id"], request["labels"]["root_cascade_id"])
        self.assertEqual(request["labels"]["last_step_index"], "0")
        self.assertEqual(request["labels"]["request_id"], request["labels"]["trajectory_id"] + "-0")
        self.assertTrue(body["requestId"].endswith("/1"))
        self.assertNotIn("toolConfig",request)
        self.assertNotIn("safetySettings",request)
        self.assertEqual(list(body),["project","requestId","request","model","userAgent","requestType"])

    async def test_claude_forced_tools_and_stable_ids(self):
        payload={"model":"claude-sonnet-4-6","contents":[{"role":"model","parts":[{"functionCall":{"name":"a","args":{"x":1}}}]},{"role":"user","parts":[{"functionResponse":{"name":"a","response":{"ok":True}}}]}],
            "tools":[{"functionDeclarations":[{"name":"a","parameters":{"type":"object"}}]}],"toolConfig":{"functionCallingConfig":{"mode":"ANY"}},"thinkingConfig":{"thinking_budget":512}}
        first=await self.normalized(payload);again=await self.normalized(payload)
        request=first["request"]
        self.assertEqual(first["requestType"],"agent")
        self.assertNotIn("thinkingConfig",request["generationConfig"])
        call=request["contents"][0]["parts"][0]["functionCall"]["id"]
        self.assertEqual(call,request["contents"][1]["parts"][0]["functionResponse"]["id"])
        self.assertEqual(call,again["request"]["contents"][0]["parts"][0]["functionCall"]["id"])

    async def test_claude_preserves_all_tools_and_plain_history(self):
        body = await self.normalized({"model": "claude-sonnet-5-5-medium",
            "contents": [{"role": "user", "parts": [{"text": "Hi"}]},
                         {"role": "model", "parts": [{"text": "Hello"}]},
                         {"role": "user", "parts": [{"text": "Again"}]}],
            "tools": [{"functionDeclarations": [{"name": "a", "parameters": {"type": "object"}},
                       {"name": "b", "parameters": {"type": "object", "properties": {"text": {"type": "string", "minLength": 1}}}}]}]})
        self.assertEqual([x["name"] for x in body["request"]["tools"][0]["functionDeclarations"]], ["a", "b"])
        self.assertEqual(body["request"]["tools"][0]["functionDeclarations"][1]["parameters"]["properties"]["text"]["minLength"], 1)
        self.assertEqual(body["request"]["contents"][1]["parts"], [{"text": "Hello"}])

    async def test_session_key_keeps_multiturn_identity(self):
        first, _ = await wrap_cli_request({"contents": [{"role": "user", "parts": [{"text": "Hi"}]}]}, "model", "project", session_key="session")
        second, _ = await wrap_cli_request({"contents": [{"role": "user", "parts": [{"text": "Hi"}]},
            {"role": "model", "parts": [{"text": "Hello"}]}, {"role": "user", "parts": [{"text": "Again"}]}]}, "model", "project", session_key="session")
        self.assertEqual(first["request"]["sessionId"], second["request"]["sessionId"])
        self.assertEqual(first["request"]["labels"]["trajectory_id"], second["request"]["labels"]["trajectory_id"])

    async def test_continuation_and_image_modes(self):
        body=await self.normalized({"model":"gemini-3.8-flash-medium","contents":[{"role":"model","parts":[{"text":"unfinished"}]}]})
        self.assertEqual(body["request"]["contents"][-2]["parts"][0]["text"],"unfinished")
        self.assertEqual(body["request"]["contents"][-1]["parts"][0]["text"],"继续")
        self.assertEqual(body["request"]["labels"]["last_step_index"], "1")
        self.assertTrue(body["requestId"].endswith("/2"))
        image=await self.normalized({"model":"gemini-3.1-flash-image","contents":[{"role":"user","parts":[{"text":"draw"}]}]})
        self.assertEqual(image["requestType"],"image_gen")
        self.assertEqual(image["request"]["generationConfig"]["candidateCount"],1)

    async def test_thinking_suffix_and_explicit_level(self):
        for suffix in ("low", "medium", "high"):
            with self.subTest(suffix=suffix):
                body = await self.normalized({"model": f"gemini-3.8-flash-{suffix}", "contents": [{"role": "user", "parts": [{"text": "Hi"}]}]})
                self.assertEqual(body["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], suffix.upper())
        body = await self.normalized({"model": "gemini-3.8-flash-low", "thinkingConfig": {"thinkingLevel": "MEDIUM"}, "contents": [{"role": "user", "parts": [{"text": "Hi"}]}]})
        self.assertEqual(body["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "MEDIUM")
        body = await self.normalized({"model": "gemini-3.5-flash-lite-low", "contents": [{"role": "user", "parts": [{"text": "Hi"}]}]})
        self.assertEqual(body["model"], "gemini-3.5-flash-lite")
        self.assertEqual(body["request"]["generationConfig"]["thinkingConfig"]["thinkingLevel"], "LOW")

    @patch.dict("src.antigravity_identity._model_defaults", clear=True)
    async def test_cli_catalog_defaults_and_explicit_overrides(self):
        model = "gemini-4-hydrogen-xhigh"
        update_model_enums({model: {"maxOutputTokens": 262144, "thinkingLevel": 100}})
        body = await self.normalized({"model": model})
        config = body["request"]["generationConfig"]
        self.assertEqual(config["maxOutputTokens"], 262144)
        self.assertEqual(config["thinkingConfig"]["thinkingLevel"], 100)
        self.assertEqual((await self.normalized({"model": model, "generationConfig": config}))["model"], model)

        model = "claude-sonnet-5-5-medium"
        update_model_enums({model: {"maxOutputTokens": 128000, "thinkingLevel": 2}})
        body = await self.normalized({"model": model})
        self.assertEqual(body["request"]["generationConfig"]["maxOutputTokens"], 128000)
        body = await self.normalized({"model": model, "generationConfig": {
            "maxOutputTokens": 4096, "thinkingConfig": {"thinkingLevel": "low"}}})
        config = body["request"]["generationConfig"]
        self.assertEqual(config["maxOutputTokens"], 4096)
        self.assertEqual(config["thinkingConfig"]["thinkingLevel"], "LOW")

    async def test_second_turn_uses_message_step_and_preserves_execution_id(self):
        update_model_enums({"gemini-3.8-flash-medium": {"model": "MODEL_PLACEHOLDER_M319"}})
        body = await self.normalized({"model": "gemini-3.8-flash-medium", "labels": {"last_execution_id": "previous-execution"},
            "contents": [{"role": "user", "parts": [{"text": "Hi"}]}, {"role": "model", "parts": [{"text": "Hello"}]},
                         {"role": "user", "parts": [{"text": "Again"}]}]})
        labels = body["request"]["labels"]
        self.assertEqual(labels["last_step_index"], "2")
        self.assertTrue(labels["request_id"].endswith("-1"))
        self.assertTrue(body["requestId"].endswith("/3"))
        self.assertEqual(labels["model_enum"], "MODEL_PLACEHOLDER_M319")
        self.assertEqual(labels["last_execution_id"], "previous-execution")

    def test_cli_header(self):
        self.assertEqual(build_antigravity_headers("token")["User-Agent"], (
            "antigravity/cli/1.6.7 (aidev_client; os_type=windows; arch=amd64; "
            "cl=1055525670; auth_method=consumer; datacollection_opt_in=false; host_path=unknown/unknown)"
        ))
