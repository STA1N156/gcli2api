"""Reassemble interleaved Gemini tool calls without mixing their arguments."""

import re
from ast import literal_eval


_ARGUMENT_PATH_SEGMENT = re.compile(
    r"""\.([^.\[\]]+)|\[(?:([0-9]+)|("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*'))\]"""
)


def _set_tool_argument(args: dict, path: str, value) -> None:
    keys = []
    end = 1
    for match in _ARGUMENT_PATH_SEGMENT.finditer(path, 1):
        if match.start() != end:
            raise ValueError("Invalid tool argument path")
        name, index, quoted = match.groups()
        if name is not None:
            keys.append(name)
        elif index is not None:
            keys.append(int(index))
        else:
            try:
                keys.append(literal_eval(quoted))
            except (ValueError, SyntaxError) as error:
                raise ValueError("Invalid tool argument path") from error
        end = match.end()
    if not path.startswith("$") or end != len(path) or not keys:
        raise ValueError("Invalid tool argument path")

    node = args
    for position, key in enumerate(keys):
        if isinstance(node, list) and isinstance(key, int):
            if key >= len(node):
                node.extend([None] * (key + 1 - len(node)))
        elif not isinstance(node, dict) or not isinstance(key, str):
            raise ValueError("Conflicting tool argument paths")
        if position == len(keys) - 1:
            node[key] = value
            return
        if (node[key] if isinstance(node, list) else node.get(key)) is None:
            node[key] = [] if isinstance(keys[position + 1], int) else {}
        node = node[key]


class _ClientToolCall:
    """Assemble one Gemini function call from its argument fragments."""

    def __init__(self):
        self.part = {}
        self.call = {}
        self.values = {}
        self.emitted = 0

    def add(self, part: dict, call: dict) -> dict | None:
        self.part.update({key: value for key, value in part.items() if key != "functionCall"})
        self.call.update({key: call[key] for key in ("name", "id", "args") if call.get(key)})
        for fragment in call.get("partialArgs") or []:
            path = fragment.get("jsonPath")
            if not isinstance(path, str):
                continue
            if "stringValue" in fragment:
                pieces = self.values.setdefault(path, [])
                if not isinstance(pieces, list) or not isinstance(fragment["stringValue"], str):
                    raise ValueError("Invalid tool argument fragment")
                pieces.append(fragment["stringValue"])
                continue
            for field in ("numberValue", "boolValue", "nullValue"):
                if field in fragment:
                    self.values[path] = None if field == "nullValue" else fragment[field]
                    break
        if call.get("willContinue"):
            return None
        if not self.call.get("args"):
            args = {}
            for path, value in self.values.items():
                _set_tool_argument(args, path, "".join(value) if isinstance(value, list) else value)
            self.call["args"] = args
        return {**self.part, "functionCall": self.call}


class ToolCallBuffer:
    def __init__(self, stream_reply_name=None, preserve_tool_fragments=False):
        self.pending = {}
        self.stream_reply_name = stream_reply_name
        self.preserve_tool_fragments = preserve_tool_fragments

    def feed(self, index, part):
        call = part.get("functionCall")
        if not isinstance(call, dict):
            return part
        name = call.get("name")
        call_id = call.get("id")
        key = (index, call_id, None if call_id else name)
        # Some continuations omit the ID or name. Only infer an unambiguous match.
        if not call_id and self.pending and key not in self.pending:
            matches = [k for k, tool in self.pending.items()
                       if k[0] == index and (not name or name == tool.call.get("name"))]
            if len(matches) == 1:
                key = matches[0]
            elif not name:
                raise ValueError("Ambiguous tool continuation")
        tool = self.pending.get(key)
        if tool and not name:
            name = tool.call.get("name")
        reply = self.stream_reply_name and name == self.stream_reply_name
        if not reply and self.preserve_tool_fragments:
            return part
        if not tool and not (reply or call.get("willContinue") or "partialArgs" in call):
            return part
        if not tool:
            tool = _ClientToolCall()
        if call.get("willContinue"):
            self.pending[key] = tool
        else:
            self.pending.pop(key, None)
        if not reply:
            return tool.add(part, call)

        tool.call["name"] = name
        args = call.get("args")
        complete = args.get("content") if isinstance(args, dict) else None
        if isinstance(complete, str):
            text = complete[tool.emitted:]
        else:
            text = "".join(fragment["stringValue"] for fragment in call.get("partialArgs") or []
                           if fragment.get("jsonPath") in ("$.content", '$["content"]', "$['content']")
                           and isinstance(fragment.get("stringValue"), str))
        tool.emitted += len(text)
        return {"text": text} if text else None
