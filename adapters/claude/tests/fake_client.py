"""A fake Messages client: scripted replies and faults, strict where the API is documented to be strict. No SDK, no network.

It is a model of the documentation, not of the service: a request it accepts is not proof the real API would accept it.

    client = FakeClient([reply(tool_use("add", {"a": 1, "b": 2}), stop_reason="tool_use"), reply(text("3"))])

A script item is a Reply, an exception to raise, a callable(request) returning one of those, or any other object, which is
returned as the response unchecked (for replies that can not be read). `script` may also be one callable used for every call.
A request the fake refuses raises like a 400 and is listed in `rejections`, which a test should expect to be empty.
"""
import copy
import itertools
import re

ALLOWED_KEYS = {"model", "max_tokens", "system", "messages", "tools", "output_config"}
REQUIRED_KEYS = {"model", "max_tokens", "system", "messages"}
TOOL_NAME = re.compile(r"[a-zA-Z0-9_-]{1,128}")
_ids = itertools.count(1)


class APIError(Exception):
    pass


class APIConnectionError(APIError):
    pass


class APITimeoutError(APIConnectionError):
    pass


class APIStatusError(APIError):
    def __init__(self, status_code, message="provider said something"):
        super().__init__(message)
        self.status_code = status_code


class Block:
    def __init__(self, data):
        self._data = data

    def to_dict(self):
        return copy.deepcopy(self._data)


def text(value):
    return {"type": "text", "text": value}


def thinking(signature=None, value=""):
    return {"type": "thinking", "thinking": value, "signature": signature or f"sig-{next(_ids)}"}


def tool_use(name, arguments=None, id=None):
    return {"type": "tool_use", "id": id or f"toolu_fake_{next(_ids)}", "name": name, "input": dict(arguments or {})}


class Usage:
    def __init__(self, **counts):
        self.__dict__.update(counts)


class Response:
    def __init__(self, content, stop_reason, model, usage):
        self.content, self.stop_reason, self.model, self.usage = content, stop_reason, model, usage


class Reply:
    def __init__(self, blocks, stop_reason, model, usage):
        self.blocks, self.stop_reason, self.model, self.usage = list(blocks), stop_reason, model, usage


def reply(*blocks, stop_reason=None, model="claude-opus-5-5", usage=None):
    if stop_reason is None:
        stop_reason = "tool_use" if any(b["type"] == "tool_use" for b in blocks) else "end_turn"
    return Reply(blocks, stop_reason, model, Usage(input_tokens=10, output_tokens=5) if usage is None else usage)


class _Messages:
    def __init__(self, client):
        self._client = client

    def create(self, **request):
        return self._client._create(request)


class FakeClient:
    def __init__(self, script):
        self.script = script if callable(script) else list(script)
        self.requests: list = []
        self.rejections: list = []
        self._issued: dict = {}               # tool_use id or thinking signature -> what it was part of
        self.messages = _Messages(self)

    # ------------------------------------------------------------------------------------------------ answering
    def _create(self, request):
        request = copy.deepcopy(request)
        self.requests.append(request)
        problem = self.problem(request)
        if problem:
            self._refuse(problem)
        if callable(self.script):
            item = self.script(request)
        elif self.script:
            item = self.script.pop(0)
            if callable(item):
                item = item(request)
        else:
            self._refuse("script exhausted")
        if isinstance(item, BaseException):
            raise item
        if not isinstance(item, Reply):
            return item
        issued = (copy.deepcopy(item.blocks), request["system"], request.get("tools"), request["messages"])
        if any(b["type"] in ("thinking", "redacted_thinking") for b in item.blocks):
            for block in item.blocks:
                marker = block.get("id") or block.get("signature")
                if marker:
                    self._issued[marker] = issued
        return Response([Block(b) for b in item.blocks], item.stop_reason, item.model, item.usage)

    def _refuse(self, why):
        self.rejections.append(why)
        raise APIStatusError(400, why)

    # ------------------------------------------------------------------------------------------------ the rules
    def problem(self, request) -> str:
        """Why the request would be refused, or "" when it is acceptable."""
        keys = set(request)
        if keys - ALLOWED_KEYS:
            return "key not allowed: " + ", ".join(sorted(keys - ALLOWED_KEYS))
        if REQUIRED_KEYS - keys:
            return "key missing: " + ", ".join(sorted(REQUIRED_KEYS - keys))
        if not isinstance(request["model"], str) or not request["model"]:
            return "model"
        if type(request["max_tokens"]) is not int or request["max_tokens"] < 1:
            return "max_tokens"
        if not isinstance(request["system"], str):
            return "system"
        if "output_config" in request and set(request["output_config"]) != {"effort"}:
            return "output_config"
        for tool in request.get("tools", []):
            schema = tool.get("input_schema")
            if not TOOL_NAME.fullmatch(tool.get("name", "")):
                return "tool name"
            if not isinstance(schema, dict) or schema.get("type") != "object":
                return "input_schema"
        return self._conversation(request)

    def _conversation(self, request) -> str:
        messages = request["messages"]
        if not messages:
            return "no messages"
        if messages[-1].get("role") != "user":
            return "the conversation must end with a user message"
        waiting: list = []                    # tool_use ids of the message just before
        seen: set = set()
        for index, message in enumerate(messages):
            if message.get("role") != ("user" if index % 2 == 0 else "assistant"):
                return "roles must alternate, starting with user"
            content = message.get("content")
            if isinstance(content, str):
                blocks = [text(content)]
            elif isinstance(content, list) and content and all(isinstance(b, dict) and "type" in b for b in content):
                blocks = content
            else:
                return "content"
            results = [b for b in blocks if b["type"] == "tool_result"]
            if waiting:
                if [b["type"] for b in blocks[: len(waiting)]] != ["tool_result"] * len(waiting) or len(results) != len(waiting):
                    return "every tool_use needs its tool_result first in the next message"
                if sorted(b["tool_use_id"] for b in results) != sorted(waiting):
                    return "tool_result ids do not match"
            elif results:
                return "tool_result without tool_use"
            waiting = [b["id"] for b in blocks if b["type"] == "tool_use"]
            if seen.intersection(waiting) or len(set(waiting)) != len(waiting):
                return "duplicate tool_use id"
            seen.update(waiting)
            if message["role"] == "assistant":
                problem = self._replayed(request, index, blocks)
                if problem:
                    return problem
        return ""

    def _replayed(self, request, index, blocks) -> str:
        """A reply that had thinking goes back whole, after exactly what came before it."""
        for block in blocks:
            issued = self._issued.get(block.get("id") or block.get("signature"))
            if issued is None:
                continue
            content, system, tools, before = issued
            if blocks != content:
                return "a reply with thinking was changed"
            if request["system"] != system or request.get("tools") != tools or request["messages"][:index] != before:
                return "what came before a thinking block was changed"
        return ""
