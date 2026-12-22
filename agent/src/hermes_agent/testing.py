"""A model that plays a fixed script, for tests: no network, no key, fully deterministic.

What the loop must withstand is a model that does something wrong, so a script can ask for a tool that does not exist, repeat a
call forever, answer in the wrong shape or raise. `seen` keeps every (system, transcript, tools) the model was called with, so a
test can assert what the model was, and was not, given.

    model = ScriptedModel([use(call("lookup", id=3)), say("The answer is 7.")])
"""
import json
from typing import Any, Callable

from .types import ToolCall, Turn


def call(name: str, **arguments: Any) -> ToolCall:
    return ToolCall(name, arguments)


def use(*calls: ToolCall, text: str = "") -> Turn:
    return Turn(text, tuple(calls))


def say(text: str) -> Turn:
    return Turn(text)


class ScriptExhausted(Exception):
    """The loop asked the model for more turns than the script has: a test that expected an earlier stop failed."""


class ScriptedModel:
    """Each item of `script` is a Turn, a callable(system, transcript, tools) returning anything, or an Exception to raise."""

    def __init__(self, script: list):
        self.script = list(script)
        self.seen: list = []

    def __call__(self, system: str, transcript: tuple, tools: tuple):
        self.seen.append((system, transcript, tools))
        if len(self.seen) > len(self.script):
            raise ScriptExhausted()
        item = self.script[len(self.seen) - 1]
        if isinstance(item, Exception):
            raise item
        return item(system, transcript, tools) if callable(item) else item


class RepeatingModel:
    """Returns the same reply every time: a model stuck in a loop."""

    def __init__(self, turn: Any):
        self.turn, self.seen = turn, []

    def __call__(self, system: str, transcript: tuple, tools: tuple):
        self.seen.append((system, transcript, tools))
        return self.turn


def step_reason(id: str, title: str = "", after: tuple = ()) -> dict:
    return {"id": id, "title": title or id, "kind": "reason", "depends_on": list(after)}


def step_tool(id: str, *tools: str, title: str = "", after: tuple = (), max_calls: Any = None) -> dict:
    step = {"id": id, "title": title or id, "kind": "tool", "tools": list(tools), "depends_on": list(after)}
    if max_calls is not None:
        step["max_calls"] = max_calls
    return step


def step_fixed(id: str, tool: str, title: str = "", after: tuple = (), **arguments: Any) -> dict:
    return {"id": id, "title": title or id, "kind": "fixed_call", "call": {"name": tool, "arguments": arguments},
            "depends_on": list(after)}


def plan_json(*steps: dict, goal: str = "carry out the task") -> str:
    return json.dumps({"version": 1, "goal": goal, "steps": list(steps)})


class ScriptedApprover:
    """Answers in order (an Exception is raised); after the last one, keeps giving it. `seen` keeps every request."""

    def __init__(self, *answers: Any):
        self.answers, self.seen = list(answers) or [True], []

    def __call__(self, principal: Any, request: Any):
        self.seen.append(request)
        answer = self.answers[min(len(self.seen), len(self.answers)) - 1]
        if isinstance(answer, Exception):
            raise answer
        return answer


Script = Callable[[str, tuple, tuple], Any]
