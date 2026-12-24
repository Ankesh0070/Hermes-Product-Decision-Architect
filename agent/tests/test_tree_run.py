"""Delegating, and what the runner gate refuses: RT1, RT5-RT8, RT11, RT16, RT24, RT27 of the design's test plan."""
import json
import threading

import pytest

from hermes_agent import (DENIED_TEXT, FALLBACK, UNKNOWN_TEXT, ExecutionPolicy, Limits, RecursionPolicy, Stop, TaskState,
                          ToolCall, TreeBudget, Turn)
from hermes_agent.testing import say, use
from secbase.core import events
from secbase.core.tools import Tool

from tree_helpers import BOSS, PLAIN, READ_ONLY, TASK, Tree, delegate, lookup, states

SUCCEEDED, INCOMPLETE, FAILED, REFUSED = TaskState.SUCCEEDED, TaskState.INCOMPLETE, TaskState.FAILED, TaskState.REFUSED
CHILD_TOOLS = frozenset({"lookup"})


# ------------------------------------------------------------------------------------------------ one child (RT1)
def test_a_child_does_a_part_and_the_parent_gets_its_answer_as_data():
    t = Tree(use(delegate("Look up alpha.")), say("alpha is one"), say("Done: alpha is one."))
    result = t.run()
    assert result.ok and (result.stop, result.detail, result.text) == (Stop.DONE, "", "Done: alpha is one.")
    assert states(result) == [(1, None, 0, SUCCEEDED, ""), (2, 1, 1, SUCCEEDED, "")]
    assert (result.steps, result.tool_calls, result.result.steps) == (3, 1, 2)
    assert [a.steps for task in result.tasks for a in task.attempts] == [2, 1]
    # the child was given its task and nothing else
    child = t.model.seen[1][1]
    assert len(child) == 1 and "Look up alpha." in child[0].content and TASK not in child[0].content
    reply, = t.replies(2)
    assert (reply["tool"], reply["result"]) == ("delegate_task", "alpha is one")
    assert result.result.call_records[0].state == "done"


def test_every_character_named_in_the_design_is_counted():
    task = "Look up alpha."
    first = Turn("note", (delegate(task),), "state")
    t = Tree(first, say("one"), say("fine"))
    result = t.run()
    arguments = len(json.dumps({"task": task}, separators=(",", ":")))
    assert result.chars == len("note") + len("state") + arguments + len(task) + len("one") + len("one") + len("fine")


def test_the_helper_is_described_without_names_of_permissions():
    t = Tree(say("done"))
    t.run()
    spec = next(s for s in t.model.seen[0][2] if s["name"] == "delegate_task")
    assert "helper that can only read" in spec["description"] and "agent.delegate" not in repr(spec)
    assert spec["parameters"] == {"task": {"kind": "str", "required": True, "max_len": 600}}


def test_the_correlation_id_is_one_for_the_whole_tree():
    t = Tree(use(delegate("Look up alpha.")), use(ToolCall("nothing_here", {})), say("no"), say("done"))
    t.run(correlation_id="run-7")
    assert t.sink.events and {e.correlation_id for e in t.sink.events} == {"run-7"}


def test_nothing_in_the_ledger_is_text():
    t = Tree(use(delegate("Look up alpha.")), say("alpha is one"), say("Done."))
    result = t.run()
    kept = repr(result.tasks)
    assert "alpha" not in kept and TASK not in kept and "Done." not in kept


# ------------------------------------------------------------------------------------------------ who may (RT5)
def test_without_the_permission_a_refused_request_leaves_no_task_even_when_no_child_could_start():
    t = Tree(use(delegate(TASK)), say("I could not."), budget=TreeBudget(max_steps=2))
    result = t.run(principal=PLAIN)
    assert len(result.tasks) == 1 and t.denials() == ["not_authorised"]


def test_without_the_permission_there_is_no_helper():
    t = Tree(use(delegate("Look up alpha.")), say("I could not."))
    result = t.run(principal=PLAIN)
    assert "delegate_task" not in t.offered(0)
    assert states(result) == [(1, None, 0, INCOMPLETE, "incomplete")]
    assert t.denials() == ["not_authorised"] and result.tool_calls == 1 and not result.ok
    assert t.replies(1)[0]["error"] == DENIED_TEXT


@pytest.mark.parametrize("arguments", [{}, {"task": 7}, {"task": "x" * 601}, {"task": "a\x00b"}, {"task": "fine", "tools": "all"},
                                       {"Task": "wrong key"}])
def test_a_delegation_the_runner_would_refuse_leaves_no_task(arguments):
    t = Tree(use(ToolCall("delegate_task", arguments)), say("I could not."), budget=TreeBudget(max_steps=2))
    result = t.run()
    assert len(result.tasks) == 1 and result.tool_calls == 1 and len(t.denials()) == 1 and not result.ok
    assert result.result.call_records[0].state == "refused"


# ------------------------------------------------------------------------------------------------ depth (RT6)
def test_at_depth_one_a_child_has_no_helper_and_can_not_force_one():
    t = Tree(use(delegate("Part A.")), use(delegate("Part B.")), say("child done"), say("root done"))
    result = t.run()
    assert "delegate_task" in t.offered(0) and t.offered(1) == {"lookup"}
    assert states(result) == [(1, None, 0, INCOMPLETE, "incomplete"), (2, 1, 1, INCOMPLETE, "incomplete"),
                              (3, 2, 2, REFUSED, "depth")]
    assert result.steps == 4 and t.denials()[0] == "depth"


def test_at_depth_two_there_is_a_grandchild_and_no_further():
    t = Tree(use(delegate("Part A.")), use(delegate("Part B.")), say("grandchild done"), say("child done"), say("root done"),
             policy=RecursionPolicy(max_depth=2, child_tools=CHILD_TOOLS))
    result = t.run()
    assert result.ok and [task.depth for task in result.tasks] == [0, 1, 2]
    assert [t.offered(i) == {"lookup", "delegate_task"} for i in (1, 2)] == [True, False] and t.offered(2) == {"lookup"}


def test_a_child_can_not_use_a_tool_that_is_not_a_childs():
    t = Tree(use(delegate("Read the big page.")), use(ToolCall("big", {})), say("could not"), say("done"))
    result = t.run()
    assert t.calls == [] and t.offered(1) == {"lookup"} and states(result)[1][3] == INCOMPLETE and not result.ok


def test_asking_for_a_tool_that_does_not_exist_spends_a_call_of_the_tree():
    t = Tree(use(ToolCall("nothing_here", {})), use(lookup("a")), say("root"), budget=TreeBudget(max_tool_calls=1))
    result = t.run()
    assert t.calls == [] and result.tool_calls == 1 and t.denials() == ["unknown_tool", "tree_tool_calls"]


# ------------------------------------------------------------------------------------------------ how many (RT7, RT8)
@pytest.mark.parametrize("policy, reason", [
    (RecursionPolicy(max_nodes=3, child_tools=CHILD_TOOLS), "nodes"),
    (RecursionPolicy(max_children=2, child_tools=CHILD_TOOLS), "children"),
])
def test_one_child_too_many_is_refused_and_never_starts(policy, reason):
    t = Tree(use(delegate("Part A."), delegate("Part B."), delegate("Part C.")), say("a"), say("b"), say("root"), policy=policy)
    result = t.run()
    assert states(result)[1:] == [(2, 1, 1, SUCCEEDED, ""), (3, 1, 1, SUCCEEDED, ""), (4, 1, 1, REFUSED, reason)]
    assert result.tasks[3].attempts == () and result.steps == 4 and result.tool_calls == 2
    assert t.denials() == [reason] and t.replies(3)[2]["error"] == DENIED_TEXT
    assert (result.stop, result.detail, result.ok) == (Stop.DONE, "incomplete", False)


def test_model_calls_left_for_two_children_of_four():
    policy = RecursionPolicy(max_children=4, child_tools=CHILD_TOOLS)
    t = Tree(use(*(delegate(f"Part {n}.") for n in "ABCD")), say("a"), say("b"), say("root"), policy=policy,
             budget=TreeBudget(max_steps=4))
    result = t.run()
    assert [(task.state, task.reason) for task in result.tasks[1:]] == [(SUCCEEDED, ""), (SUCCEEDED, ""),
                                                                         (REFUSED, "tree_budget"), (REFUSED, "tree_budget")]
    assert result.steps == 4 and (result.stop, result.text) == (Stop.DONE, "root")


@pytest.mark.parametrize("budget", [TreeBudget(max_chars=120), TreeBudget(max_tool_calls=1)])
def test_no_child_without_room_for_it(budget):
    t = Tree(use(lookup("a")), use(delegate("Part A, which is a long enough task to need room of its own.")), say("root"),
             budget=budget)
    result = t.run()
    assert states(result)[1] == (2, 1, 1, REFUSED, "tree_budget") and result.steps == 3


# ------------------------------------------------------------------------------------------------ tool calls (RT11)
def test_a_spent_tool_budget_refuses_and_the_model_still_answers():
    t = Tree(use(lookup("a")), use(lookup("b")), use(lookup("c")), say("two of three"), budget=TreeBudget(max_tool_calls=2))
    result = t.run()
    assert t.calls == [("lookup", "a"), ("lookup", "b")] and result.tool_calls == 2
    assert t.denials() == ["tree_tool_calls"] and result.result.call_records[2].state == "refused"
    assert (result.stop, result.detail, result.text) == (Stop.DONE, "incomplete", "two of three")


def test_a_retry_of_a_tool_is_a_call_of_the_tree():
    t = Tree(use(ToolCall("boom", {})), say("it failed"), budget=TreeBudget(max_tool_calls=2),
             execution=ExecutionPolicy(read_only_tools=READ_ONLY, tool_retries=2))
    result = t.run()
    assert t.calls == [("boom",), ("boom",)] and result.tool_calls == 2
    assert [r.state for r in result.result.call_records] == ["failed", "failed", "refused"]


def test_a_retried_model_call_is_a_call_of_the_tree():
    t = Tree(use(delegate("Part A.")), RuntimeError("provider down"), say("a"), say("root"),
             execution=ExecutionPolicy(read_only_tools=READ_ONLY, model_retries=1))
    result = t.run()
    assert result.ok and result.steps == 4 and result.tasks[1].attempts[0].steps == 2


# ------------------------------------------------------------------------------------------------ repeats (RT16, X1, X2)
def test_a_child_may_not_ask_for_the_root_task_again():
    t = Tree(use(delegate("Part A.")), use(delegate("find BOTH values   and report.")), say("child"), say("root"),
             policy=RecursionPolicy(max_depth=2, child_tools=CHILD_TOOLS))
    result = t.run()
    assert states(result)[2] == (3, 2, 2, REFUSED, "cycle") and t.denials()[0] == "cycle"


def test_a_grandchild_may_not_ask_for_its_parents_task_again():
    t = Tree(use(delegate("Part A.")), use(delegate("Part B.")), use(delegate("Part A.")), say("g"), say("c"), say("root"),
             policy=RecursionPolicy(max_depth=3, child_tools=CHILD_TOOLS))
    result = t.run()
    assert states(result)[3] == (4, 3, 3, REFUSED, "cycle")


def test_the_same_task_is_not_done_twice():
    t = Tree(use(delegate("Part A."), delegate("part   a.")), say("a"), say("root"))
    result = t.run()
    assert states(result)[2] == (3, 1, 1, REFUSED, "duplicate") and result.steps == 3


def test_a_refused_child_marks_its_parent_even_when_a_later_one_succeeds():
    t = Tree(use(delegate("Part A.")), say("a"), use(delegate("part a.")), use(delegate("Part B.")), say("b"), say("root"))
    result = t.run()
    assert [(task.state, task.reason) for task in result.tasks] == [(INCOMPLETE, "incomplete"), (SUCCEEDED, ""),
                                                                     (REFUSED, "duplicate"), (SUCCEEDED, "")]
    assert [r.state for r in result.result.call_records] == ["done", "refused", "done"]
    assert (result.stop, result.detail, result.ok) == (Stop.DONE, "incomplete", False)


# ------------------------------------------------------------------------------------------------ arguments too large (RT27, X12)
@pytest.mark.parametrize("task, limits", [("x" * 5000, Limits()), ("é" * 40, Limits(max_argument_chars=100))])
def test_arguments_over_the_limit_end_the_node_before_any_child(task, limits):
    t = Tree(use(delegate(task)), limits=limits)
    result = t.run()
    assert (result.stop, result.detail) == (Stop.ERROR, "arguments_too_large") and len(result.tasks) == 1
    assert states(result)[0][3:] == (FAILED, "arguments_too_large") and result.text == FALLBACK


# ------------------------------------------------------------------------------------------------ orchestration code raising (X15)
def test_a_broken_piece_of_the_orchestration_fails_that_child():
    made = []

    def guards():
        made.append(1)
        if len(made) == 2:
            raise RuntimeError("no guard for the child")

    t = Tree(use(delegate("Part A.")), say("root"), guard_factory=guards)
    result = t.run()
    assert states(result) == [(1, None, 0, INCOMPLETE, "incomplete"), (2, 1, 1, FAILED, "internal")]
    assert result.tasks[1].attempts == () and result.result.call_records[0].state == "unknown"
    assert t.replies(1)[0]["error"] == UNKNOWN_TEXT and not result.ok


def test_each_task_gets_a_guard_of_its_own():
    from secbase.core import outputguard
    from secbase.profile import DEFAULT

    made = []

    def guards():
        made.append(outputguard.OutputGuard(DEFAULT))
        return made[-1]

    t = Tree(use(delegate("Part A.")), say("a"), say("root"), guard_factory=guards)
    assert t.run().ok and len(made) == 2 and made[0] is not made[1]


# ------------------------------------------------------------------------------------------------ no tree inside a tree (RT24, X14)
def test_a_tree_can_not_be_started_from_inside_one():
    holder, raised = [], []

    def nest():
        try:
            holder[0].run(BOSS, "another tree")
        except RuntimeError as err:
            raised.append(str(err))
            raise
        return "nested"

    t = Tree(use(ToolCall("nest", {})), say("done"), say("a second run"))
    t.runner.registry.register(Tool("nest", "read", {}, nest))
    orchestrator = type(t.orchestrator)(t.model, t.runner,
                                        execution=ExecutionPolicy(read_only_tools=READ_ONLY | {"nest"}))
    holder.append(orchestrator)
    result = orchestrator.run(BOSS, TASK)
    assert len(raised) == 1 and "no tree inside a tree" in raised[0]
    assert result.result.call_records[0].state == "failed" and len(t.model.seen) == 2
    assert orchestrator.run(BOSS, TASK).ok                          # the mark does not outlive the run


def test_two_runs_on_two_threads_have_their_own_trees():
    both_inside = threading.Barrier(2)

    def model(system, transcript, tools):
        asked = transcript[0].content
        name = "alpha" if "alpha" in asked else "beta"
        if "part of" in asked:
            return say("part done " + name)
        if len(transcript) == 1:
            both_inside.wait(timeout=10)
            return use(delegate("part of " + name))
        return say("all done " + name)

    t = Tree(model=model)
    results: dict = {}
    threads = [threading.Thread(target=lambda n=n: results.update({n: t.run("job " + n)})) for n in ("alpha", "beta")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=20)
    assert sorted(results) == ["alpha", "beta"]
    for name, result in results.items():
        assert result.ok and result.text == "all done " + name and (result.steps, len(result.tasks)) == (3, 2)
    assert results["alpha"].tasks[1].signature != results["beta"].tasks[1].signature


def test_a_refused_child_is_logged_with_a_fixed_word_and_no_task():
    t = Tree(use(delegate("Part A.")), say("root"), budget=TreeBudget(max_steps=2))
    result = t.run()
    assert states(result)[1] == (2, 1, 1, REFUSED, "tree_budget")
    denied, = [e for e in t.sink.events if e.type == events.TOOL_DENIED]
    assert (denied.detail["reason"], denied.detail["tool"], denied.principal_id) == ("tree_budget", "delegate_task", "boss")
    assert "Part A." not in repr([e.as_dict() for e in t.sink.events])


@pytest.mark.parametrize("again", ["PART A.", "  part \n a.  ", "Pa\u200brt A.", "Pa\u2060rt A."])
def test_the_same_task_written_differently_is_a_duplicate(again):
    t = Tree(use(delegate("Part A.")), say("a"), use(delegate(again)), say("root"))
    result = t.run()
    assert [task.reason for task in result.tasks] == ["incomplete", "", "duplicate"]
    assert len(t.model.seen) == 4 and not result.ok
