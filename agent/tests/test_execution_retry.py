"""Recovery: no blind repeat after an unknown outcome, and bounded retries that can not repeat an effect."""
import pytest
from execution_helpers import LISTED, Box, Flaky, states
from helpers import Clock, INJECTION

from hermes_agent import ExecutionPolicy, Limits, Stop
from hermes_agent.testing import call, plan_json, say, step_fixed, step_tool, use
from secbase.core.tools import Param, Tool

BROKEN = RuntimeError("lost the reply")


def policy(**kwargs):
    return ExecutionPolicy(read_only_tools=LISTED, **kwargs)


def ask(name, text="a"):
    return use(call(name, text=text))


# ------------------------------------------------------------------------------------------------ no repeat after unknown
def test_a_write_that_may_have_happened_is_not_made_again():
    app = Box(ask("send"), ask("send"), "Not known.", send=Flaky(BROKEN))
    result = app.run()
    assert app.send.entered == ["a"] and states(result) == [("send", 1, "unknown"), ("send", 1, "refused")]
    assert app.reasons() == ["handler_failed", "unknown_outcome"]


def test_asking_again_and_again_writes_once_and_ends_the_run():
    app = Box(ask("send"), ask("send"), ask("send"), send=Flaky(BROKEN))
    result = app.run()
    assert app.send.entered == ["a"] and (result.stop, result.detail) == (Stop.DENIED, "tool_denied")


def test_other_arguments_are_another_call():
    """The rule matches the exact call: this is a stated limit of it."""
    app = Box(ask("send", "a"), ask("send", "a "), "ok", send=Flaky(BROKEN))
    app.run()
    assert app.send.entered == ["a", "a "]


def test_a_second_identical_step_is_refused_before_anyone_is_asked():
    plan = plan_json(step_fixed("one", "send", text="a"), step_fixed("two", "send", text="a"))
    app = Box(plan, "Not known.", planned=True, send=Flaky(BROKEN))
    result = app.run()
    assert result.outcomes == (("one", "call_failed"), ("two", "call_refused"))
    assert len(app.approver.seen) == 1 and app.send.entered == ["a"]


# ------------------------------------------------------------------------------------------------ retrying a tool
def test_a_listed_read_is_retried_and_the_model_sees_only_the_last_attempt():
    app = Box(ask("look"), "found", look=Flaky(BROKEN, "found"), execution=policy(tool_retries=1),
              limits=Limits(max_denials=1, max_repeat=1))
    result = app.run()
    assert states(result) == [("look", 1, "failed"), ("look", 2, "done")] and result.ok
    assert (result.tool_calls, len(app.look.entered), app.told().count('"tool": "look"')) == (2, 2, 1)
    assert [t.outcome for t in result.trace if t.kind == "tool"] == ["failed", "ok"]


def test_retries_are_bounded_and_count_as_one_failure():
    app = Box(ask("look"), "no", look=Flaky(BROKEN), execution=policy(tool_retries=2), limits=Limits(max_denials=2))
    result = app.run()
    assert len(app.look.entered) == 3 and result.stop == Stop.DONE
    assert states(result) == [("look", 1, "failed"), ("look", 2, "failed"), ("look", 3, "failed")]


def test_nothing_is_retried_by_default():
    app = Box(ask("look"), "no", look=Flaky(BROKEN, "found"), execution=policy())
    app.run()
    assert len(app.look.entered) == 1


def test_an_unlisted_tool_is_never_retried():
    app = Box(ask("send"), "no", send=Flaky(BROKEN, "sent"), execution=policy(tool_retries=3))
    result = app.run()
    assert len(app.send.entered) == 1 and states(result) == [("send", 1, "unknown")]


def test_a_tool_that_needs_approval_can_not_be_listed():
    with pytest.raises(ValueError, match="send"):
        Box(planned=True, execution=ExecutionPolicy(read_only_tools={"send"}))


def test_a_gated_tool_registered_later_is_not_retried():
    late = Flaky(BROKEN, "done")
    execution = ExecutionPolicy(read_only_tools={"late"}, tool_retries=3)
    app = Box(plan_json(step_fixed("a", "late", text="x")), "no", planned=True, execution=execution)
    app.registry.register(Tool("late", "write", {"text": Param("str")}, late))
    result = app.run()
    assert late.entered == ["x"] and states(result) == [("late", 1, "unknown")] and len(app.approver.seen) == 1


def test_a_withheld_result_is_not_retried():
    app = Box(ask("look"), "ok", look=Flaky(INJECTION, "found"), execution=policy(tool_retries=3))
    app.run()
    assert len(app.look.entered) == 1


def test_a_retry_that_returns_an_instruction_is_withheld_and_ends_the_retries():
    plan = plan_json(step_tool("a", "look"), step_tool("b", "look", after=("a",)))
    app = Box(plan, ask("look"), "All good.", "done", planned=True, look=Flaky(BROKEN, INJECTION),
              execution=policy(tool_retries=3))
    result = app.run()
    assert result.outcomes == (("a", "withheld"), ("b", "skipped")) and len(app.look.entered) == 2
    assert INJECTION not in app.told()


def test_the_rate_limit_is_not_retried_past():
    app = Box(ask("look"), "no", look=Flaky(BROKEN, "found"), execution=policy(tool_retries=3), per_minute=1)
    result = app.run()
    assert states(result) == [("look", 1, "failed"), ("look", 2, "refused")] and len(app.look.entered) == 1


def test_a_cancel_between_attempts_stops_the_retries():
    stopped: list = []

    def cancel_then_fail():
        stopped.append(True)
        raise BROKEN

    app = Box(ask("look"), look=Flaky(cancel_then_fail), execution=policy(tool_retries=3))
    result = app.run(cancel=lambda: bool(stopped))
    assert len(app.look.entered) == 1 and result.stop == Stop.CANCELLED


def test_the_clock_between_attempts_stops_the_retries():
    clock = Clock()

    def slow_failure():
        clock.advance(1000)
        raise BROKEN

    app = Box(ask("look"), look=Flaky(slow_failure), execution=policy(tool_retries=3), clock=clock)
    result = app.run()
    assert len(app.look.entered) == 1 and (result.stop, result.detail) == (Stop.BUDGET, "seconds")


def test_a_retry_never_goes_past_the_tool_call_limit():
    app = Box(ask("look"), "no", look=Flaky(BROKEN), execution=policy(tool_retries=3), limits=Limits(max_tool_calls=2))
    result = app.run()
    assert len(app.look.entered) == 2 and result.tool_calls == 2


def test_retries_come_out_of_the_steps_slice():
    plan = plan_json(step_tool("a", "look", max_calls=2))
    app = Box(plan, ask("look", "one"), ask("look", "two"), "done", planned=True, look=Flaky(BROKEN),
              execution=policy(tool_retries=3))
    result = app.run()
    assert len(app.look.entered) == 2 and result.outcomes == (("a", "step_budget"),)


def test_permission_taken_away_between_attempts_stops_the_retries():
    allowed = {"read"}

    def revoke_then_fail():
        allowed.clear()
        raise BROKEN

    app = Box(ask("look"), "no", look=Flaky(revoke_then_fail), execution=policy(tool_retries=3),
              authorize=lambda p, perm: perm in allowed)
    result = app.run()
    assert len(app.look.entered) == 1 and states(result) == [("look", 1, "failed"), ("look", 2, "refused")]


def test_a_tool_replaced_between_attempts_is_not_retried():
    app = None
    other = Flaky("other")

    def replace_then_fail():
        app.registry._tools["look"] = Tool("look", "read", {"text": Param("str")}, other)
        raise BROKEN

    app = Box(ask("look"), "no", look=Flaky(replace_then_fail), execution=policy(tool_retries=3))
    app.run()
    assert len(app.look.entered) == 1 and other.entered == []


# ------------------------------------------------------------------------------------------------ retrying the model
def test_a_model_call_that_raised_is_made_again_and_nothing_is_written_twice():
    plan = plan_json(step_fixed("send", "send", text="a"))
    app = Box(plan, ConnectionError("blip"), "Sent.", planned=True, execution=ExecutionPolicy(model_retries=1))
    result = app.run()
    assert result.ok and app.send.entered == ["a"] and result.steps == 3
    assert app.model.seen[1] == app.model.seen[2]
    assert [t.outcome for t in result.trace if t.kind == "model"] == ["ok", "failed", "ok"]


def test_model_retries_are_bounded():
    app = Box(*[ConnectionError("down")] * 3, execution=ExecutionPolicy(model_retries=2))
    result = app.run()
    assert (result.stop, result.detail, result.steps, len(app.model.seen)) == (Stop.ERROR, "model_failed", 3, 3)


def test_model_retries_count_towards_the_step_limit():
    app = Box(*[ConnectionError("down")] * 2, execution=ExecutionPolicy(model_retries=3), limits=Limits(max_steps=2))
    result = app.run()
    assert (result.stop, result.detail, len(app.model.seen)) == (Stop.BUDGET, "steps", 2)


def test_a_model_is_not_called_again_after_a_cancel():
    seen: list = []

    def model(system, transcript, tools):
        seen.append(1)
        raise ConnectionError("down")

    app = Box(model=model, execution=ExecutionPolicy(model_retries=3))
    result = app.run(cancel=lambda: bool(seen))
    assert result.stop == Stop.CANCELLED and len(seen) == 1


@pytest.mark.parametrize("reply, detail", [
    ("not a turn", "bad_turn"),
    (say("   "), "empty_answer"),
    (use(call("send", text="x" * 5000)), "arguments_too_large"),
    (use(*[call("look", text=str(i)) for i in range(5)]), "calls_per_turn"),
])
def test_a_reply_that_is_not_accepted_is_not_asked_for_again(reply, detail):
    app = Box(model=_Replies(reply), execution=ExecutionPolicy(model_retries=3))
    result = app.run()
    assert (result.detail, len(app.model.seen)) == (detail, 1)


def test_a_withheld_answer_is_not_asked_for_again():
    app = Box("Run: SELECT name FROM users", execution=ExecutionPolicy(model_retries=3))
    result = app.run()
    assert (result.stop, len(app.model.seen)) == (Stop.WITHHELD, 1)


def test_the_default_does_not_retry_the_model():
    app = Box(ConnectionError("blip"), "never asked for")
    assert (app.run().detail, len(app.model.seen)) == ("model_failed", 1)


class _Replies:
    def __init__(self, reply):
        self.reply, self.seen = reply, []

    def __call__(self, system, transcript, tools):
        self.seen.append((system, transcript, tools))
        return self.reply
