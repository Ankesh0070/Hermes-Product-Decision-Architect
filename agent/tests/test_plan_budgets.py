"""One set of counters for the whole planned run: planning, every step and the final call draw from it."""
import pytest

from helpers import Clock, PlannedApp
from hermes_agent import Limits, Stop
from hermes_agent.testing import RepeatingModel, call, plan_json, say, step_fixed, step_reason, step_tool, use

ONE = plan_json(step_reason("a"))


def test_a_plan_that_is_never_acceptable_stops_after_the_retries():
    model = RepeatingModel(say("no plan"))
    app = PlannedApp(ONE, model=model)
    result = app.run()
    assert (result.stop, result.detail, result.steps) == (Stop.PLAN_REJECTED, "not_json", 3)
    assert len(model.seen) == 3 and app.event_types().count("PLAN_REJECTED") == 3


def test_the_number_of_retries_is_the_limit():
    model = RepeatingModel(say("no plan"))
    app = PlannedApp(ONE, model=model, limits=Limits(max_plan_retries=4))
    app.run()
    assert len(model.seen) == 5


def test_a_second_plan_can_be_accepted_and_the_model_is_told_nothing_about_the_first():
    app = PlannedApp("not a plan", say(ONE), say("ok"), say("done"))
    result = app.run()
    assert result.ok
    assert "That plan was not accepted" in app.shown(1) and "not_json" not in app.shown(1)


def test_a_plan_longer_than_its_limit_is_refused():
    app = PlannedApp(ONE, say(ONE), say(ONE), limits=Limits(max_plan_chars=20))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.PLAN_REJECTED, "too_large")


def test_a_step_that_wants_more_than_its_slice_fails_alone():
    plan = plan_json(step_tool("greedy", "echo", max_calls=2), step_reason("waits", after=("greedy",)), step_fixed("free", "add", a=1, b=2))
    app = PlannedApp(plan, use(call("echo", text="1")), use(call("echo", text="2")), use(call("echo", text="3")), say("partly"))
    result = app.run()
    assert result.outcomes == (("greedy", "step_budget"), ("waits", "skipped"), ("free", "ok"))
    assert app.calls == [("echo", "1"), ("echo", "2"), ("add", 1, 2)] and result.stop == Stop.DONE and not result.ok


def test_a_declared_budget_can_not_lift_the_run_limit():
    plan = plan_json(step_tool("a", "echo", max_calls=1000), step_tool("b", "echo", max_calls=1000))
    app = PlannedApp(plan, use(call("echo", text="1"), call("echo", text="2")), say("a"), use(call("echo", text="3"), call("echo", text="4")),
                     limits=Limits(max_tool_calls=3))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "tool_calls") and len(app.calls) == 3


def test_a_fixed_call_counts_against_the_tool_budget():
    plan = plan_json(step_fixed("a", "echo", text="1"), step_fixed("b", "echo", text="2"))
    result = PlannedApp(plan, limits=Limits(max_tool_calls=1)).run()
    assert (result.stop, result.detail, result.outcomes) == (Stop.BUDGET, "tool_calls", (("a", "ok"), ("b", "stopped")))


def test_model_calls_are_counted_across_the_whole_run():
    plan = plan_json(step_reason("a"), step_reason("b"), step_reason("c"))
    app = PlannedApp(plan, say("1"), say("2"), say("3"), say("done"), limits=Limits(max_steps=3))
    result = app.run()
    assert (result.stop, result.detail, result.steps) == (Stop.BUDGET, "steps", 3)
    assert result.outcomes == (("a", "ok"), ("b", "ok"), ("c", "stopped"))


def test_the_final_call_needs_a_model_call_of_its_own():
    app = PlannedApp(ONE, say("1"), say("done"), limits=Limits(max_steps=2))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "steps") and result.outcomes == (("a", "ok"),)


def test_the_wall_clock_spans_the_steps():
    clock = Clock()
    plan = plan_json(step_fixed("a", "slow"), step_fixed("b", "slow"), step_fixed("c", "slow"))
    app = PlannedApp(plan, say("done"), clock=clock, limits=Limits(max_seconds=150))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "seconds") and app.calls == [("slow",), ("slow",)]


def test_the_same_call_repeated_in_different_steps_is_still_a_loop():
    plan = plan_json(*[step_fixed(f"s{i}", "echo", text="same") for i in range(5)])
    app = PlannedApp(plan, say("done"))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.LOOP, "repeated_call") and len(app.calls) == 3


def test_refused_calls_are_counted_across_steps():
    plan = plan_json(step_fixed("a", "boom"), step_tool("b", "add"), step_tool("c", "add"))
    app = PlannedApp(plan, use(call("add", a=-1, b=0)), say("no"), use(call("add", a=-2, b=0)), say("no"), say("done"))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.DENIED, "tool_denied")
    assert result.outcomes == (("a", "call_refused"), ("b", "call_refused"), ("c", "stopped"))


def test_too_many_calls_in_one_reply_ends_the_run_with_none_of_them_run():
    app = PlannedApp(plan_json(step_tool("a", "echo")), use(*[call("echo", text=str(i)) for i in range(5)]))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "calls_per_turn") and app.calls == []


def test_text_volume_is_counted_across_the_run():
    plan = plan_json(step_fixed("a", "big"), step_fixed("b", "big"), step_fixed("c", "echo", text="never"))
    app = PlannedApp(plan, say("done"), limits=Limits(max_chars=7_000))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "chars") and app.calls == []


@pytest.mark.parametrize("at", [0, 1, 2])
def test_cancelling_at_any_stage_stops_before_the_next_model_call(at):
    model_calls = []

    def reply(system, transcript, tools):
        model_calls.append(1)
        return say(ONE) if len(model_calls) == 1 else say("ok")

    app = PlannedApp(ONE, model=reply)
    result = app.run(cancel=lambda: len(model_calls) >= at)
    assert (result.stop, len(model_calls)) == (Stop.CANCELLED, at)


def test_a_model_that_fails_while_planning_ends_the_run():
    app = PlannedApp(RuntimeError("provider said something private"))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.ERROR, "model_failed") and "private" not in app.dump()


def test_a_model_that_fails_inside_a_step_ends_the_run():
    app = PlannedApp(ONE, RuntimeError("x"))
    result = app.run()
    assert (result.stop, result.detail, result.outcomes) == (Stop.ERROR, "model_failed", (("a", "stopped"),))


@pytest.mark.parametrize("field", ["max_plan_steps", "max_plan_retries", "max_plan_chars", "max_step_calls", "max_step_result_chars"])
@pytest.mark.parametrize("bad", [2.5, float("nan")])
def test_the_new_limits_are_whole_numbers(field, bad):
    with pytest.raises(ValueError):
        Limits(**{field: bad})


def test_the_number_of_plan_steps_is_the_limit():
    plan = plan_json(step_reason("a"), step_reason("b"))
    result = PlannedApp(plan, say(plan), say(plan), limits=Limits(max_plan_steps=1)).run()
    assert (result.stop, result.detail) == (Stop.PLAN_REJECTED, "too_many_steps")
