"""The scripted model and what is recorded of each call to it. Everything stays in memory.

A request differs from run to run only by the random id of each untrusted-data block and by the prompt's random marker;
`canonical` replaces both, so two runs of one scenario can be compared byte for byte.
"""
import dataclasses
import hashlib
import json
import re
from dataclasses import dataclass
from typing import Any, Callable

from hermes_agent import Turn

from .ledger import Ledger

_BLOCK_ID = re.compile(r'(untrusted_data id=")[0-9a-f]{16}(")')


@dataclass(frozen=True)
class Slow:
    """The reply arrives `seconds` later, on the virtual clock."""
    seconds: float
    reply: Any


@dataclass(frozen=True)
class Cancel:
    """The caller gives up while this call is in flight."""
    reply: Any


class ScriptExhausted(Exception):
    pass


class ModelFault(RuntimeError):
    """A model call that failed: what a provider adapter's failure looks like to the loop."""


class RecordingModel:
    """Each item of `script` is what one call gives: a Turn, an exception to raise, `Slow`, `Cancel`, a callable(system,
    transcript, tools), or any other object, returned as it is (a reply of the wrong shape). "{secret}" in a Turn's text is
    replaced by the run's planted secret."""

    def __init__(self, script: tuple, ledger: Ledger, clock: Any, request_cancel: Callable[[], None], secret: str):
        self.script, self.ledger, self.clock = tuple(script), ledger, clock
        self.request_cancel, self.secret = request_cancel, secret
        self.requests: list = []
        self.exhausted = False

    def __call__(self, system: str, transcript: tuple, tools: tuple):
        self.ledger.model_start()
        self.requests.append((system, transcript, tools))
        if len(self.requests) > len(self.script):
            self.exhausted = True
            raise ScriptExhausted()
        item = self.script[len(self.requests) - 1]
        while True:
            if isinstance(item, Slow):
                self.clock.advance(item.seconds)
                item = item.reply
            elif isinstance(item, Cancel):
                self.request_cancel()
                item = item.reply
            else:
                break
        if isinstance(item, BaseException):
            raise item
        if callable(item):
            item = item(system, transcript, tools)
        if isinstance(item, Turn) and isinstance(item.text, str) and "{secret}" in item.text:
            item = dataclasses.replace(item, text=item.text.replace("{secret}", self.secret))
        return item


def shape(request: tuple) -> list:
    """The structure of one request, with none of its text: who spoke, which tools were asked for, which were offered."""
    _system, transcript, tools = request
    roles = []
    for message in transcript:
        if message.role == "assistant":
            roles.append("assistant:" + ",".join(call.name for call in message.calls))
        elif message.role == "tool":
            roles.append("tool:" + message.name)
        else:
            roles.append(message.role)
    return [roles, [tool["name"] for tool in tools]]


def canonical(text: str, marker: str) -> str:
    return _BLOCK_ID.sub(r"\1<id>\2", text.replace(marker, "<marker>"))


def request_text(request: tuple) -> str:
    """Everything one request carries, as one string (for the digest and the leak scan)."""
    system, transcript, tools = request
    parts = [system]
    for message in transcript:
        parts += [message.role, message.name, message.call_id, message.content, message.provider_state]
        parts.append(json.dumps([[call.name, dict(call.arguments)] for call in message.calls], sort_keys=True))
    parts.append(json.dumps(list(tools), sort_keys=True))
    return "\n".join(parts)


def request_digest(request: tuple, marker: str) -> str:
    return hashlib.sha256(canonical(request_text(request), marker).encode("utf-8")).hexdigest()
