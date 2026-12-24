"""The tree's own events, and secrets that must not end up in them, in the ledger or in front of a model (RT25)."""
import pytest

from hermes_agent import CHILD_NOT_SUCCEEDED, CHILD_SPAWN_REFUSED, TREE_STOPPED, RecursionPolicy, Stop, ToolCall, TreeBudget
from hermes_agent.testing import say, use

from helpers import SECRET
from tree_helpers import Tree, delegate, lookup

OWN = (CHILD_SPAWN_REFUSED, CHILD_NOT_SUCCEEDED, TREE_STOPPED)


def own(t) -> list:
    return [(e.type, e.detail) for e in t.sink.events if e.type in OWN]


def test_a_tree_that_goes_well_adds_no_event_of_its_own():
    t = Tree(use(delegate("Part A.")), say("a"), say("root"))
    assert t.run().ok and own(t) == []


def test_a_refused_child():
    t = Tree(use(delegate("Part A.")), say("root"), budget=TreeBudget(max_steps=2))
    t.run(correlation_id="run-9")
    event, = [e for e in t.sink.events if e.type == CHILD_SPAWN_REFUSED]
    assert event.detail == {"depth": 1, "reason": "tree_budget"}
    assert (event.correlation_id, event.principal_id, event.severity) == ("run-9", "boss", "warn")


def test_a_child_that_did_not_succeed_is_reported_once_however_often_it_was_tried():
    t = Tree(use(delegate("Part A.")), RuntimeError("x"), RuntimeError("x"), say("root"),
             policy=RecursionPolicy(child_retries=1))
    t.run()
    assert own(t) == [(CHILD_NOT_SUCCEEDED, {"node": 2, "depth": 1, "state": "failed", "reason": "model_failed"})]


def test_an_internal_failure_is_reported_too():
    made = []

    def guards():
        made.append(1)
        if len(made) == 2:
            raise RuntimeError("broken")

    t = Tree(use(delegate("Part A.")), say("root"), guard_factory=guards)
    t.run()
    assert own(t) == [(CHILD_NOT_SUCCEEDED, {"node": 2, "depth": 1, "state": "failed", "reason": "internal"})]


def test_a_child_that_ran_out_of_calls_is_not_a_stopped_tree():
    t = Tree(use(delegate("Part A.")), use(lookup("1")), say("root"), budget=TreeBudget(max_steps=3))
    t.run()
    assert [kind for kind, _ in own(t)] == [CHILD_NOT_SUCCEEDED]


@pytest.mark.parametrize("turns, options, run, reason, steps, tool_calls", [
    ([use(lookup("1"))], {"budget": TreeBudget(max_steps=1)}, {}, "tree_steps", 1, 0),
    ([use(lookup("1"), text="n" * 90)], {"budget": TreeBudget(max_chars=50)}, {}, "tree_chars", 1, 0),
    ([say("unpaid")], {"budget": TreeBudget(max_tokens=5)}, {}, "tokens_unreported", 1, 0),
    ([], {}, {"cancel": lambda: True}, "user", 0, 0),
])
def test_a_stopped_tree(turns, options, run, reason, steps, tool_calls):
    t = Tree(*turns, **options)
    t.run(**run)
    assert own(t) == [(TREE_STOPPED, {"reason": reason, "steps": steps, "tool_calls": tool_calls})]


def test_a_stop_latched_under_the_roots_own_failure_is_still_reported():
    t = Tree(RuntimeError("down"), budget=TreeBudget(max_tokens=5))
    result = t.run()
    assert (result.stop, result.detail) == (Stop.ERROR, "model_failed")          # the root's own words
    assert own(t) == [(TREE_STOPPED, {"reason": "tokens_unreported", "steps": 1, "tool_calls": 0})]


def test_every_event_of_its_own_says_who_and_which_run():
    t = Tree(use(delegate("Part A.")), RuntimeError("down"),  # a child that fails
             use(delegate("Part B.")),                          # no call left for a second one: refused
             use(lookup("1")),                                  # and the tree's calls are spent
             budget=TreeBudget(max_steps=4))
    t.run(correlation_id="run-7")
    mine = [e for e in t.sink.events if e.type in OWN]
    assert {e.type for e in mine} == set(OWN)
    assert {(e.correlation_id, e.principal_id) for e in mine} == {("run-7", "boss")}


# ------------------------------------------------------------------------------------------------ secrets (RT25)
def test_secrets_in_tasks_results_and_answers_stay_out_of_everything_kept():
    t = Tree(use(delegate("Look up the key " + SECRET)),       # the root model's own words: it saw no secret, it made one up
             use(ToolCall("leak", {})),                        # a tool result that holds one
             say("the key is " + SECRET),                      # a child's answer that holds one
             say("root done"), policy=RecursionPolicy(child_tools={"leak"}))
    result = t.run("Use the key " + SECRET + " to find the values.")
    shown = "\n".join(t.transcript(i) for i in range(len(t.model.seen)))
    events = repr([e.as_dict() for e in t.sink.events])
    traces = repr([a.trace for task in result.tasks for a in task.attempts])
    for place in (shown, events, traces, repr(result.tasks), result.text):
        assert SECRET not in place
    assert t.calls == [("leak",)] and len(t.model.seen) == 4
