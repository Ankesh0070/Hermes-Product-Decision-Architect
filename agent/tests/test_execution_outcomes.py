"""What the run says about each call: done, refused, failed or unknown. A call that may have happened is never "refused"."""
import dataclasses

import pytest
from execution_helpers import LISTED, Box, Flaky, states
from helpers import INJECTION

from hermes_agent import (DENIED_TEXT, FAILED_TEXT, UNKNOWN_TEXT, CallRecord, CallState, ExecutionPolicy, Limits, Stop)
from hermes_agent.testing import call, plan_json, step_fixed, step_reason, step_tool, use
from secbase.core.tools import ToolDenied

READ_ONLY = ExecutionPolicy(read_only_tools=LISTED)
BROKEN = RuntimeError("lost the reply")


def ask(name, text="a"):
    return use(call(name, text=text))


class Unprintable:
    def __repr__(self):
        raise ValueError("no text for this")


def test_a_call_that_returns_is_done():
    app = Box(ask("look"), "ok")
    result = app.run()
    assert result.call_records == (CallRecord(1, 0, "look", 1, CallState.DONE),) and result.ok


def test_a_listed_read_tool_that_raises_is_failed():
    app = Box(ask("look"), "I could not read it.", look=Flaky(BROKEN), execution=READ_ONLY)
    result = app.run()
    assert states(result) == [("look", 1, "failed")] and result.stop == Stop.DONE
    assert FAILED_TEXT in app.told() and DENIED_TEXT not in app.told()
    assert [t.outcome for t in result.trace if t.kind == "tool"] == ["failed"]


@pytest.mark.parametrize("error", [BROKEN, ToolDenied("not_authorised")])
def test_an_unlisted_tool_that_writes_and_then_raises_is_unknown(error):
    app = Box(ask("send"), "It is not known.", send=Flaky(error))
    result = app.run()
    assert app.send.entered == ["a"] and states(result) == [("send", 1, "unknown")]
    assert UNKNOWN_TEXT in app.told() and DENIED_TEXT not in app.told()
    assert [t.outcome for t in result.trace if t.kind == "tool"] == ["unknown"]


def test_an_unlisted_read_tool_is_assumed_to_have_effects():
    app = Box(ask("look"), "ok", look=Flaky(BROKEN))
    assert states(app.run()) == [("look", 1, "unknown")]


def test_a_refusal_chosen_by_a_listed_tool_is_refused():
    app = Box(ask("look"), "ok", look=Flaky(ToolDenied("not_yours")),
              execution=ExecutionPolicy(read_only_tools=LISTED, tool_retries=3))
    result = app.run()
    assert states(result) == [("look", 1, "refused")] and DENIED_TEXT in app.told() and app.look.entered == ["a"]


@pytest.mark.parametrize("turn", [use(call("nothing", text="a")), use(call("send")), use(call("send", text=5))])
def test_a_call_turned_down_before_the_handler_is_refused(turn):
    app = Box(turn, "ok")
    result = app.run()
    assert [r.state for r in result.call_records] == ["refused"] and app.send.entered == []
    assert DENIED_TEXT in app.told()


def test_a_call_without_permission_is_refused():
    app = Box(ask("send"), "ok", authorize=lambda p, perm: perm == "read")
    assert states(app.run()) == [("send", 1, "refused")] and app.send.entered == []


def test_a_rate_limited_call_is_refused():
    app = Box(ask("send", "a"), ask("send", "b"), "ok", per_minute=1)
    result = app.run()
    assert states(result) == [("send", 1, "done"), ("send", 1, "refused")] and app.send.entered == ["a"]


def test_a_call_outside_the_steps_tools_is_refused():
    app = Box(plan_json(step_tool("a", "look")), ask("send"), ask("look"), "found", "done", planned=True)
    result = app.run()
    assert states(result) == [("send", 1, "refused"), ("look", 1, "done")] and app.send.entered == []
    assert result.outcomes == (("a", "ok"),) and [r.step for r in result.call_records] == [1, 1]


@pytest.mark.parametrize("policy, state", [(ExecutionPolicy(), "unknown"), (READ_ONLY, "failed")])
def test_a_result_that_can_not_be_read_ends_the_run_and_is_recorded(policy, state):
    app = Box(ask("look"), look=Flaky(Unprintable()), execution=policy)
    result = app.run()
    assert (result.stop, result.detail) == (Stop.ERROR, "tool_failed") and app.look.entered == ["a"]
    assert states(result) == [("look", 1, state)]


def test_a_withheld_result_is_done_and_marked():
    app = Box(ask("look"), "ok", look=Flaky(INJECTION), execution=READ_ONLY)
    record, = app.run().call_records
    assert (record.state, record.withheld) == ("done", True)


def test_three_failures_end_the_run_as_failures():
    app = Box(ask("send", "a"), ask("send", "b"), ask("send", "c"), send=Flaky(BROKEN))
    result = app.run()
    assert (result.stop, result.detail, result.steps) == (Stop.ERROR, "too_many_failures", 3)


def test_failures_and_refusals_share_one_bound():
    app = Box(ask("send", "a"), ask("send", "b"), use(call("nothing")), send=Flaky(BROKEN))
    result = app.run()
    assert (result.stop, result.detail, result.steps) == (Stop.DENIED, "tool_denied", 3)
    assert [r.state for r in result.call_records] == ["unknown", "unknown", "refused"]


def test_the_bound_is_the_limit_given():
    app = Box(ask("send"), send=Flaky(BROKEN), limits=Limits(max_denials=1))
    assert app.run().detail == "too_many_failures"


def test_a_step_with_an_unknown_call_is_never_a_success():
    plan = plan_json(step_tool("a", "look"))
    app = Box(plan, ask("look", "one"), ask("look", "two"), "All of it worked.", "Said so.", planned=True,
              look=Flaky(BROKEN, "found"))
    result = app.run()
    assert result.outcomes == (("a", "call_failed"),) and not result.ok and result.detail == "incomplete"
    assert [r.state for r in result.call_records] == ["unknown", "done"]


def test_a_failed_read_that_is_made_good_leaves_the_step_ok():
    plan = plan_json(step_tool("a", "look"))
    app = Box(plan, ask("look", "one"), ask("look", "two"), "found", "done", planned=True, execution=READ_ONLY,
              look=Flaky(BROKEN, "found"))
    result = app.run()
    assert result.outcomes == (("a", "ok"),) and result.ok
    assert [r.state for r in result.call_records] == ["failed", "done"]


@pytest.mark.parametrize("then", [(), (use(call("send", text="x")),)])
def test_a_failed_read_that_is_not_made_good_fails_the_step(then):
    plan = plan_json(step_tool("a", "look"))
    app = Box(plan, ask("look"), *then, "It worked.", "done", planned=True, execution=READ_ONLY, look=Flaky(BROKEN))
    result = app.run()
    assert result.outcomes == (("a", "call_failed"),) and not result.ok


def test_nothing_is_handed_on_from_a_failed_step():
    plan = plan_json(step_tool("a", "look"), step_reason("b", after=("a",)))
    app = Box(plan, ask("look"), "SECRET WORDS OF THE STEP", "done", planned=True, look=Flaky(BROKEN))
    result = app.run()
    assert result.outcomes == (("a", "call_failed"), ("b", "skipped")) and len(app.model.seen) == 4
    assert "SECRET WORDS OF THE STEP" not in "".join(m.content for m in app.model.seen[3][1])


def test_a_fixed_write_that_raises_is_call_failed_and_recorded_unknown():
    plan = plan_json(step_fixed("send", "send", text="a"))
    app = Box(plan, "Not known.", planned=True, send=Flaky(BROKEN))
    result = app.run()
    assert result.outcomes == (("send", "call_failed"),) and states(result) == [("send", 1, "unknown")]
    assert not result.ok and app.send.entered == ["a"]


def test_the_final_call_is_told_and_an_honest_answer_is_not_withheld():
    plan = plan_json(step_fixed("send", "send", text="a"))
    answer = ("The message step failed, so I can not tell whether it was sent. Its effect is unknown, and I claim neither that it "
              "was sent nor that nothing changed.")
    app = Box(plan, answer, planned=True, send=Flaky(BROKEN))
    result = app.run()
    system, transcript, _tools = app.model.seen[-1]
    assert "call_failed" in system and '"status": "call_failed"' in transcript[0].content
    assert (result.stop, result.text) == (Stop.DONE, answer)


def test_an_unplanned_run_can_be_ok_with_a_failed_call_in_it():
    """Unchanged from before: `ok` says the answer passed. The records say what became of the calls."""
    app = Box(ask("send"), "Sent.", send=Flaky(BROKEN))
    result = app.run()
    assert result.ok and states(result) == [("send", 1, "unknown")]


def test_a_record_carries_no_content():
    assert [f.name for f in dataclasses.fields(CallRecord)] == ["n", "step", "tool", "attempt", "state", "withheld"]
    app = Box(ask("nothing_made_up"), "ok")
    assert app.run().call_records[0].tool == "(unknown)"
