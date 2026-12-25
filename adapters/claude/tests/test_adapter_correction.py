"""`enforce` asks the model again (agent/docs/V3B_ENFORCE_DESIGN.md): the rejected reply goes back through the adapter, followed
by the server's message, and nothing that came before changes. A provider that ties its thinking to the conversation would
refuse a changed tool list, which the fake does too."""
import json

import pytest

from hermes_agent import CORRECTION_PROMPT, Agent, ExecutionPolicy, Stop, VerificationPolicy

from adapter_helpers import WRITER, App
from fake_client import reply, text, thinking, tool_use


def parts(*items) -> str:
    return json.dumps({"version": 1, "parts": list(items)})


WRONG = parts({"kind": "unverified", "text": "I saved it."})
GOOD = parts({"kind": "unverified", "text": "That is all."})


def enforcing(script) -> App:
    app = App(script)
    app.agent = Agent(app.model, app.agent.runner, execution=ExecutionPolicy(read_only_tools=frozenset({"add"})),
                      verification=VerificationPolicy(mode="enforce", require_claims=True))
    return app


@pytest.mark.parametrize("thought", [True, False])
def test_e12_a_correction_is_accepted_with_and_without_stored_thinking(thought):
    def think() -> list:                                # a signature of its own for each reply
        return [thinking()] if thought else []

    rejected = reply(*think(), text(WRONG))
    app = enforcing([reply(*think(), tool_use("add", {"a": 1, "b": 2})), rejected,
                     reply(*think(), tool_use("add", {"a": 3, "b": 4}), tool_use("save_note", {"text": "x"})),
                     reply(*think(), text(GOOD))])
    result = app.run(principal=WRITER)
    assert (result.stop, result.text) == (Stop.DONE, "Not verified: That is all. Not done: save_note.")
    assert app.client.rejections == []                  # nothing sent back was changed, the tool list included
    assert app.calls == [("add", 1, 2), ("add", 3, 4)]  # the write was asked for after the rejection, and was not run
    third = app.client.requests[2]
    assert third["messages"][-1]["role"] == "user" and third["messages"][-2]["role"] == "assistant"
    assert CORRECTION_PROMPT in repr(third["messages"][-1]["content"])
    assert third["messages"][-2]["content"] == rejected.blocks
    assert third["tools"] == app.client.requests[0]["tools"]
