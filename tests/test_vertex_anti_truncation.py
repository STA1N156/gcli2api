import copy
import unittest

from src.api.vertex import _ReplyParts, _payload
from src.converter.anti_truncation import REPLY_TOOL_INSTRUCTION, ReplyToolStream, apply_anti_truncation
from src.converter.openai2gemini import convert_tool_choice_to_tool_config


class VertexAntiTruncationTests(unittest.TestCase):
    def test_interleaved_reply_and_client_tool_arguments(self):
        vertex = _ReplyParts(True, False)
        an = ReplyToolStream()
        received = []
        for ident, name, key, value, more in [
            ("a", "weather", "city", "Bei", True),
            ("r", "output_reply", "content", "Hello ", True),
            ("b", "weather", "city", "Shang", True),
            ("a", None, "city", "jing", False),
            ("r", None, "content", "world", False),
            ("b", None, "city", "hai", False),
        ]:
            call = {"id": ident, "willContinue": more, "partialArgs": [
                {"jsonPath": "$." + key, "stringValue": value}]}
            if name:
                call["name"] = name
            chunk = {"candidates": [{"content": {"parts": [{"functionCall": call}]}}]}
            an.process(chunk)
            result = vertex.convert(chunk)
            if result:
                received.extend(result["candidates"][0]["content"]["parts"])
        self.assertFalse(vertex.pending)
        self.assertEqual([p["text"] for p in received if "text" in p], ["Hello ", "world"])
        for parts in (received, an.finish()["candidates"][0]["content"]["parts"]):
            self.assertEqual("".join(p.get("text", "") for p in parts), "Hello world")
            calls = [p["functionCall"] for p in parts if "functionCall" in p]
            self.assertEqual([(c["id"], c["args"]["city"]) for c in calls], [("a", "Beijing"), ("b", "Shanghai")])

    def test_partial_reply_then_final_snapshot_does_not_duplicate_text(self):
        vertex = _ReplyParts(True, False)
        calls = [{"name": "output_reply", "id": "r", "willContinue": True,
                  "partialArgs": [{"jsonPath": "$.content", "stringValue": "Hello"}]},
                 {"args": {"content": "Hello world"}}]
        parts = [vertex.convert({"candidates": [{"content": {"parts": [{"functionCall": call}]}}]})
                 ["candidates"][0]["content"]["parts"][0] for call in calls]
        self.assertEqual(parts, [{"text": "Hello"}, {"text": " world"}])
        self.assertFalse(vertex.pending)

    def test_existing_tools_use_any_and_keep_reply_tool_available(self):
        tool = {"functionDeclarations": [{"name": "lookup", "parameters": {"type": "OBJECT"}}]}
        for mode in (None, "AUTO", "ANY", "NONE"):
            with self.subTest(mode=mode):
                request = {"contents": [{"role": "user", "parts": [{"text": "Find this"}]}], "tools": [tool]}
                if mode:
                    request["toolConfig"] = {"functionCallingConfig": {"mode": mode}}
                payload, injected, _ = _payload(copy.deepcopy(request), True, "gemini-4-carbon", None, True)
                config = payload["toolConfig"]["functionCallingConfig"]
                self.assertEqual(config["mode"], "ANY")
                self.assertEqual(payload["tools"][0], tool)
                self.assertTrue(injected)
                self.assertTrue(config["streamFunctionCallArguments"])
                self.assertNotIn("allowedFunctionNames", config)

    def test_an_and_vertex_override_choices_but_preserve_original_tools(self):
        configurations = [
            convert_tool_choice_to_tool_config(choice)
            for choice in ("required", "none", {"type": "function", "function": {"name": "view_image"}})
        ]
        configurations.append({"function_calling_config": {
            "mode": "ANY", "allowed_function_names": ["view_image"],
        }})
        for configuration in configurations:
            with self.subTest(configuration=configuration):
                request = {
                    "contents": [{"role": "user", "parts": [{"text": "Write a complete reply."}]}],
                    "tools": [{"functionDeclarations": [{"name": "view_image"}]}],
                    "toolConfig": configuration,
                }
                original = copy.deepcopy(request)
                an = apply_anti_truncation({"request": request})["request"]
                vertex, injected, _ = _payload(request, True, "gemini-4-carbon", None, True)
                self.assertTrue(injected)
                for payload in (an, vertex):
                    names = [d["name"] for tool in payload["tools"] for d in tool["functionDeclarations"]]
                    self.assertEqual(names, ["view_image", "output_reply"])
                    config = payload["toolConfig"]["functionCallingConfig"]
                    self.assertEqual(config["mode"], "ANY")
                    self.assertNotIn("allowedFunctionNames", config)
                    self.assertNotIn("allowed_function_names", config)
                self.assertEqual(request, original)

    def test_caller_owned_reply_tool_keeps_schema_and_choice(self):
        for field in ("functionDeclarations", "function_declarations"):
            request = {
                "tools": [{field: [{"name": "output_reply", "parameters": {"type": "OBJECT"}}]}],
                "toolConfig": {"functionCallingConfig": {"mode": "NONE"}},
            }
            body = {"request": request}
            self.assertIs(apply_anti_truncation(body), body)
            vertex, injected, _ = _payload(copy.deepcopy(request), True, "gemini-4-carbon", None, True)
            self.assertFalse(injected)
            self.assertEqual(vertex["tools"], request["tools"])
            self.assertEqual(vertex["toolConfig"], request["toolConfig"])

    def test_finds_latest_user_text_before_tool_exchange(self):
        request = {
            "contents": [
                {"role": "user", "parts": [{"text": "First question"}]},
                {"role": "model", "parts": [{"text": "First answer"}]},
                {"role": "user", "parts": [{"text": "Latest question"}]},
                {"role": "model", "parts": [{"functionCall": {"name": "lookup", "args": {}}}]},
                {"role": "user", "parts": [{"functionResponse": {"name": "lookup", "response": {"result": "found"}}}]},
            ],
        }
        original = copy.deepcopy(request)
        payload, injected, _ = _payload(request, True, "gemini-4-carbon", None, True)
        self.assertTrue(injected)
        contents = payload["contents"]
        self.assertEqual(contents[0], original["contents"][0])
        self.assertEqual(contents[-2:], original["contents"][-2:])
        self.assertEqual(contents[2]["parts"][0]["text"], REPLY_TOOL_INSTRUCTION + "\n")
        wrapped = contents[4]["parts"][0]["functionResponse"]
        self.assertEqual(wrapped["name"], "read_user_input")
        self.assertEqual(wrapped["response"]["text"], "Latest question")
        self.assertEqual(request, original)


if __name__ == "__main__":
    unittest.main()
