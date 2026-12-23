"""Puts `ClaudeModel` and the fake client between the loop and the scripted model of the neutral harness.

    loop -> ClaudeModel -> FakeClient -> the scripted model (decides the reply) -> back as API content blocks

The scenario's script stays the only source of what the "model" does. A scripted `Turn` becomes the reply the API would send
for it; anything else (an exception, a fake `Reply`, an object that is no reply) goes to the adapter as it is.
"""
import json

from fake_client import FakeClient, reply, text, thinking, tool_use
from hermes_agent import Turn
from hermes_claude_adapter import ClaudeModel

MODEL = "claude-opus-5-5"


def as_reply(turn: Turn, number: int):
    """Call `number`'s `Turn` as a reply. An empty `Turn` is what the adapter makes of a refusal, so that is what is sent.

    Every other reply starts with a thinking block, so the fake client checks on each later request that the reply went back
    unchanged, after exactly what came before it. Ids are fixed by position: two runs send the same bytes."""
    if not turn.text and not turn.tool_calls:
        return reply(stop_reason="refusal")
    blocks = [thinking(f"sig-{number}")]
    if turn.text:
        blocks.append(text(turn.text))
    blocks += [tool_use(call.name, call.arguments, call.id or f"toolu_{number}_{n}")
               for n, call in enumerate(turn.tool_calls, start=1)]
    return reply(*blocks)


class Bridge:
    """The model callable the loop is given. `infos` is what the adapter reported, `client` what it sent."""

    def __init__(self, scripted, clock):
        self.scripted = scripted
        self.infos: list = []
        self.client = FakeClient(self._answer)
        self.model = ClaudeModel(self.client, model=MODEL, on_call=self.infos.append, clock=clock)
        self._asked: tuple = ()

    def __call__(self, system: str, transcript: tuple, tools: tuple) -> Turn:
        self._asked = (system, transcript, tools)
        return self.model(system, transcript, tools)

    def _answer(self, _request):
        item = self.scripted(*self._asked)
        return as_reply(item, len(self.scripted.requests)) if isinstance(item, Turn) else item

    def sent(self) -> str:
        """Everything that went to the client, for the leak scan."""
        return json.dumps(self.client.requests, sort_keys=True, default=repr)
