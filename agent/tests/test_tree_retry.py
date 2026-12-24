"""Trying a child again (RT20), and every ending after which it is not tried again (RT21)."""
import pytest

from hermes_agent import ExecutionPolicy, Limits, RecursionPolicy, Stop, TaskState, ToolCall, TreeBudget, Turn
from hermes_agent.testing import say, use

from helpers import INJECTION, Clock
from tree_helpers import READ_ONLY, TASK, Tree, delegate, lookup, states

SUCCEEDED, INCOMPLETE, FAILED = TaskState.SUCCEEDED, TaskState.INCOMPLETE, TaskState.FAILED
TIMED_OUT = TaskState.TIMED_OUT


def policy(*tools, retries=2, **options):
    return RecursionPolicy(child_retries=retries, child_tools=frozenset(tools or {"lookup"}), **options)


def down():
    return RuntimeError("provider down")


def attempts(task) -> list:
    return [(a.n, a.stop, a.detail, a.steps) for a in task.attempts]


@pytest.mark.parametrize("retries", [0, 1, 2])
def test_a_failing_child_has_exactly_its_attempts(retries):
    t = Tree(use(delegate("Part A.")), *(down() for _ in range(retries + 1)), say("root"), policy=policy(retries=retries))
    result = t.run()
    assert states(result)[1] == (2, 1, 1, FAILED, "model_failed")
    assert attempts(result.tasks[1]) == [(n, "error", "model_failed", 1) for n in range(1, retries + 2)]
    assert result.steps == retries + 3 and result.tool_calls == 1 and result.text == "root"


def test_a_child_that_recovers_has_succeeded():
    t = Tree(use(delegate("Part A.")), down(), say("alpha"), say("root"), policy=policy())
    result = t.run()
    assert result.ok and attempts(result.tasks[1]) == [(1, "error", "model_failed", 1), (2, "done", "", 1)]
    assert t.replies(3)[0]["result"] == "alpha"
    assert len(t.model.seen[2][1]) == 1                          # it starts over, from the task alone


def test_the_retries_inside_an_attempt_still_happen():
    t = Tree(use(delegate("Part A.")), down(), down(), down(), say("a"), say("root"), policy=policy(retries=1),
             execution=ExecutionPolicy(read_only_tools=READ_ONLY, model_retries=1))
    result = t.run()
    assert result.ok and attempts(result.tasks[1]) == [(1, "error", "model_failed", 2), (2, "done", "", 2)]


def test_no_retry_without_a_call_left_for_it():
    t = Tree(use(delegate("Part A.")), down(), say("root"), policy=policy(), budget=TreeBudget(max_steps=3))
    result = t.run()
    assert len(result.tasks[1].attempts) == 1 and result.text == "root" and result.steps == 3


def test_no_retry_after_a_grandchild():
    t = Tree(use(delegate("Part A.")), use(delegate("Part B.")), say("b"), down(), say("root"), policy=policy(max_depth=2))
    result = t.run()
    assert len(result.tasks[1].attempts) == 1 and states(result)[2][3] == SUCCEEDED and result.text == "root"


def test_a_refused_request_does_not_stop_a_retry_but_still_marks_the_child():
    t = Tree(use(delegate("Part A.")), use(delegate(TASK)), down(), say("a"), say("root"), policy=policy(max_depth=2))
    result = t.run()
    assert [a.stop for a in result.tasks[1].attempts] == ["error", "done"]
    assert states(result)[1][3:] == (INCOMPLETE, "incomplete") and not result.ok


def test_a_grandchild_may_be_tried_again():
    t = Tree(use(delegate("Part A.")), use(delegate("Part B.")), down(), say("b"), say("a"), say("root"),
             policy=policy(max_depth=2))
    result = t.run()
    assert result.ok and len(result.tasks[2].attempts) == 2


def test_the_root_is_never_tried_again():
    t = Tree(down(), policy=policy())
    result = t.run()
    assert len(result.tasks[0].attempts) == 1 and (result.stop, result.detail) == (Stop.ERROR, "model_failed")


def test_no_retry_once_the_user_has_stopped():
    stop = []

    def fail(system, transcript, tools):
        stop.append(True)
        raise down()

    t = Tree(use(delegate("Part A.")), fail, policy=policy())
    result = t.run(cancel=lambda: bool(stop))
    assert len(result.tasks[1].attempts) == 1 and (result.stop, result.detail) == (Stop.CANCELLED, "cancelled")


def test_no_retry_after_the_deadline_and_each_attempt_gets_what_is_left():
    clock, seen = Clock(), []

    def fail_after(seconds):
        def reply(system, transcript, tools):
            clock.advance(seconds)
            raise down()
        return reply

    limits = Limits(max_steps=6, max_tool_calls=12, max_seconds=80)
    t = Tree(use(delegate("Part A.")), fail_after(30), fail_after(80), clock=clock, limits=Limits(max_seconds=100),
             policy=policy(child_limits=limits))
    make = t.orchestrator._agent
    t.orchestrator._agent = lambda node, allowed: seen.append((node.depth, allowed.max_seconds)) or make(node, allowed)
    result = t.run()
    assert seen == [(0, 100), (1, 80), (1, 70)] and len(result.tasks[1].attempts) == 2
    assert (result.stop, result.detail) == (Stop.BUDGET, "tree_seconds")


# ------------------------------------------------------------------------------------------------ endings that are final (RT21)
def echo_instructions(system, transcript, tools):
    return say(system)


SHORT = Limits(max_steps=6, max_tool_calls=12, max_seconds=10)


@pytest.mark.parametrize("turns, options, state, reason", [
    ([say("a")], {}, SUCCEEDED, ""),
    ([use(ToolCall("boom", {})), say("a")], {"policy": policy("boom")}, INCOMPLETE, "incomplete"),
    ([use(ToolCall("slow", {}))], {"policy": policy("slow", child_limits=SHORT)}, TIMED_OUT, "seconds"),
    ([echo_instructions], {}, FAILED, "output_guard"),
    ([lambda *a: "not a turn"], {}, FAILED, "bad_turn"),
    ([say("   ")], {}, FAILED, "empty_answer"),
    ([Turn("", (ToolCall("a", {}),) * 5)], {}, FAILED, "calls_per_turn"),
    ([use(ToolCall("x", {})), use(ToolCall("y", {})), use(ToolCall("z", {}))], {}, FAILED, "tool_denied"),
    ([use(lookup("1"))] * 4, {}, FAILED, "repeated_call"),
    ([use(lookup("v" * 5000))], {}, FAILED, "arguments_too_large"),
    ([use(lookup("1"))] * 2, {"policy": policy(child_limits=Limits(max_steps=2))}, FAILED, "steps"),
])
def test_no_other_ending_is_tried_again(turns, options, state, reason):
    options.setdefault("policy", policy())
    t = Tree(use(delegate("Part A.")), *turns, say("root"), **options)
    result = t.run()
    assert states(result)[1] == (2, 1, 1, state, reason) and len(result.tasks[1].attempts) == 1
    assert len(t.model.seen) == len(turns) + 2


def test_a_refused_task_is_not_tried_again():
    t = Tree(use(delegate(INJECTION)), say("root"), policy=policy())
    result = t.run()
    assert states(result)[1][3:] == (FAILED, "task_flagged") and len(result.tasks[1].attempts) == 1


def test_an_internal_failure_is_not_tried_again():
    made = []

    def guards():
        made.append(1)
        if len(made) == 2:
            raise RuntimeError("broken")

    t = Tree(use(delegate("Part A.")), say("root"), policy=policy(), guard_factory=guards)
    result = t.run()
    assert states(result)[1][3:] == (FAILED, "internal") and len(made) == 2
