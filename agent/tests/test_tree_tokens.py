"""The token budget (RT14): reported by the application, and fail closed."""
import threading

import pytest

from hermes_agent import FALLBACK, ExecutionPolicy, RecursionPolicy, Stop, TaskState, ToolCall, TreeBudget, report_tokens
from hermes_agent.testing import say, use

from tree_helpers import READ_ONLY, Tree, delegate, lookup, states

SUCCEEDED, FAILED = TaskState.SUCCEEDED, TaskState.FAILED
BUDGET = TreeBudget(max_tokens=100)


def spending(count, turn):
    """A model reply that reports `count` tokens from inside the call."""
    def reply(system, transcript, tools):
        report_tokens(count)
        if isinstance(turn, Exception):
            raise turn
        return turn
    return reply


def test_every_report_of_the_tree_is_added_up():
    t = Tree(spending(10, use(delegate("Part A."))), spending(20, say("a")), spending(30, say("root")), budget=BUDGET)
    result = t.run()
    assert result.ok and result.tokens == 60


def test_without_a_budget_nothing_has_to_be_reported():
    t = Tree(spending(7, use(delegate("Part A."))), say("a"), say("root"))
    result = t.run()
    assert result.ok and result.tokens == 7


def test_outside_a_tree_a_report_does_nothing():
    report_tokens(5)
    t = Tree(say("root"))
    assert t.run().tokens == 0
    report_tokens(5)


def test_an_answer_that_spends_the_budget_is_kept_and_no_call_follows():
    t = Tree(spending(60, use(delegate("Part A."))), spending(60, say("a")), budget=BUDGET)
    result = t.run()
    assert states(result) == [(1, None, 0, FAILED, "tree_tokens"), (2, 1, 1, SUCCEEDED, "")]
    assert (result.stop, result.detail, result.steps, result.tokens) == (Stop.BUDGET, "tree_tokens", 2, 120)


@pytest.mark.parametrize("spent, stop, children", [(99, Stop.DONE, 1), (100, Stop.BUDGET, 0), (101, Stop.BUDGET, 0)])
def test_the_budget_is_spent_when_it_is_reached(spent, stop, children):
    t = Tree(spending(spent, use(delegate("Part A."))), spending(0, say("a")), spending(0, say("root")), budget=BUDGET)
    result = t.run()
    assert result.stop == stop and len(result.tasks) == 1 + children


def test_the_last_answer_may_go_over_by_one_call():
    t = Tree(spending(500, say("root")), budget=BUDGET)
    result = t.run()
    assert result.ok and result.text == "root" and result.tokens == 500


def test_an_unreported_answer_of_the_root_is_not_used():
    t = Tree(say("the answer nobody paid for"), budget=BUDGET)
    result = t.run()
    assert (result.stop, result.detail, result.text) == (Stop.ERROR, "tokens_unreported", FALLBACK)
    assert states(result) == [(1, None, 0, FAILED, "tokens_unreported")] and result.steps == 1


def test_an_unreported_request_for_a_tool_runs_nothing():
    t = Tree(use(lookup("a"), delegate("Part A.")), budget=BUDGET)
    result = t.run()
    assert t.calls == [] and result.tool_calls == 0 and len(result.tasks) == 1 and t.denials() == []


def test_an_unreported_reply_of_a_child_stops_the_whole_tree():
    t = Tree(spending(1, use(delegate("Part A."))), say("CHILD-ANSWER"), budget=BUDGET)
    result = t.run()
    assert states(result) == [(1, None, 0, FAILED, "tokens_unreported"), (2, 1, 1, FAILED, "tokens_unreported")]
    assert (result.stop, result.detail, result.steps, result.text) == (Stop.ERROR, "tokens_unreported", 2, FALLBACK)


@pytest.mark.parametrize("count", [-1, True, False, 1.5, "10", None])
def test_what_is_not_a_count_is_no_report(count):
    t = Tree(spending(count, say("root")), budget=BUDGET)
    result = t.run()
    assert (result.detail, result.tokens) == ("tokens_unreported", 0)


def test_zero_is_a_report():
    assert Tree(spending(0, say("root")), budget=BUDGET).run().ok


def test_a_report_from_a_thread_without_the_context_does_not_arrive():
    def reply(system, transcript, tools):
        thread = threading.Thread(target=report_tokens, args=(10,))
        thread.start()
        thread.join()
        return say("root")

    result = Tree(reply, budget=BUDGET).run()
    assert (result.detail, result.tokens) == ("tokens_unreported", 0)


def test_a_tools_report_counts_but_is_not_the_models():
    spend = ToolCall("spend", {})
    t = Tree(spending(1, use(spend)), say("root"), budget=BUDGET)
    result = t.run()
    assert (result.tokens, result.detail) == (51, "tokens_unreported") and t.calls == [("spend",)]


# ------------------------------------------------------------------------------------------------ a model call that raised
def test_a_failed_call_that_reports_is_retried_as_usual():
    t = Tree(spending(0, RuntimeError("down")), spending(5, say("root")), budget=BUDGET,
             execution=ExecutionPolicy(read_only_tools=READ_ONLY, model_retries=1))
    result = t.run()
    assert result.ok and result.steps == 2


def test_a_failed_call_that_reports_nothing_is_not_retried():
    t = Tree(RuntimeError("down"), budget=BUDGET, execution=ExecutionPolicy(read_only_tools=READ_ONLY, model_retries=1))
    result = t.run()
    assert (result.stop, result.detail, result.steps) == (Stop.ERROR, "tokens_unreported", 1)


def test_a_child_is_not_tried_again_after_an_unreported_failure():
    t = Tree(spending(1, use(delegate("Part A."))), RuntimeError("down"), budget=BUDGET,
             policy=RecursionPolicy(child_retries=2))
    result = t.run()
    assert len(result.tasks[1].attempts) == 1 and result.steps == 2
    assert (result.stop, result.detail) == (Stop.ERROR, "tokens_unreported")
