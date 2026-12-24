"""What an Orchestrator refuses to be built with (RT4), and what it takes over from the application's runner."""
import pytest

import hermes_agent
from hermes_agent import (DELEGATE_PERMISSION, DELEGATE_TOOL, ExecutionPolicy, Orchestrator, PlanPolicy, RecursionPolicy,
                          TreeBudget)
from hermes_agent.testing import ScriptedModel, say, use
from secbase.core import ratelimit
from secbase.core.tools import Tool, ToolDenied, ToolRegistry, ToolRunner

from helpers import Clock
from tree_helpers import BOSS, READ_ONLY, Tree, delegate, lookup, make_tools, states


def runner_with(*extra, cls=ToolRunner):
    registry = make_tools([], Clock())
    for tool in extra:
        registry.register(tool)
    return cls(registry, authorize=lambda p, perm: perm in p.permissions)


def build(runner=None, **options):
    options.setdefault("execution", ExecutionPolicy(read_only_tools=READ_ONLY))
    return Orchestrator(ScriptedModel([]), runner or runner_with(), **options)


WRITE = Tool("save_note", "write", {}, lambda: "saved")


def test_the_defaults_build():
    orchestrator = build()
    assert orchestrator.budget == TreeBudget() and orchestrator.policy == RecursionPolicy()
    assert (DELEGATE_TOOL, DELEGATE_PERMISSION) == ("delegate_task", "agent.delegate")


@pytest.mark.parametrize("options", [
    {"budget": None}, {"budget": {"max_steps": 3}}, {"policy": None}, {"limits": None},
    {"delegate_permission": ""}, {"delegate_permission": None},
    {"execution": ExecutionPolicy(read_only_tools=READ_ONLY | {DELEGATE_TOOL})},
    {"policy": RecursionPolicy(child_tools={"nothing_like_it"})},
    {"policy": RecursionPolicy(child_tools={"ghost"}), "execution": ExecutionPolicy(read_only_tools=READ_ONLY | {"ghost"})},
    {"policy": RecursionPolicy(child_tools={"lookup"}), "execution": ExecutionPolicy()},       # not listed read-only
    {"policy": RecursionPolicy(child_tools={DELEGATE_TOOL})},
])
def test_refused_configurations(options):
    with pytest.raises(ValueError):
        build(**options)


def test_a_token_budget_and_child_retries_are_accepted():
    orchestrator = build(budget=TreeBudget(max_tokens=1000), policy=RecursionPolicy(child_retries=2))
    assert (orchestrator.budget.max_tokens, orchestrator.policy.child_retries) == (1000, 2)


@pytest.mark.parametrize("runner", [None, object(), ToolRegistry()])
def test_only_a_tool_runner(runner):
    with pytest.raises(ValueError):
        Orchestrator(ScriptedModel([]), runner)


def test_an_application_tool_of_that_name_is_refused():
    with pytest.raises(ValueError, match="already"):
        build(runner_with(Tool(DELEGATE_TOOL, "read", {}, lambda: "mine")))


@pytest.mark.parametrize("child_tools", [frozenset(), frozenset({"save_note"})])
def test_no_tool_that_needs_approval_anywhere(child_tools):
    with pytest.raises(ValueError, match="approval"):
        build(runner_with(WRITE), policy=RecursionPolicy(child_tools=child_tools),
              execution=ExecutionPolicy(read_only_tools=READ_ONLY | {"save_note"}))


def test_the_application_decides_what_needs_approval():
    build(runner_with(WRITE), plan_policy=PlanPolicy(auto_permissions={"read", "write"}))


def test_the_names_are_exported():
    for name in ("Orchestrator", "DELEGATE_TOOL", "DELEGATE_PERMISSION", "TreeBudget", "RecursionPolicy", "TreeResult",
                 "TaskState", "TaskRecord", "AttemptRecord", "report_tokens", "CHILD_SPAWN_REFUSED", "CHILD_NOT_SUCCEEDED",
                 "TREE_STOPPED"):
        assert name in hermes_agent.__all__ and getattr(hermes_agent, name)


def test_the_applications_runner_is_not_changed_and_a_later_tool_is_not_seen():
    t = Tree(say("done"))
    before = t.runner.registry
    names = before.names
    t.runner.registry.register(WRITE)                              # after the orchestrator was built
    assert t.run().ok
    assert "save_note" not in t.offered(0) and DELEGATE_TOOL in t.offered(0)
    assert t.runner.registry is before and before.names == names | {"save_note"}


def test_a_check_an_application_added_to_the_runner_holds_in_a_child():
    class NoLookups(ToolRunner):
        def run(self, principal, call, *, correlation_id=""):
            if call["name"] == "lookup":
                raise ToolDenied("never_lookup")
            return super().run(principal, call, correlation_id=correlation_id)

    t = Tree(use(delegate("Look up alpha.")), use(lookup("alpha")), say("could not"), say("done"), runner_class=NoLookups)
    result = t.run()
    assert t.calls == [] and result.tasks[1].state == "incomplete" and not result.ok


def test_a_runner_with_its_own_table_can_not_reach_past_a_childs_tools():
    class OwnTable(ToolRunner):
        def __init__(self, registry, **options):
            super().__init__(registry, **options)
            self.table = registry

        def run(self, principal, call, *, correlation_id=""):
            tool = self.table.get(call["name"])
            if tool is not None:
                return self._result(tool, tool.handler(**call["arguments"]), principal, correlation_id)
            return super().run(principal, call, correlation_id=correlation_id)

    t = Tree(use(delegate("Read the big page.")), use(hermes_agent.ToolCall("big", {})), say("could not"), say("done"),
             runner_class=OwnTable)
    result = t.run()
    assert t.calls == [] and "unknown_tool" in t.denials()
    assert states(result)[1][3] == "incomplete"


def test_the_rate_limiter_is_the_applications_own_for_the_whole_tree():
    rare = hermes_agent.ToolCall("rare", {})
    t = Tree(use(rare), use(delegate("Read the rare value.")), use(rare), say("could not"), say("done"),
             limiter=ratelimit.InMemoryRateLimiter(), policy=RecursionPolicy(child_tools={"rare"}))
    result = t.run(principal=BOSS)
    assert t.calls == [("rare",)] and "rate_limited" in t.denials() and not result.ok
