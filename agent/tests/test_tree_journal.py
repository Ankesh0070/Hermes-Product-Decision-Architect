"""An orchestrated run with an action journal: a parent run, a run per task under it, writes as actions of the root's run, and
nothing that lets the orchestrator or a model call a write verified. Offline."""
import json
import sys

import pytest
from test_write_truth import DONE, Store, classify, claim, put, shows

from hermes_agent import (Completion, ExecutionPolicy, MemoryJournal, Orchestrator, PlanPolicy, Probe, RecursionPolicy, Stop,
                          ToolContract, VerificationPolicy, WritePolicy, WriteState)
from hermes_agent.testing import ScriptedModel, call, say, use
from secbase.core import events
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner

from helpers import Principal

S = WriteState
BOSS = Principal("boss", frozenset({"read", "write", "agent.delegate"}))


def delegate(task="look at note z"):
    return use(call("delegate_task", task=task))


class Tree:
    def __init__(self, *turns, store=None, journal=None, mode="enforce", verification=True):
        self.store = store or Store()
        self.journal = journal if journal is not None else MemoryJournal()
        registry = ToolRegistry()
        key = {"key": Param("str", max_len=40)}
        registry.register(Tool("get", "read", key, self.store.get))
        registry.register(Tool("put", "write", {**key, "text": Param("str", max_len=200)}, self.store.put))
        self.sink = events.MemorySink()
        log = events.SecurityLog(self.sink)
        runner = ToolRunner(registry, authorize=lambda p, perm: perm in p.permissions, log=log)
        policy = VerificationPolicy(mode=mode, require_claims=True, journal=self.journal, contracts={
            "put": ToolContract(probe=Probe("get", lambda a: {"key": a["key"]}, shows), describe=lambda a: "note " + a["key"],
                                write=WritePolicy(classify, rejects_cleanly=True))})
        self.model = ScriptedModel([say(t) if isinstance(t, str) else t for t in turns])
        self.orchestrator = Orchestrator(
            self.model, runner, policy=RecursionPolicy(child_tools=frozenset({"get"})), log=log,
            execution=ExecutionPolicy(read_only_tools=frozenset({"get"})),
            plan_policy=PlanPolicy(auto_permissions=frozenset({"read", "write", "agent.delegate"})),
            verification=policy if verification else None)

    def run(self):
        return self.orchestrator.run(BOSS, "Do the task and report.")


def test_the_parent_run_the_task_runs_and_the_action_are_linked():
    tree = Tree(delegate(), use(call("get", key="z")), "note z is empty", use(put()), DONE)
    result = tree.run()
    parent = tree.journal.run_record(result.run_id)
    assert (parent.kind, parent.parent_run_id, parent.status, parent.completion) == ("orchestration", "", "ended",
                                                                                    Completion.COMPLETED)
    root, = tree.journal.child_runs(result.run_id)
    child, = tree.journal.child_runs(root.run_id)
    assert (root.kind, child.kind, child.completion) == ("task", "task", Completion.NO_WRITE)
    entry, = tree.journal.tree_entries(result.run_id)
    assert (entry.run_id, entry.tool_name, entry.current_state) == (root.run_id, "put", S.VERIFIED)
    assert result.ok and result.completion == Completion.COMPLETED and result.text == "Done and confirmed: “note a”."


def test_delegating_is_not_journaled_as_a_write():
    tree = Tree(delegate(), "nothing found", claim("I delegated and saved it."))
    result = tree.run()
    assert tree.journal.tree_entries(result.run_id) == () and result.completion == Completion.NO_WRITE and result.ok
    assert result.text == "Nothing was changed, saved or sent in this run."


def test_what_a_child_says_is_never_the_answer():
    tree = Tree(delegate(), "Maine note save kar diya hai.", claim("Saved."))
    result = tree.run()
    assert "save kar diya" not in result.text and "Saved" not in result.text and tree.store.puts == []


@pytest.mark.parametrize("how,state", [("error_text", S.RECONCILIATION_REQUIRED), ("rejects", S.FAILED),
                                       ("silent", S.RECONCILIATION_REQUIRED)])
def test_a_tree_with_a_write_that_is_not_verified_is_not_ok(how, state):
    tree = Tree(delegate(), "found", use(put()), claim("All done and verified."), store=Store(put=how))
    result = tree.run()
    entry, = tree.journal.tree_entries(result.run_id)
    assert entry.current_state == state and not result.ok and result.completion != Completion.COMPLETED
    assert tree.journal.run_record(result.run_id).completion == result.completion
    assert "All done" not in result.text and "Done and confirmed" not in result.text


def test_the_orchestrator_settles_no_action():
    callers = []

    class Watched(MemoryJournal):
        def settle(self, *args, **kwargs):
            callers.append(sys._getframe(1).f_code.co_filename)
            return super().settle(*args, **kwargs)

        def reconcile(self, *args, **kwargs):
            raise AssertionError("only a person's application calls this")

    Tree(delegate(), "found", use(put()), DONE, journal=Watched()).run()
    assert callers and not any(name.endswith("orchestrator.py") for name in callers)


def test_a_child_that_failed_leaves_the_tree_not_ok():
    tree = Tree(delegate(), RuntimeError("provider"), RuntimeError("provider"), claim("Done."))
    result = tree.run()
    assert not result.ok and tree.journal.run_record(result.run_id).status == "ended"
    assert all(run.status == "ended" for root in tree.journal.child_runs(result.run_id)
               for run in tree.journal.child_runs(root.run_id))


def test_without_a_parent_record_the_root_can_not_write():
    class NoParent(MemoryJournal):
        def open_run(self, run_id, *, kind="run", parent_run_id="", principal_id=""):
            if kind == "orchestration":
                raise OSError("full")
            return super().open_run(run_id, kind=kind, parent_run_id=parent_run_id, principal_id=principal_id)

    tree = Tree(use(put()), DONE, journal=NoParent())
    result = tree.run()
    assert tree.store.puts == [] and not result.ok and result.completion == Completion.UNKNOWN


def test_report_mode_answers_from_the_journal_and_is_not_ok():
    tree = Tree(use(put()), claim("Saved."), store=Store(put="error_text"), mode="report")
    result = tree.run()
    assert result.text == "Needs checking before it can be tried again: “note a”."
    assert not result.ok and result.stop == Stop.DONE


def test_a_policy_without_a_journal_is_refused():
    registry = ToolRegistry()
    runner = ToolRunner(registry, authorize=lambda p, perm: True)
    with pytest.raises(ValueError, match="journal"):
        Orchestrator(ScriptedModel([]), runner, verification=VerificationPolicy())


def test_a_write_tool_without_a_policy_is_refused_when_the_orchestrator_is_built():
    registry = ToolRegistry()
    registry.register(Tool("put", "write", {}, lambda: "saved"))
    runner = ToolRunner(registry, authorize=lambda p, perm: True)
    with pytest.raises(ValueError, match="WritePolicy"):
        Orchestrator(ScriptedModel([]), runner, plan_policy=PlanPolicy(auto_permissions=frozenset({"write"})),
                     verification=VerificationPolicy(journal=MemoryJournal()))


def test_without_verification_an_orchestrated_run_is_as_before():
    tree = Tree(use(put()), "Saved.", verification=False)
    result = tree.run()
    assert (result.text, result.run_id, result.completion, result.ok) == ("Saved.", "", "", True)
    assert tree.journal.snapshot() == [] and tree.journal.run_snapshot() == []


def test_a_write_the_root_could_not_record_shows_on_the_whole_tree():
    class NoTaskRuns(MemoryJournal):
        def open_run(self, run_id, *, kind="run", parent_run_id="", principal_id=""):
            if kind == "task":
                raise OSError("full")
            return super().open_run(run_id, kind=kind, parent_run_id=parent_run_id, principal_id=principal_id)

    tree = Tree(use(put()), DONE, journal=NoTaskRuns())
    result = tree.run()
    assert tree.store.puts == [] and result.completion == Completion.FAILED and not result.ok
