"""From a run's own result to a task's state and the tree's result: the two tables of section 6, row by row, and once over runs
made by the real loop."""
import pytest
from helpers import Clock, INJECTION

from hermes_agent import Agent, Limits, RunResult, Stop
from hermes_agent.execution import CallRecord
from hermes_agent.tasktree import (CHECKPOINT_REASONS, LedgerError, TaskRecord, TaskState, TreeResult, node_outcome, tree_stop)
from hermes_agent.testing import ScriptedModel, call, say, use
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner

SUCCEEDED, INCOMPLETE = (TaskState.SUCCEEDED, ""), (TaskState.INCOMPLETE, "incomplete")


def run_result(stop=Stop.DONE, detail="", *calls):
    records = tuple(CallRecord(n, 0, tool, 1, state, withheld) for n, (tool, state, withheld) in enumerate(calls, 1))
    return RunResult("text", stop, detail, call_records=records)


def task(state, node=2):
    return TaskRecord(node, 1, 1, "s", state)


def done(tool="lookup"):
    return (tool, "done", False)


# ------------------------------------------------------------------------------------------------ one task
@pytest.mark.parametrize("calls, expected", [
    ((), SUCCEEDED),
    ((done(), done("send")), SUCCEEDED),
    ((("lookup", "refused", False), done()), SUCCEEDED),                     # made good by a later call of the same tool
    ((("lookup", "failed", False), done()), SUCCEEDED),
    ((done(), ("lookup", "refused", False)), INCOMPLETE),
    ((done(), ("lookup", "failed", False)), INCOMPLETE),
    ((("send", "refused", False), done()), INCOMPLETE),                      # another tool does not make it good
    ((("send", "unknown", False), done("send")), INCOMPLETE),                # an unknown outcome is never made good
    ((("lookup", "done", True),), INCOMPLETE),                               # withheld
    ((("lookup", "done", True), done()), INCOMPLETE),
    ((("lookup", "refused", False),), INCOMPLETE),
])
def test_an_answer_counts_only_when_what_it_asked_for_was_done(calls, expected):
    assert node_outcome(run_result(Stop.DONE, "", *calls)) == expected


@pytest.mark.parametrize("child", [s for s in TaskState.ALL if s != TaskState.SUCCEEDED])
def test_an_answer_over_a_child_that_did_not_succeed_is_incomplete(child):
    assert node_outcome(run_result(), "", (task(TaskState.SUCCEEDED), task(child, 3))) == INCOMPLETE


def test_an_answer_over_children_that_succeeded_is_a_success():
    assert node_outcome(run_result(), "", (task(TaskState.SUCCEEDED),)) == SUCCEEDED


@pytest.mark.parametrize("stop, detail, checkpoint, expected", [
    (Stop.CANCELLED, "cancelled", "user", (TaskState.CANCELLED, "user")),
    (Stop.CANCELLED, "cancelled", "tree_seconds", (TaskState.TIMED_OUT, "tree_seconds")),
    (Stop.CANCELLED, "cancelled", "tree_steps", (TaskState.FAILED, "tree_steps")),
    (Stop.CANCELLED, "cancelled", "tree_tokens", (TaskState.FAILED, "tree_tokens")),
    (Stop.CANCELLED, "cancelled", "tree_chars", (TaskState.FAILED, "tree_chars")),
    (Stop.ERROR, "model_failed", "tokens_unreported", (TaskState.FAILED, "tokens_unreported")),
    (Stop.ERROR, "too_many_failures", "user", (TaskState.CANCELLED, "user")),        # the checkpoint's word wins
    (Stop.BUDGET, "seconds", "", (TaskState.TIMED_OUT, "seconds")),
    (Stop.BUDGET, "steps", "", (TaskState.FAILED, "steps")),
    (Stop.CANCELLED, "cancel_check_failed", "", (TaskState.CANCELLED, "cancel_check_failed")),
    (Stop.REFUSED, "task_flagged", "", (TaskState.FAILED, "task_flagged")),
    (Stop.DENIED, "tool_denied", "", (TaskState.FAILED, "tool_denied")),
    (Stop.LOOP, "repeated_call", "", (TaskState.FAILED, "repeated_call")),
    (Stop.ERROR, "model_failed", "", (TaskState.FAILED, "model_failed")),
    (Stop.WITHHELD, "output_guard", "", (TaskState.FAILED, "output_guard")),
])
def test_a_run_that_did_not_answer(stop, detail, checkpoint, expected):
    assert node_outcome(run_result(stop, detail), checkpoint) == expected


def test_an_unknown_checkpoint_word_is_a_mistake():
    for make in (lambda: node_outcome(run_result(), "tree_stepz"), lambda: tree_stop(run_result(), "tree_stepz", ())):
        with pytest.raises(LedgerError):
            make()


# ------------------------------------------------------------------------------------------------ the tree
def test_an_answered_tree():
    everything = (task(TaskState.SUCCEEDED, 1), task(TaskState.SUCCEEDED))
    assert tree_stop(run_result(), "", everything) == (Stop.DONE, "")
    for state in [s for s in TaskState.ALL if s != TaskState.SUCCEEDED]:
        assert tree_stop(run_result(), "", (task(TaskState.SUCCEEDED, 1), task(state))) == (Stop.DONE, "incomplete")


@pytest.mark.parametrize("checkpoint, expected", [
    ("user", (Stop.CANCELLED, "cancelled")),
    ("tree_seconds", (Stop.BUDGET, "tree_seconds")),
    ("tree_steps", (Stop.BUDGET, "tree_steps")),
    ("tree_tokens", (Stop.BUDGET, "tree_tokens")),
    ("tree_chars", (Stop.BUDGET, "tree_chars")),
    ("tokens_unreported", (Stop.ERROR, "tokens_unreported")),
    ("", (Stop.LOOP, "repeated_call")),
])
def test_a_tree_whose_root_did_not_answer(checkpoint, expected):
    stop = Stop.LOOP if not checkpoint else Stop.CANCELLED
    detail = "repeated_call" if not checkpoint else "cancelled"
    assert tree_stop(run_result(stop, detail), checkpoint, ()) == expected


def test_every_checkpoint_word_has_a_known_stop():
    for word in CHECKPOINT_REASONS:
        assert tree_stop(run_result(Stop.CANCELLED), word, ())[0] in Stop.ALL


def test_a_tree_is_ok_only_when_it_answered_and_every_task_succeeded():
    root = run_result()
    good = (task(TaskState.SUCCEEDED, 1), task(TaskState.SUCCEEDED))
    assert TreeResult(root, Stop.DONE, tasks=good).ok and TreeResult(root, Stop.DONE, tasks=good).text == "text"
    assert not TreeResult(root, Stop.DONE, tasks=()).ok
    assert not TreeResult(root, Stop.BUDGET, "tree_steps", good).ok
    for state in [s for s in TaskState.ALL if s != TaskState.SUCCEEDED]:
        bad = TreeResult(root, Stop.DONE, "incomplete", (task(TaskState.SUCCEEDED, 1), task(state)))
        assert root.ok and not bad.ok                       # the root's own `ok` does not know about the other tasks


# ------------------------------------------------------------------------------------------------ over the real loop
def agent(*script, handler=lambda text: text, **kwargs):
    registry = ToolRegistry()
    registry.register(Tool("lookup", "read", {"text": Param("str")}, handler))
    return Agent(ScriptedModel(list(script)), ToolRunner(registry, authorize=lambda p, perm: True), **kwargs)


def broken(text):
    raise RuntimeError("lost the reply")


ASK = use(call("lookup", text="a"))


@pytest.mark.parametrize("made, expected", [
    (lambda: agent(say("fine")).run("u", "job"), SUCCEEDED),
    (lambda: agent(ASK, say("fine")).run("u", "job"), SUCCEEDED),
    (lambda: agent(use(call("nope")), say("fine")).run("u", "job"), INCOMPLETE),
    (lambda: agent(ASK, say("fine"), handler=broken).run("u", "job"), INCOMPLETE),
    (lambda: agent(ASK, say("fine"), handler=lambda text: INJECTION).run("u", "job"), INCOMPLETE),
    (lambda: agent(say("fine")).run("u", INJECTION), (TaskState.FAILED, "task_flagged")),
    (lambda: agent(RuntimeError("down")).run("u", "job"), (TaskState.FAILED, "model_failed")),
    (lambda: agent(ASK, say("x"), limits=Limits(max_steps=1)).run("u", "job"), (TaskState.FAILED, "steps")),
])
def test_results_of_the_loop(made, expected):
    assert node_outcome(made()) == expected


def test_a_cancelled_and_a_timed_out_run_of_the_loop():
    cancelled = agent(say("never")).run("u", "job", cancel=lambda: True)
    assert node_outcome(cancelled, "user") == (TaskState.CANCELLED, "user")
    clock = Clock()

    def slow(system, transcript, tools):
        clock.advance(500)
        return ASK

    late = agent(slow, say("never"), clock=clock).run("u", "job")
    assert node_outcome(late) == (TaskState.TIMED_OUT, "seconds")
