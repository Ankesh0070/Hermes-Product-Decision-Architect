"""A fake chat completions client, reply builders and a small application. No network, no key.

The replies are written from the providers' documentation, not recorded from them. The fake keeps its own idea of what has to
come back on a later request and does not use the adapter's, so that a change there is noticed.
"""
import copy
import json
from dataclasses import dataclass

from hermes_agent import Agent, ExecutionPolicy, Limits
from hermes_chat_adapter import GEMINI, GROQ, ChatModel
from secbase.core import events
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner
from secbase.testing.fakes import build

SECRET = build(["gs", "k_", {"repeat": ["Q7", 26]}])                  # shaped like a provider key, assembled at run time
MODELS = {"groq": "openai/gpt-oss-20b", "gemini": "gemini-3.5-flash-lite"}
PROFILES = (GROQ, GEMINI)


def call(name, arguments=None, id="call_1", signature=None) -> dict:
    """A tool call of a reply. A string is taken as the argument text itself."""
    text = arguments if isinstance(arguments, str) else json.dumps({} if arguments is None else arguments)
    out = {"id": id, "type": "function", "function": {"name": name, "arguments": text}}
    if signature is not None:
        out["extra_content"] = {"google": {"thought_signature": signature}}
    return out


def reply(*calls, text=None, finish=None, usage=None, model=None, **message) -> dict:
    body = {"role": "assistant", "content": text, **message}
    if calls:
        body["tool_calls"] = list(calls)
    if finish is None:
        finish = "tool_calls" if calls else "stop"
    out = {"choices": [{"index": 0, "message": body, "finish_reason": finish}]}
    if usage is not None:
        out["usage"] = usage
    if model is not None:
        out["model"] = model
    return out


class StatusError(Exception):
    def __init__(self, status_code, message="failed"):
        super().__init__(message)
        self.status_code = status_code


def expected_back(message: dict, signatures: bool) -> dict:
    """What a later request has to hold for a reply that was given."""
    out = {"role": "assistant"}
    if message.get("content"):
        out["content"] = message["content"]
    if message.get("tool_calls"):
        out["tool_calls"] = []
        for entry in message["tool_calls"]:
            kept = {"id": entry["id"], "type": "function", "function": dict(entry["function"])}
            if signatures and "extra_content" in entry:
                kept["extra_content"] = copy.deepcopy(entry["extra_content"])
            out["tool_calls"].append(kept)
    return out


class FakeClient:
    """`script`: a list of replies or exceptions, or a callable(request) giving one."""

    def __init__(self, script, profile=GROQ):
        self.script = script if callable(script) else list(script)
        self.profile = profile
        self.requests: list = []
        self.rejections: list = []
        self._given: list = []

    def create(self, request: dict) -> dict:
        self.requests.append(copy.deepcopy(request))
        self._check(request["messages"])
        item = self.script(request) if callable(self.script) else self.script[len(self.requests) - 1]
        if isinstance(item, BaseException):
            raise item
        try:
            self._given.append(expected_back(item["choices"][0]["message"], self.profile.signatures))
        except (KeyError, IndexError, TypeError, AttributeError):
            pass
        return item

    def _check(self, messages: list) -> None:
        if messages[0]["role"] != "system" or any(m["role"] == "system" for m in messages[1:]):
            self.rejections.append("system is first and only once")
        waiting: list = []
        for message in messages[1:]:
            if message["role"] == "tool":
                if not waiting or message["tool_call_id"] != waiting.pop(0):
                    self.rejections.append("a tool result without its call")
                continue
            if waiting:
                self.rejections.append("a call without its result")
            if message["role"] == "assistant":
                if message not in self._given:
                    self.rejections.append("an earlier reply was changed")
                waiting = [entry["id"] for entry in message.get("tool_calls", [])]
        if waiting:
            self.rejections.append("a call without its result")


@dataclass(frozen=True)
class Principal:
    id: str
    permissions: frozenset


READER = Principal("reader", frozenset({"read"}))
WRITER = Principal("writer", frozenset({"read", "write"}))


def make_registry(calls: list) -> ToolRegistry:
    reg = ToolRegistry()

    def add(a, b):
        calls.append(("add", a, b))
        return str(a + b)

    def save_note(text):
        calls.append(("save_note", text))
        return "saved"

    number = Param("int", minimum=0, maximum=1000)
    reg.register(Tool("add", "read", {"a": number, "b": number}, add))
    reg.register(Tool("save_note", "write", {"text": Param("str", max_len=200)}, save_note))
    return reg


class App:
    def __init__(self, script, *, profile=GROQ, limits=Limits(), execution=ExecutionPolicy(), **model_options):
        self.calls: list = []
        self.infos: list = []
        self.client = script if isinstance(script, FakeClient) else FakeClient(script, profile)
        model_options.setdefault("on_call", self.infos.append)
        self.model = ChatModel(self.client, profile=profile, model=MODELS[profile.name], **model_options)
        log = events.SecurityLog(events.MemorySink())
        runner = ToolRunner(make_registry(self.calls), authorize=lambda p, perm: perm in p.permissions, log=log)
        self.agent = Agent(self.model, runner, limits=limits, execution=execution, log=log)

    def run(self, task="Add the numbers.", principal=READER):
        return self.agent.run(principal, task)
