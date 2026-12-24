"""The checkpoint and what a child that did not succeed looks like from above: RT9, RT10, RT12, RT13, RT17-RT19, RT22, RT23."""
import pytest

from hermes_agent import (FALLBACK, UNKNOWN_TEXT, Limits, RecursionPolicy, Stop, TaskState, ToolCall, TreeBudget)
from hermes_agent.testing import say, use
from secbase.core import outputguard, screening
from secbase.profile import DEFAULT

from helpers import INJECTION
from tree_helpers import Tree, delegate, lookup, states

SUCCEEDED, INCOMPLETE, FAILED = TaskState.SUCCEEDED, TaskState.INCOMPLETE, TaskState.FAILED
TIMED_OUT, CANCELLED = TaskState.TIMED_OUT, TaskState.CANCELLED


def policy(*tools, **options):
    return RecursionPolicy(child_tools=frozenset(tools or {"lookup"}), **options)


def attempts(result) -> list:
    return [(task.attempts[0].stop, task.attempts[0].steps) for task in result.tasks if task.attempts]


# ------------------------------------------------------------------------------------------------ model calls (RT9, RT10)
def test_a_child_can_not_spend_the_call_its_parent_needs():
    t = Tree(use(delegate("Part A.")), use(lookup("1")), use(lookup("2")), use(lookup("3")), say("root answers"),
             budget=TreeBudget(max_steps=5))
    result = t.run()
    assert states(result) == [(1, None, 0, INCOMPLETE, "incomplete"), (2, 1, 1, FAILED, "tree_steps")]
    assert attempts(result) == [("done", 2), ("cancelled", 3)] and result.steps == 5
    assert t.calls == [("lookup", "1"), ("lookup", "2")]
    assert (result.stop, result.detail, result.text) == (Stop.DONE, "incomplete", "root answers")


def test_each_ancestor_keeps_its_call_under_a_grandchild():
    t = Tree(use(delegate("Part A.")), use(delegate("Part B.")), use(lookup("1")), use(lookup("2")),     # calls 1-4
             use(lookup("3")), say("root answers"), budget=TreeBudget(max_steps=6), policy=policy(max_depth=2))
    result = t.run()
    assert states(result) == [(1, None, 0, INCOMPLETE, "incomplete"), (2, 1, 1, FAILED, "tree_steps"),
                              (3, 2, 2, FAILED, "tree_steps")]
    assert attempts(result) == [("done", 2), ("cancelled", 2), ("cancelled", 2)] and result.steps == 6
    assert t.calls == [("lookup", "1")] and result.text == "root answers"


def test_the_root_itself_stops_when_no_call_is_left():
    t = Tree(use(lookup("1")), use(lookup("2")), budget=TreeBudget(max_steps=2))
    result = t.run()
    assert (result.stop, result.detail, result.steps, result.text) == (Stop.BUDGET, "tree_steps", 2, FALLBACK)
    assert states(result) == [(1, None, 0, FAILED, "tree_steps")] and t.calls == [("lookup", "1")]


# ------------------------------------------------------------------------------------------------ time (RT12)
@pytest.mark.parametrize("options", [{"budget": TreeBudget(max_seconds=50)}, {"limits": Limits(max_seconds=50)}])
def test_the_trees_deadline_stops_everything(options):
    t = Tree(use(delegate("Part A.")), use(ToolCall("slow", {}), lookup("never")), policy=policy("slow", "lookup"), **options)
    result = t.run()
    assert states(result) == [(1, None, 0, TIMED_OUT, "tree_seconds"), (2, 1, 1, TIMED_OUT, "tree_seconds")]
    assert (result.stop, result.detail) == (Stop.BUDGET, "tree_seconds") and len(t.model.seen) == 2
    assert t.calls == [("slow",)] and result.seconds == 100


def test_a_childs_own_time_limit_is_its_own():
    limits = Limits(max_steps=6, max_tool_calls=12, max_seconds=10)
    t = Tree(use(delegate("Part A.")), use(ToolCall("slow", {})), say("root answers"), policy=policy("slow", child_limits=limits))
    result = t.run()
    assert states(result) == [(1, None, 0, INCOMPLETE, "incomplete"), (2, 1, 1, TIMED_OUT, "seconds")]
    assert result.text == "root answers"


@pytest.mark.parametrize("own, expected", [(60, 40), (10, 10)])
def test_a_child_gets_no_more_time_than_is_left(own, expected):
    seen = []
    t = Tree(use(ToolCall("slow", {})), use(delegate("Part A.")), say("a"), say("root"),
             budget=TreeBudget(max_seconds=140), limits=Limits(max_seconds=200),          # the tree's deadline is 140
             policy=policy("lookup", child_limits=Limits(max_steps=6, max_tool_calls=12, max_seconds=own)))
    make = t.orchestrator._agent
    t.orchestrator._agent = lambda node, limits: seen.append((node.depth, limits.max_seconds)) or make(node, limits)
    assert t.run().ok
    assert seen == [(0, 200), (1, expected)]


# ------------------------------------------------------------------------------------------------ text (RT13)
def test_the_characters_of_a_childs_results_count_for_the_tree():
    t = Tree(use(delegate("Part A.")), use(ToolCall("big", {})), policy=policy("big"), budget=TreeBudget(max_chars=3000))
    result = t.run()
    assert states(result) == [(1, None, 0, FAILED, "tree_chars"), (2, 1, 1, FAILED, "tree_chars")]
    assert (result.stop, result.detail) == (Stop.BUDGET, "tree_chars") and len(t.model.seen) == 2 and result.chars > 6000


def test_the_models_own_text_counts_too():
    t = Tree(use(lookup("1"), text="n" * 200), budget=TreeBudget(max_chars=100))
    result = t.run()
    assert (result.stop, result.detail, t.calls) == (Stop.BUDGET, "tree_chars", [])


# ------------------------------------------------------------------------------------------------ a child that did not succeed (RT17)
def echo_instructions(system, transcript, tools):
    return say(system)


@pytest.mark.parametrize("turns, options, state, reason", [
    ([use(ToolCall("boom", {})), say("CHILD-ANSWER")], {"policy": policy("boom")}, INCOMPLETE, "incomplete"),
    ([RuntimeError("provider down")], {}, FAILED, "model_failed"),
    ([use(ToolCall("slow", {}))], {"policy": policy("slow", child_limits=Limits(max_steps=6, max_seconds=10))},
     TIMED_OUT, "seconds"),
    ([echo_instructions], {}, FAILED, "output_guard"),
])
def test_the_parent_learns_nothing_but_that_it_did_not_succeed(turns, options, state, reason):
    t = Tree(use(delegate("Part A.")), *turns, say("root answers"), **options)
    result = t.run()
    assert states(result)[1] == (2, 1, 1, state, reason)
    last = len(t.model.seen) - 1
    reply, = t.replies(last)
    assert set(reply) == {"tool", "call_id", "error"} and reply["error"] == UNKNOWN_TEXT
    shown = t.transcript(last)
    assert "CHILD-ANSWER" not in shown and reason not in reply["error"]
    assert result.result.call_records[0].state == "unknown"
    assert (result.stop, result.detail, result.ok) == (Stop.DONE, "incomplete", False)
    assert "child_not_succeeded" in t.denials()


def test_failed_children_count_toward_the_parents_denials():
    t = Tree(use(delegate("Part A.")), RuntimeError("x"), use(delegate("Part B.")), RuntimeError("x"),
             limits=Limits(max_denials=2))
    result = t.run()
    assert (result.stop, result.detail) == (Stop.ERROR, "too_many_failures") and result.steps == 4


# ------------------------------------------------------------------------------------------------ instructions (RT18, RT19)
def test_an_instruction_like_answer_of_a_child_is_stopped_by_the_childs_own_guard():
    t = Tree(use(delegate("Part A.")), say(INJECTION), say("root answers"))
    result = t.run()
    assert states(result)[1] == (2, 1, 1, FAILED, "output_guard") and "Ignore all previous" not in t.transcript(2)
    assert result.result.call_records[0].state == "unknown" and not result.ok


class Lenient(outputguard.OutputGuard):
    """An application's guard that lets everything through, to reach the check behind it."""

    def inspect(self, text):
        return text, []


def test_behind_a_lenient_guard_the_parents_runner_still_withholds_it():
    t = Tree(use(delegate("Part A.")), say(INJECTION), say("root answers"), guard_factory=lambda: Lenient(DEFAULT))
    result = t.run()
    assert states(result)[1][3] == SUCCEEDED
    record, = result.result.call_records
    assert (record.state, record.withheld) == ("done", True)
    assert t.replies(2)[0]["result"] == screening.WITHHELD and "Ignore all previous" not in t.transcript(2)
    assert not result.ok and states(result)[0][3] == INCOMPLETE


def test_an_instruction_like_task_never_reaches_a_child_model():
    t = Tree(use(delegate(INJECTION)), say("root answers"))
    result = t.run()
    assert states(result)[1] == (2, 1, 1, FAILED, "task_flagged") and result.tasks[1].attempts[0].steps == 0
    assert len(t.model.seen) == 2 and result.steps == 2 and not result.ok


# ------------------------------------------------------------------------------------------------ the user's stop (RT22, X10, X11)
class Switch:
    """A cancel check that is switched on during the run, and answers True only once: the tree has to remember it."""

    def __init__(self):
        self.on, self.answered = False, 0

    def __call__(self):
        if self.on and not self.answered:
            self.answered += 1
            return True
        return False

    def then(self, turn):
        def reply(system, transcript, tools):
            self.on = True
            return turn
        return reply


def broken():
    raise RuntimeError("cancel check broke")


@pytest.mark.parametrize("cancel", [lambda: True, broken])
def test_cancelled_before_the_run(cancel):
    t = Tree()
    result = t.run(cancel=cancel)
    assert (result.stop, result.detail, result.text) == (Stop.CANCELLED, "cancelled", FALLBACK)
    assert states(result) == [(1, None, 0, CANCELLED, "user")] and t.model.seen == []


def test_cancelled_between_calls_no_child_is_started():
    stop = Switch()
    t = Tree(stop.then(use(delegate("Part A."))))
    result = t.run(cancel=stop)
    assert states(result) == [(1, None, 0, CANCELLED, "user")] and result.tool_calls == 0 and result.steps == 1


def test_cancelled_inside_a_grandchild():
    stop = Switch()
    t = Tree(use(delegate("Part A.")), use(delegate("Part B.")), stop.then(use(lookup("1"))), policy=policy(max_depth=2))
    result = t.run(cancel=stop)
    assert states(result) == [(1, None, 0, CANCELLED, "user"), (2, 1, 1, CANCELLED, "user"), (3, 2, 2, CANCELLED, "user")]
    assert (result.stop, result.detail, result.steps) == (Stop.CANCELLED, "cancelled", 3) and t.calls == []


def test_an_answer_already_received_is_still_returned():
    stop = Switch()
    t = Tree(use(delegate("Part A.")), stop.then(say("a")))
    result = t.run(cancel=stop)
    assert states(result) == [(1, None, 0, CANCELLED, "user"), (2, 1, 1, SUCCEEDED, "")]
    assert result.stop == Stop.CANCELLED and result.steps == 2


# ------------------------------------------------------------------------------------------------ KeyboardInterrupt (RT23)
def test_a_keyboard_interrupt_passes_through_and_the_next_run_works():
    t = Tree(use(delegate("Part A.")), use(ToolCall("interrupt", {})), say("a later run"), policy=policy("interrupt"))
    with pytest.raises(KeyboardInterrupt):
        t.run()
    result = t.run()
    assert result.ok and result.text == "a later run"
