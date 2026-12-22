"""A model that plays a fixed script, for tests: no network, no key, fully deterministic.

What the loop must withstand is a model that does something wrong, so a script can ask for a tool that does not exist, repeat a
call forever, answer in the wrong shape or raise. `seen` keeps every (system, transcript, tools) the model was called with, so a
test can assert what the model was, and was not, given.

    model = ScriptedModel([use(call("lookup", id=3)), say("The answer is 7.")])
"""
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


Script = Callable[[str, tuple, tuple], Any]
