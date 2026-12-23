"""The numbers of a tree: every one of them is bounded, and nothing that is not a number gets in (RT3)."""
import pytest

from hermes_agent import Limits
from hermes_agent.tasktree import POLICY_BOUNDS, TREE_HARD, RecursionPolicy, TreeBudget

NOT_NUMBERS = [True, False, "6", [6]]
NOT_FINITE = [float("nan"), float("inf"), float("-inf")]


def test_the_defaults_are_the_approved_ones():
    budget, policy = TreeBudget(), RecursionPolicy()
    assert (budget.max_steps, budget.max_tool_calls, budget.max_seconds, budget.max_chars, budget.max_tokens) == (
        24, 48, 180.0, 400_000, None)
    assert (policy.max_depth, policy.max_nodes, policy.max_children, policy.child_retries, policy.max_task_chars) == (1, 6, 3, 0, 600)
    assert policy.child_tools == frozenset()
    assert (policy.child_limits.max_steps, policy.child_limits.max_tool_calls, policy.child_limits.max_seconds) == (6, 12, 60.0)


@pytest.mark.parametrize("name", sorted(TREE_HARD))
@pytest.mark.parametrize("value", NOT_NUMBERS + NOT_FINITE + [0, -1])
def test_a_budget_that_is_not_a_bounded_number_is_refused(name, value):
    with pytest.raises(ValueError):
        TreeBudget(**{name: value})


@pytest.mark.parametrize("name", sorted(TREE_HARD))
def test_each_budget_stops_at_its_ceiling(name):
    assert getattr(TreeBudget(**{name: TREE_HARD[name]}), name) == TREE_HARD[name]
    with pytest.raises(ValueError):
        TreeBudget(**{name: TREE_HARD[name] + 1})


def test_only_the_token_budget_can_be_off_and_only_the_clock_takes_fractions():
    assert TreeBudget(max_tokens=None).max_tokens is None and TreeBudget(max_seconds=0.5).max_seconds == 0.5
    for name in sorted(set(TREE_HARD) - {"max_tokens"}):
        with pytest.raises(ValueError):
            TreeBudget(**{name: None})
    for name in sorted(set(TREE_HARD) - {"max_seconds"}):
        with pytest.raises(ValueError):
            TreeBudget(**{name: 5.0})


@pytest.mark.parametrize("name", sorted(POLICY_BOUNDS))
@pytest.mark.parametrize("value", NOT_NUMBERS + NOT_FINITE + [-1, 1.5, 2.0, None])
def test_a_policy_number_that_is_not_a_whole_number_in_range_is_refused(name, value):
    with pytest.raises(ValueError):
        RecursionPolicy(**{name: value})


@pytest.mark.parametrize("name", sorted(set(POLICY_BOUNDS) - {"max_task_chars"}))
def test_each_policy_number_has_a_floor_and_a_ceiling(name):
    floor, ceiling = POLICY_BOUNDS[name]
    for value in (floor, ceiling):
        assert getattr(RecursionPolicy(**{name: value}), name) == value
    for value in (floor - 1, ceiling + 1):
        with pytest.raises(ValueError):
            RecursionPolicy(**{name: value})


def test_a_child_must_be_able_to_read_the_task_it_is_given():
    small = Limits(max_task_chars=100)
    assert RecursionPolicy(child_limits=small, max_task_chars=100).max_task_chars == 100
    with pytest.raises(ValueError):
        RecursionPolicy(child_limits=small, max_task_chars=101)
    with pytest.raises(ValueError):
        RecursionPolicy(max_task_chars=0)


@pytest.mark.parametrize("value", ["lookup", [1], ["lookup", None], None, 5, [["lookup"]]])
def test_child_tools_is_a_set_of_names(value):
    with pytest.raises(ValueError):
        RecursionPolicy(child_tools=value)


def test_child_tools_is_copied_and_frozen():
    names = ["lookup"]
    policy = RecursionPolicy(child_tools=names)
    names.append("send")
    assert policy.child_tools == frozenset({"lookup"})


@pytest.mark.parametrize("value", [None, {"max_steps": 6}, 6])
def test_child_limits_is_a_limits(value):
    with pytest.raises(ValueError):
        RecursionPolicy(child_limits=value)
