"""`enforce` asks the model again (agent/docs/V3B_ENFORCE_DESIGN.md): the rejected reply goes back through the adapter, followed
by the server's message, and nothing that came before changes."""
import json

import pytest

from hermes_agent import CORRECTION_PROMPT, Agent, ExecutionPolicy, Stop, VerificationPolicy
from secbase.core import events

from chat_helpers import PROFILES, WRITER, App, call, reply


def parts(*items) -> str:
    return json.dumps({"version": 1, "parts": list(items)})


WRONG = parts({"kind": "unverified", "text": "I saved it."})
GOOD = parts({"kind": "unverified", "text": "That is all."})


@pytest.mark.parametrize("signature", ["sig-1", None])
@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
def test_e12_a_correction_is_accepted_with_and_without_stored_state(profile, signature):
    script = [reply(call("add", {"a": 1, "b": 2}, signature=signature)), reply(text=WRONG),
              reply(call("add", {"a": 3, "b": 4}, id="call_2", signature=signature),
                    call("save_note", {"text": "x"}, id="call_3")),
              reply(text=GOOD)]
    app = App(script, profile=profile)
    app.agent = Agent(app.model, app.agent.runner, execution=ExecutionPolicy(read_only_tools=frozenset({"add"})),
                      verification=VerificationPolicy(mode="enforce", require_claims=True),
                      log=events.SecurityLog(events.MemorySink()))
    result = app.run(principal=WRITER)
    assert (result.stop, result.text) == (Stop.DONE, "Not verified: That is all. Not done: save_note.")
    assert app.client.rejections == []
    assert app.calls == [("add", 1, 2), ("add", 3, 4)]  # the write was asked for after the rejection, and was not run
    third = app.client.requests[2]
    assert third["messages"][-2] == {"role": "assistant", "content": WRONG}
    assert third["messages"][-1]["role"] == "user" and CORRECTION_PROMPT in third["messages"][-1]["content"]
    assert third["tools"] == app.client.requests[0]["tools"]
