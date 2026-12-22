import pytest

from helpers import App, Clock
from hermes_agent import Limits, Stop
from hermes_agent.testing import RepeatingModel, ScriptedModel, call, say, use
from hermes_agent.types import HARD


@pytest.mark.parametrize("name", sorted(HARD))
@pytest.mark.parametrize("bad", [0, -1, True, "5", None, 10 ** 9, float("nan"), float("inf"), float("-inf"), 0.0, -0.0])
def test_a_limit_that_is_zero_negative_not_a_number_or_beyond_its_ceiling_is_refused(name, bad):
    with pytest.raises(ValueError):
        Limits(**{name: bad})


@pytest.mark.parametrize("bad", [float("nan"), float("inf"), float("-inf"), 0, 0.0, -0.0, -1, -0.001, 3600.01, 10 ** 400])
def test_a_wall_clock_that_is_not_finite_not_positive_or_beyond_its_ceiling_is_refused(bad):
    with pytest.raises(ValueError):
        Limits(max_seconds=bad)


@pytest.mark.parametrize("good", [0.001, 1, 59.5, 120, 3600, 3600.0])
def test_a_wall_clock_that_is_finite_positive_and_within_its_ceiling_is_accepted(good):
    assert Limits(max_seconds=good).max_seconds == good


def test_a_run_started_with_a_valid_tiny_wall_clock_really_stops():
    clock = Clock()
    app = App(ScriptedModel([use(call("slow")), use(call("echo", text="never"))]), clock=clock, limits=Limits(max_seconds=0.001))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "seconds") and app.calls == [("slow",)]


def test_the_defaults_are_inside_the_ceilings():
    limits = Limits()
    assert all(0 < getattr(limits, k) <= v for k, v in HARD.items())


def test_the_number_of_model_calls_is_bounded():
    distinct = [use(call("add", a=i, b=1)) for i in range(20)]
    model = ScriptedModel(distinct)
    result = App(model, limits=Limits(max_steps=3, max_repeat=20)).run()
    assert (result.stop, result.detail, result.steps) == (Stop.BUDGET, "steps", 3) and len(model.seen) == 3


def test_the_number_of_tool_calls_is_bounded_and_the_call_over_the_limit_never_runs():
    app = App(ScriptedModel([use(call("add", a=1, b=1), call("add", a=2, b=2), call("add", a=3, b=3)), say("x")]), limits=Limits(max_tool_calls=2))
    result = app.run()
    assert (result.stop, result.detail, result.tool_calls) == (Stop.BUDGET, "tool_calls", 2)
    assert app.calls == [("add", 1, 1), ("add", 2, 2)]


def test_too_many_calls_in_one_reply_run_none_of_them():
    app = App(ScriptedModel([use(*[call("add", a=i, b=1) for i in range(5)])]), limits=Limits(max_calls_per_turn=4))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "calls_per_turn") and app.calls == []


def test_asking_for_the_same_call_again_and_again_ends_the_run():
    app = App(RepeatingModel(use(call("echo", text="again"))), limits=Limits(max_repeat=3))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.LOOP, "repeated_call") and len(app.calls) == 3


def test_two_calls_that_take_turns_are_a_loop_too():
    model = ScriptedModel([use(call("echo", text="a")) if i % 2 == 0 else use(call("echo", text="b")) for i in range(30)])
    app = App(model, limits=Limits(max_repeat=3, max_steps=30))
    result = app.run()
    assert result.stop == Stop.LOOP and len(app.calls) == 6


def test_the_same_tool_with_different_arguments_is_not_a_repeat():
    app = App(ScriptedModel([use(call("add", a=i, b=0)) for i in range(5)] + [say("done")]), limits=Limits(max_repeat=1, max_steps=10))
    assert app.run().ok


def test_a_refused_call_that_is_asked_for_again_counts_as_a_repeat():
    app = App(RepeatingModel(use(call("nope"))), limits=Limits(max_repeat=2, max_denials=10))
    assert app.run().stop == Stop.LOOP


def test_the_wall_clock_is_bounded():
    clock = Clock()
    app = App(ScriptedModel([use(call("slow")), use(call("echo", text="never"))]), clock=clock, limits=Limits(max_seconds=60))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "seconds") and app.calls == [("slow",)]


def test_the_volume_of_text_is_bounded():
    model = ScriptedModel([use(call("big")), use(call("echo", text="x")), use(call("echo", text="y")), say("x")])
    app = App(model, limits=Limits(max_chars=7_000))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "chars")
    assert app.calls == [("echo", "x")]                    # the run ended before the third call was asked for


def test_a_tool_result_is_capped_by_the_tool_before_it_counts():
    model = ScriptedModel([use(call("big")), say("ok")])
    app = App(model)
    assert app.run().ok
    tool_message = [m for m in model.seen[1][1] if m.role == "tool"][0]
    assert len(tool_message.content) < 6_800


def test_arguments_beyond_the_size_limit_are_refused_without_running_anything():
    app = App(ScriptedModel([use(call("echo", text="x" * 5000))]), limits=Limits(max_argument_chars=1000))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.ERROR, "arguments_too_large") and app.calls == []


def test_the_caller_can_cancel_between_steps():
    state = {"n": 0}

    def cancel():
        state["n"] += 1
        return state["n"] > 2

    app = App(RepeatingModel(use(call("add", a=state["n"], b=0))), limits=Limits(max_repeat=20))
    result = app.run(cancel=cancel)
    assert (result.stop, result.detail) == (Stop.CANCELLED, "cancelled")


def test_a_run_cancelled_before_it_starts_never_calls_the_model():
    model = ScriptedModel([say("never")])
    result = App(model).run(cancel=lambda: True)
    assert result.stop == Stop.CANCELLED and model.seen == []


def test_a_cancel_check_that_fails_stops_the_run():
    def broken():
        raise RuntimeError("flag store unreachable")

    model = ScriptedModel([say("never")])
    result = App(model).run(cancel=broken)
    assert (result.stop, result.detail) == (Stop.CANCELLED, "cancel_check_failed") and model.seen == []
