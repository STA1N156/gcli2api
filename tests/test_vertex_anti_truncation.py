import copy
import unittest

from src.api.vertex import _payload
from src.converter.anti_truncation import REPLY_TOOL_INSTRUCTION


class VertexAntiTruncationTests(unittest.TestCase):
    def test_existing_tools_use_any_and_preserve_explicit_choices(self):
        tool = {"functionDeclarations": [{"name": "lookup", "parameters": {"type": "OBJECT"}}]}
        for mode in (None, "AUTO", "ANY", "NONE"):
            with self.subTest(mode=mode):
                request = {"contents": [{"role": "user", "parts": [{"text": "Find this"}]}], "tools": [tool]}
                if mode:
                    request["toolConfig"] = {"functionCallingConfig": {"mode": mode}}
                payload, injected, _ = _payload(copy.deepcopy(request), True, "gemini-4-carbon", None, True)
                config = payload["toolConfig"]["functionCallingConfig"]
                self.assertEqual(config["mode"], "NONE" if mode == "NONE" else "ANY")
                self.assertEqual(payload["tools"][0], tool)
                self.assertEqual(injected, mode not in ("ANY", "NONE"))
                if injected:
                    self.assertTrue(config["streamFunctionCallArguments"])
                    self.assertNotIn("allowedFunctionNames", config)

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
