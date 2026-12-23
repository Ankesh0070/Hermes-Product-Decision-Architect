"""`provider_state`: an adapter's own reply travels with its turn, is counted, and is never read, logged or returned."""
import pytest
from hermes_agent import ExecutionPolicy, Limits, Message, Stop, Turn
from hermes_agent.testing import ScriptedModel, call, plan_json, say, step_reason, step_tool

from helpers import READER, WRITER, App, PlannedApp

MARK = "state-marker-91c4"


def turn(text="", calls=(), state=MARK):
    return Turn(text, tuple(calls), state)


def test_the_new_field_is_empty_by_default_and_positional_construction_still_works():
    assert Turn().provider_state == "" and Turn("x", ()).provider_state == ""
    assert Message("user", "x").provider_state == ""
    assert Message("tool", "c", "call_1", "add", ()).provider_state == ""


def test_the_state_goes_back_with_the_turn_that_made_it_and_with_no_other_message():
    app = App(ScriptedModel([turn(calls=[call("add", a=1, b=2)], state="s-one"),
                             turn(calls=[call("add", a=2, b=3)], state="s-two"),
                             say("5")]))
    assert app.run().stop == Stop.DONE
    last = app.model.seen[-1][1]
    assert [m.role for m in last] == ["user", "assistant", "tool", "assistant", "tool"]
    assert [m.provider_state for m in last] == ["", "s-one", "", "s-two", ""]


def test_the_state_is_passed_on_whole_although_the_note_beside_it_is_capped():
    state = "z" * 9_000
    app = App(ScriptedModel([turn("n" * 9_000, [call("add", a=1, b=2)], state), say("3")]))
    assert app.run().stop == Stop.DONE
    sent = app.model.seen[1][1][1]
    assert sent.provider_state == state and len(sent.content) == 4_000


@pytest.mark.parametrize("bad", [None, b"bytes", {"a": 1}, ["x"], 7])
def test_a_state_that_is_not_a_string_is_a_bad_turn_and_nothing_runs(bad):
    app = App(ScriptedModel([Turn("", (call("add", a=1, b=2),), bad)]))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.ERROR, "bad_turn")
    assert app.calls == []


def test_the_state_counts_against_the_text_budget_before_a_tool_runs():
    app = App(ScriptedModel([turn(calls=[call("add", a=1, b=2)], state="z" * 5_000)]), limits=Limits(max_chars=4_000))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "chars")
    assert app.calls == []


def test_the_same_turn_without_the_state_is_well_inside_that_budget():
    app = App(ScriptedModel([turn(calls=[call("add", a=1, b=2)], state=""), say("3")]), limits=Limits(max_chars=4_000))
    assert app.run().stop == Stop.DONE


def test_the_states_of_several_turns_add_up():
    turns = [turn(calls=[call("add", a=1, b=n)], state="z" * 1_500) for n in range(5)]
    app = App(ScriptedModel(turns + [say("done")]), limits=Limits(max_chars=4_000))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "chars")
    assert len(app.calls) == 2


def test_the_state_is_not_in_the_result_the_trace_the_records_or_the_events():
    app = App(ScriptedModel([turn(calls=[call("add", a=1, b=2)]), turn("3")]))
    result = app.run()
    assert result.stop == Stop.DONE and result.text == "3"
    assert MARK not in repr(result)
    assert MARK not in app.dump()


def test_a_state_alone_is_still_an_empty_answer():
    result = App(ScriptedModel([turn("")])).run()
    assert (result.stop, result.detail) == (Stop.ERROR, "empty_answer")


def test_a_retried_model_call_is_unchanged_by_the_field():
    model = ScriptedModel([turn(calls=[call("add", a=1, b=2)], state="s-one"), RuntimeError("x"), say("3")])
    app = App(model)
    app.agent.execution = ExecutionPolicy(model_retries=1)
    assert app.run().stop == Stop.DONE
    assert model.seen[1] == model.seen[2]


def test_planned_run_a_step_gets_its_own_state_back_and_no_other_call_does():
    plan = plan_json(step_tool("sum", "add"), step_reason("tell", after=("sum",)))
    app = PlannedApp(turn(plan, state="s-plan"),
                     turn(calls=[call("add", a=1, b=2)], state="s-step"),
                     turn("3", state="s-step-done"),
                     turn("the sum is 3", state="s-reason"),
                     turn("3", state="s-final"))
    result = app.run(principal=WRITER)
    assert result.stop == Stop.DONE and result.ok, result
    states = [[m.provider_state for m in seen[1]] for seen in app.model.seen]
    assert states == [[""], [""], ["", "s-step", ""], [""], [""]]
    for marker in ("s-plan", "s-step", "s-reason", "s-final"):
        assert marker not in repr(result) and marker not in app.dump()
        assert marker not in "".join(app.shown(i) for i in range(len(app.model.seen)))


def test_planned_run_the_state_of_the_planning_call_counts_too():
    plan = plan_json(step_reason("think"))
    app = PlannedApp(turn(plan, state="z" * 5_000), say("x"), say("y"), limits=Limits(max_chars=4_000))
    result = app.run(principal=READER)
    assert (result.stop, result.detail) == (Stop.BUDGET, "chars")
    assert len(app.model.seen) == 1
