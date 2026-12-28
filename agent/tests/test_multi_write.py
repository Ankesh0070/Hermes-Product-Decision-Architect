"""Several writes under one request id (verify.RequestPolicy): the list is on record before the first write is sent, what was
accepted is not sent again, a write nothing says the end of is read back and never sent again, and a list that changed sends
nothing. Offline: a scripted model, the small fake store of test_write_truth and a journal file."""
import collections
import dataclasses
import hashlib
import json
import os
import subprocess
import sys
import threading

import pytest
from helpers import SECRET
from test_tenant_identity import NORTH, NORTH_TOO, SOUTH, TASK, Site, inner, may
from test_write_truth import DONE, READ_BACK, Store, classify, plan, resources

from hermes_agent import (Agent, ExecutionPolicy, Limits, MemoryJournal, Orchestrator, PlannedAgent, PlannedWrite, PlanPolicy,
                          RecursionPolicy, RequestPolicy, Stop, ToolContract, Verdict, VerificationPolicy, WritePolicy,
                          WriteState, composer)
from hermes_agent.effects import ALREADY_DONE
from hermes_agent.journal import (DeclaredWrite, JournalError, NotNow, RequestConflict, child_hash, owner_hash,
                                  write_plan_digest)
from hermes_agent.loop import request_key
from hermes_agent.testing import ScriptedApprover, ScriptedModel, call, say, step_fixed, step_reason, step_tool, use
from hermes_store import FileJournal, JournalCorrupt
from secbase.core import events
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner

S = WriteState


class Killed(BaseException):
    """The process is gone: nothing in the agent catches it."""


class Keyed(Store):
    """`put` behaves per key, and a key in `blind` can not be read back. `seen` looks at each send as it arrives."""

    def __init__(self, blind=(), **how):
        super().__init__()
        self.by_key, self.blind, self.seen = dict(how), set(blind), None

    def put(self, key, text):
        if self.seen is not None:
            self.seen(key, text)
        self.how_put = self.by_key.get(key, "ok")
        return super().put(key, text)

    def get(self, key):
        self.how_get = "crash" if key in self.blind else "ok"
        return super().get(key)


class PlanYes:
    """A plan_approver: answers in order, then keeps the last answer."""

    def __init__(self, *answers):
        self.answers, self.seen = list(answers) or [True], []

    def __call__(self, principal, request):
        self.seen.append(request)
        return self.answers[min(len(self.seen), len(self.answers)) - 1]


def w(id, text=None, key=None, after=()):
    return step_fixed(id, "put", key=key or id, text=text or "text " + id, after=after)


ABC = (w("a"), w("b"), w("c"))
SENT = [("a", "text a"), ("b", "text b"), ("c", "text c")]


class App:
    """One application under a RequestPolicy: one store and one journal file. Every `run` and `resume` is a new agent."""

    limits = Limits(max_steps=40)

    def __init__(self, folder, *, mode="best_effort", store=None, approver=None, plan_approver=None, transactional=False,
                 gate=True, journal=None, permission="write", refused_keys=(), on_declared=None, probes=8, level="enforce"):
        self.path = folder / "journal.json"
        self.journal = journal if journal is not None else FileJournal(self.path)
        self.store = store or Keyed()
        self.mode, self.transactional, self.gate, self.permission = mode, transactional, gate, permission
        self.approver = approver or ScriptedApprover(True)
        self.plan_approver = plan_approver or PlanYes(True)
        self.refused_keys, self.probes, self.level = set(refused_keys), probes, level
        self.on_declared = on_declared or self._keep
        self.kept: tuple = ()
        self.registry = None
        self.model = None
        self.sink = events.MemorySink()
        self.changed: dict = {}                     # what a deployment has since changed about `put` and its contract

    def _keep(self, request_id, writes):
        self.kept = writes

    def restart(self):
        self.journal.close()
        self.journal = FileJournal(self.path)

    def agent(self, *turns, requests=True):
        registry = self.registry = ToolRegistry()
        key = {"key": Param("str", max_len=40)}
        registry.register(Tool("get", "read", key, self.store.get))
        params, handler = {**key, "text": Param("str", max_len=200)}, self.store.put
        if "default" in self.changed:
            params["note"] = Param("str", max_len=20, required=False)

            def handler(key, text, note=self.changed["default"]):
                return self.store.put(key, text)

        for name in ("put", "post"):                                     # two tools that write to one service
            registry.register(Tool(name, self.permission, params, handler))
        security = events.SecurityLog(self.sink)
        runner = ToolRunner(registry, authorize=may, log=security)

        def allowed(principal, arguments, view):
            return Verdict.FAILED if arguments["key"] in self.refused_keys else Verdict.PASSED

        write = WritePolicy(classify, operation=self.changed.get("operation", "update"), rejects_cleanly=True,
                            transactional=self.transactional, receipt=self.changed.get("receipt"))
        contract = ToolContract(resources=self.changed.get("resources", resources), probe=self.changed.get("probe", READ_BACK),
                                describe=lambda a: "note " + a["key"],
                                precheck=allowed if self.refused_keys else None, write=write)
        contracts = {"put": contract, "post": contract}
        policy = VerificationPolicy(
            mode=self.level, require_claims=True, contracts=contracts, journal=self.journal, tenant_key="tenant_id",
            max_probes=self.probes,
            requests=RequestPolicy(self.mode, self.on_declared, self.plan_approver) if requests else None)
        self.model = ScriptedModel([say(turn) if isinstance(turn, str) else turn for turn in turns])
        extra = {} if self.gate else {"policy": PlanPolicy(auto_permissions=frozenset({"read", self.permission}))}
        return PlannedAgent(self.model, runner, approver=self.approver, verification=policy, log=security,
                            execution=ExecutionPolicy(read_only_tools=frozenset({"get"})), limits=self.limits, **extra)

    def run(self, *steps, who=NORTH, rid="req-1", goal="carry out the task", **agent):
        document = json.loads(plan(*steps))
        document["goal"] = goal
        thoughts = ["thought"] * sum(step["kind"] == "reason" for step in steps)      # one model call each
        return self.agent(json.dumps(document), *thoughts, DONE, **agent).run(who, TASK, request_id=rid)

    def resume(self, writes=None, who=NORTH, rid="req-1"):
        return self.agent().resume(who, self.kept if writes is None else writes, request_id=rid)

    def recover(self, who=NORTH, rid="req-1"):
        """`resume` with nothing but the journal: the application kept no list."""
        return self.agent().resume(who, request_id=rid)

    def key(self, who=NORTH, rid="req-1"):
        return request_key(who, rid, self.journal, "tenant_id")

    def declared(self):
        return self.journal.declared(self.key())

    def status(self):
        return self.journal.reservation(self.key())

    def sent_rows(self):
        """The entries that reached the tool, as far as is known, oldest first."""
        return [self.journal.get(r["action_id"]) for r in self.journal.snapshot()
                if r["dispatched_at"] is not None and r["current_state"] != S.REFUSED]

    def prompts(self):
        return len(self.approver.seen) + len(self.plan_approver.seen)


def refused_with(result):
    return [(e.current_state, e.error_class) for e in result.verification.entries]


# ------------------------------------------------------------------------------------------------ several writes, one request
def test_writes_go_in_order_each_asked_for_and_the_list_is_on_record(tmp_path):
    app = App(tmp_path)
    result = app.run(*ABC)
    assert app.store.puts == SENT and result.ok and result.completion == "completed"
    assert [r.step_id for r in app.approver.seen] == ["a", "b", "c"]
    declared = app.declared()
    assert [(x.seq, x.tool_name, x.permission, x.operation, x.after) for x in declared.writes] == [
        (0, "put", "write", "update", ()), (1, "put", "write", "update", ()), (2, "put", "write", "update", ())]
    for request in app.approver.seen:
        assert (request.mode, request.write_plan) == ("best_effort", declared.digest)
        document = json.loads(request.payload_json)
        assert (document["v"], document["write_plan"], document["mode"]) == (2, declared.digest, "best_effort")
    assert app.status().status == "done" and [x[2] for x in app.status().writes] == ["verified"] * 3
    assert [(x.child_write_key, x.tool, x.arguments, x.after) for x in app.kept] == [
        ("a", "put", {"key": "a", "text": "text a"}, ()), ("b", "put", {"key": "b", "text": "text b"}, ()),
        ("c", "put", {"key": "c", "text": "text c"}, ())]


def test_a_write_is_numbered_by_the_call_that_sent_it_not_by_its_place_on_the_list(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(False, True))
    app.run(w("a"), w("b"))                                                 # a is turned down: b is the run's first call
    assert [(r.target, r.call_n) for r in app.sent_rows()] == [("note b", 1)]
    app.approver = ScriptedApprover(True)
    result = app.resume()                                                   # b is told as done, a is this run's call
    assert result.ok
    assert sorted((r.target, r.call_n) for r in app.sent_rows()) == [("note a", 1), ("note b", 1)]


@pytest.mark.parametrize("again", ["run", "resume"])
def test_a_successful_write_is_never_sent_again(tmp_path, again):
    app = App(tmp_path)
    app.run(*ABC)
    asked = app.prompts()
    app.restart()
    result = app.run(*ABC) if again == "run" else app.resume()
    assert app.store.puts == SENT and app.prompts() == asked
    assert result.ok and result.completion == "completed"
    added = app.journal.snapshot()[3:]                  # one line for each write that was done, and nothing that could be sent
    assert [(r["target"], r["current_state"], r["error_class"]) for r in added] == [
        ("note " + key, S.REFUSED, ALREADY_DONE) for key, _text in SENT]
    assert result.text.count("Already done and confirmed earlier") == 3
    assert [status for _id, status in result.outcomes] == ["ok"] * 3


def test_an_accepted_write_nothing_has_read_back_is_not_sent_again_and_its_dependent_waits(tmp_path):
    app = App(tmp_path, store=Keyed(blind={"a"}))
    steps = (w("a"), w("b", after=("a",)), w("c"))
    first = app.run(*steps)
    assert app.store.puts == [SENT[0], SENT[2]] and dict(first.outcomes) == {"a": "not_confirmed", "b": "skipped", "c": "ok"}
    before = len(app.journal.snapshot())
    again = app.resume()
    assert app.store.puts == [SENT[0], SENT[2]] and dict(again.outcomes) == {"a": "not_confirmed", "b": "skipped", "c": "ok"}
    added = app.journal.snapshot()[before:]             # nothing new is put on record for the write that was accepted
    assert sorted(r["target"] for r in added) == ["note b", "note c"]
    assert not again.ok and app.status().status == "ended_incomplete"


def test_a_write_waits_for_a_write_it_depends_on_through_another_step(tmp_path):
    app = App(tmp_path)
    app.run(w("a"), step_reason("think", after=("a",)), w("b", after=("think",)))
    assert [x.after for x in app.declared().writes] == [(), (0,)]
    assert [x.after for x in app.kept] == [(), ("a",)]
    assert [status for _id, status in app.resume().outcomes] == ["ok", "ok"]


def test_report_mode_holds_the_same_sends(tmp_path):
    app = App(tmp_path, level="report", store=Keyed(b="ack_lost", blind={"b"}))
    app.run(*ABC)
    assert app.store.puts == SENT
    app.store.blind.clear()
    result = app.resume()
    assert app.store.puts == SENT and result.ok and app.status().status == "done"
    assert app.run(w("a", text="other"), w("b"), w("c")).detail == "request_conflict" and app.store.puts == SENT


# ------------------------------------------------------------------------------------------------ the journal comes first
class Faulty(FileJournal):
    """One save fails (`fail`), or the process dies at one save, before it (`after` False) or after it."""

    fail = die = None
    after = False
    saves = 0

    def _commit(self, rows, runs, releases=None, requests=None):
        self.saves += 1
        if self.die is not None and (self.saves > self.die or (self.saves == self.die and not self.after)):
            raise Killed()
        if self.saves == self.fail:
            raise OSError("disk full")
        super()._commit(rows, runs, releases, requests)
        if self.die is not None and self.saves == self.die:
            raise Killed()


def on_record_before_it_is_sent(app):
    """Each send that arrives is looked up in the file. Returns (the keys looked at, those not on record there): the runner
    would swallow an assertion made inside the tool."""
    seen, missing = [], []

    def look(key, _text):
        body = json.loads(app.path.read_text(encoding="utf-8"))["body"]
        listed = [x for x in body.get("requests", []) for _write in x["writes"]]
        marked = any(r["target"] == "note " + key and r["current_state"] == "dispatched" and r["dispatched_at"]
                     for r in body["actions"])
        seen.append(key)
        if not (listed and marked):
            missing.append(key)
    app.store.seen = look
    return seen, missing


def saves_of_a_clean_run(tmp_path):
    folder = tmp_path / "clean"
    folder.mkdir()
    app = App(folder, journal=Faulty(folder / "journal.json"))
    assert app.run(*ABC).ok
    return app.journal.saves


def test_whatever_save_fails_no_write_is_sent_that_is_not_on_record_and_none_twice(tmp_path):
    total = saves_of_a_clean_run(tmp_path)
    for failing in range(1, total + 1):
        folder = tmp_path / str(failing)
        folder.mkdir()
        journal = Faulty(folder / "journal.json")
        journal.fail = failing
        app = App(folder, journal=journal)
        seen, missing = on_record_before_it_is_sent(app)
        app.run(*ABC)
        app.run(*ABC)
        counts = collections.Counter(key for key, _text in app.store.puts)
        assert all(n == 1 for n in counts.values()), (failing, app.store.puts)
        assert missing == [] and len(seen) == len(app.store.puts), (failing, seen, missing)
        app.journal.close()


@pytest.mark.parametrize("after", [False, True])
def test_the_process_dying_at_any_save_sends_nothing_twice(tmp_path, after):
    total = saves_of_a_clean_run(tmp_path)
    finished = 0
    for at in range(1, total + 1):
        folder = tmp_path / str(at)
        folder.mkdir()
        journal = Faulty(folder / "journal.json")
        journal.die, journal.after = at, after
        app = App(folder, journal=journal)
        seen, missing = on_record_before_it_is_sent(app)
        with pytest.raises(Killed):
            app.run(*ABC)
        app.restart()
        recovered = app.resume() if app.kept else app.run(*ABC)
        app.restart()
        app.resume(app.kept or None)
        counts = collections.Counter(key for key, _text in app.store.puts)
        assert all(n == 1 for n in counts.values()), (at, after, app.store.puts)
        assert missing == [] and len(seen) == len(app.store.puts), (at, after, seen, missing)
        finished += recovered.ok
        app.journal.close()
    assert finished                                    # and it is not only stopping: most deaths are recovered from


def test_a_death_between_two_writes_is_resumed_and_each_goes_once(tmp_path):
    def dies_at_the_second(principal, request):
        if request.step_id == "b":
            raise Killed()
        return True

    app = App(tmp_path, approver=dies_at_the_second)
    with pytest.raises(Killed):
        app.run(*ABC)
    assert app.store.puts == SENT[:1]
    app.restart()
    app.approver = ScriptedApprover(True)
    result = app.resume()
    assert app.store.puts == SENT and result.ok and [r.step_id for r in app.approver.seen] == ["b", "c"]


class NoList(FileJournal):
    def _commit(self, rows, runs, releases=None, requests=None):
        if requests is not None:
            raise OSError("disk full")
        super()._commit(rows, runs, releases, requests)


class NoAnswer(FileJournal):
    def answered(self, action_id, approval_state):
        raise OSError("disk full")


class NoDispatch(FileJournal):
    def dispatch(self, action_id, **kwargs):
        raise OSError("disk full")


@pytest.mark.parametrize("journal", [NoList, NoAnswer, NoDispatch])
@pytest.mark.parametrize("mode", ["best_effort", "approve_all_first"])
def test_a_save_that_fails_before_the_call_means_no_call(tmp_path, journal, mode):
    app = App(tmp_path, journal=journal(tmp_path / "journal.json"), mode=mode)
    result = app.run(*ABC)
    assert app.store.puts == [] and not result.ok
    if journal is NoList:
        assert app.prompts() == 0 and result.detail == "journal" and app.declared() is None


class NoOutcome(FileJournal):
    broken = True

    def settle(self, action_id, state, **what):
        if self.broken and state != S.REFUSED:
            raise OSError("disk full")
        return super().settle(action_id, state, **what)


@pytest.mark.parametrize("lands", [True, False])
def test_an_outcome_that_is_not_saved_leaves_the_write_to_be_read_back_not_sent(tmp_path, lands):
    journal = NoOutcome(tmp_path / "journal.json")
    app = App(tmp_path, journal=journal, store=Keyed(a="ok" if lands else "silent"))
    first = app.run(*ABC)
    assert first.completion == "unknown" and app.store.puts == SENT       # c and b are other resources: today's rule
    assert app.status().status == "blocked"
    journal.broken = False
    again = app.resume()
    assert app.store.puts == SENT
    assert again.ok is lands and app.status().status == ("done" if lands else "blocked")


def test_the_journal_has_to_outlast_the_process_and_only_a_planned_run_takes_the_policy(tmp_path):
    requests = RequestPolicy()
    with pytest.raises(ValueError, match="outlasts"):
        VerificationPolicy(journal=MemoryJournal(), requests=requests)
    with pytest.raises(ValueError, match="outlasts"):
        VerificationPolicy(requests=requests)
    with pytest.raises(ValueError, match="RequestPolicy"):
        VerificationPolicy(journal=FileJournal(tmp_path / "x.json"), requests="best_effort")
    with FileJournal(tmp_path / "j.json") as journal:
        policy = VerificationPolicy(journal=journal, requests=requests)
        registry = ToolRegistry()
        registry.register(Tool("get", "read", {}, lambda: ""))
        runner = ToolRunner(registry, authorize=may)
        model = ScriptedModel([])
        with pytest.raises(ValueError, match="PlannedAgent"):
            Agent(model, runner, verification=policy, execution=ExecutionPolicy(read_only_tools=frozenset({"get"})))
        with pytest.raises(ValueError, match="orchestrator"):
            Orchestrator(model, runner, policy=RecursionPolicy(), verification=policy,
                         execution=ExecutionPolicy(read_only_tools=frozenset({"get"})))


@pytest.mark.parametrize("given", [dict(mode="all"), dict(mode="approve_all_first"), dict(on_declared="save")])
def test_a_request_policy_that_can_not_be_followed_is_refused(given):
    with pytest.raises(ValueError):
        RequestPolicy(**given)


def test_a_write_policy_says_transactional_with_a_bool():
    with pytest.raises(ValueError):
        WritePolicy(classify, transactional="yes")


def test_the_file_keeps_the_list_and_refuses_one_that_was_edited(tmp_path):
    app = App(tmp_path)
    app.run(w("a"), w("b", after=("a",)))
    before = app.declared()
    assert json.loads(app.path.read_text(encoding="utf-8"))["version"] == 5
    app.restart()
    assert app.declared() == before
    app.journal.close()
    document = json.loads(app.path.read_text(encoding="utf-8"))
    document["body"]["requests"][0]["writes"][1]["after"] = []                # b no longer waits for a
    document["sha256"] = hashlib.sha256(json.dumps(document["body"], sort_keys=True,
                                                   separators=(",", ":")).encode("ascii")).hexdigest()
    app.path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(JournalCorrupt, match="digest"):
        FileJournal(app.path)


def test_a_file_that_holds_a_list_says_so_in_its_version(tmp_path):
    app = App(tmp_path)
    app.run(w("a"))
    app.journal.close()
    document = json.loads(app.path.read_text(encoding="utf-8"))
    for version in (3, 4):
        app.path.write_text(json.dumps({**document, "version": version}), encoding="utf-8")
        with pytest.raises(JournalCorrupt, match="version"):
            FileJournal(app.path)


# ------------------------------------------------------------------------------------------------ what an approval is bound to
def digest_of(tmp_path, name, *steps, **options):
    folder = tmp_path / name
    folder.mkdir()
    who = options.pop("who", NORTH)
    rid = options.pop("rid", "req-1")
    goal = options.pop("goal", "carry out the task")
    mode = options.get("mode", "best_effort")
    options["plan_approver" if mode == "approve_all_first" else "approver"] = (
        PlanYes(False) if mode == "approve_all_first" else ScriptedApprover(False))
    app = App(folder, **options)
    app.run(*steps, who=who, rid=rid, goal=goal)
    assert app.store.puts == []
    request = (app.plan_approver if mode == "approve_all_first" else app.approver).seen[0]
    app.journal.close()
    return request.write_plan


def test_the_digest_changes_with_everything_the_list_is(tmp_path):
    base = (w("a"), w("b"))
    digests = [digest_of(tmp_path, "base", *base),
               digest_of(tmp_path, "argument", w("a"), w("b", text="other")),
               digest_of(tmp_path, "order", w("b"), w("a")),
               digest_of(tmp_path, "dependency", w("a"), w("b", after=("a",))),
               digest_of(tmp_path, "key", w("a"), step_fixed("z", "put", key="b", text="text b")),
               digest_of(tmp_path, "mode", *base, mode="approve_all_first"),
               digest_of(tmp_path, "permission", *base, permission="release"),
               digest_of(tmp_path, "holder", *base, who=NORTH_TOO),
               digest_of(tmp_path, "request", *base, rid="req-2")]
    assert len(set(digests)) == len(digests) and all(digests)


def test_titles_and_the_goal_are_not_part_of_the_list(tmp_path):
    plain = digest_of(tmp_path, "one", w("a"))
    retold = digest_of(tmp_path, "two", step_fixed("a", "put", title="save it", key="a", text="text a"), goal="another goal")
    assert plain == retold


def test_best_effort_stops_the_write_that_is_denied_and_what_waits_for_it(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(True, False, True))
    result = app.run(w("a"), w("b"), w("c"), w("d", after=("b",)))
    assert app.store.puts == [SENT[0], SENT[2]]
    assert dict(result.outcomes) == {"a": "ok", "b": "not_approved", "c": "ok", "d": "skipped"}
    assert app.status().status == "resumable"
    app.approver = ScriptedApprover(True)
    again = app.resume()
    assert again.ok and app.store.puts[2:] == [SENT[1], ("d", "text d")]
    assert [r.step_id for r in app.approver.seen] == ["b", "d"]          # asked again: the earlier no is not an answer now


@pytest.mark.parametrize("gate", [True, False])
def test_approve_all_first_asks_once_for_the_whole_list_and_a_no_sends_nothing(tmp_path, gate):
    app = App(tmp_path, mode="approve_all_first", plan_approver=PlanYes(False), gate=gate)
    result = app.run(*ABC)
    assert app.store.puts == [] and app.approver.seen == []
    request, = app.plan_approver.seen
    assert [r.step_id for r in request.writes] == ["a", "b", "c"] and request.write_plan == app.declared().digest
    assert (request.done, request.closed) == ((), ())
    assert [status for _id, status in result.outcomes] == ["not_approved"] * 3
    assert refused_with(result) == [(S.REFUSED, "denied")] * 3 and app.status().status == "resumable"


@pytest.mark.parametrize("gate", [True, False])
def test_approve_all_first_with_a_yes_sends_every_write_and_asks_nothing_more(tmp_path, gate):
    waiting = []

    def yes(principal, request):
        waiting.extend(r["approval_state"] for r in app.journal.snapshot())
        app.plan_asked += 1
        return True

    app = App(tmp_path, mode="approve_all_first", plan_approver=yes, gate=gate)
    app.plan_asked = 0
    result = app.run(*ABC)
    assert waiting == ["pending_approval"] * 3
    assert result.ok and app.store.puts == SENT and app.approver.seen == [] and app.plan_asked == 1
    assert [r.approval_state for r in app.sent_rows()] == ["approved"] * 3


def test_approve_all_first_is_not_a_yes_for_anything_but_true(tmp_path):
    app = App(tmp_path, mode="approve_all_first", plan_approver=PlanYes("yes"))
    app.run(*ABC)
    assert app.store.puts == []


@pytest.mark.parametrize("how", ["lost_before", "rejects", "partial"])
def test_approve_all_first_stops_at_the_first_write_that_is_not_accepted(tmp_path, how):
    app = App(tmp_path, mode="approve_all_first", store=Keyed(b=how))
    result = app.run(*ABC)
    assert app.store.puts == SENT[:2] and not result.ok
    assert (S.REFUSED, "request_halted") in refused_with(result)


@pytest.mark.parametrize("how", ["lost_before", "rejects"])
def test_best_effort_goes_on_to_a_write_that_shares_nothing_with_the_failed_one(tmp_path, how):
    app = App(tmp_path, store=Keyed(b=how))
    app.run(*ABC)
    assert app.store.puts == SENT


def test_approve_all_first_resumed_asks_again_for_what_is_left(tmp_path):
    app = App(tmp_path, mode="approve_all_first", store=Keyed(b="rejects"))
    app.run(*ABC)
    result = app.resume()
    assert app.store.puts == SENT and len(app.plan_approver.seen) == 2
    second = app.plan_approver.seen[1]
    assert ([r.step_id for r in second.writes], second.done, second.closed) == (["c"], ("a",), ("b",))
    assert dict(result.outcomes) == {"a": "ok", "b": "call_failed", "c": "ok"} and not result.ok


def test_approve_all_first_does_not_ask_about_a_write_that_can_not_go(tmp_path):
    app = App(tmp_path, mode="approve_all_first", refused_keys={"b"})
    result = app.run(*ABC)
    assert app.store.puts == [SENT[0], SENT[2]] and app.prompts() == 1 and not result.ok
    assert [r.step_id for r in app.plan_approver.seen[0].writes] == ["a", "c"]
    assert (S.REFUSED, "precheck") in refused_with(result)


@pytest.mark.parametrize("when", ["asked", "after_the_first"])
def test_approve_all_first_a_tool_replaced_stops_what_has_not_gone(tmp_path, when):
    app = App(tmp_path, mode="approve_all_first")

    def replace():
        app.registry._tools["put"] = dataclasses.replace(app.registry._tools["put"])

    if when == "asked":
        app.plan_approver = lambda principal, request: replace() or True
    else:
        app.store.seen = lambda key, _text: replace() if key == "a" else None
    result = app.run(*ABC)
    assert app.store.puts == ([] if when == "asked" else SENT[:1]) and not result.ok
    assert (S.REFUSED, "stale") in refused_with(result)
    if when == "asked":
        assert refused_with(result) == [(S.REFUSED, "stale")] * 3


def test_approve_all_first_holds_a_write_that_runs_unasked_to_what_a_person_can_read(tmp_path):
    app = App(tmp_path, mode="approve_all_first", gate=False)
    result = app.run(w("a", text="caf\u00e9"))
    assert (result.stop, result.detail) == (Stop.PLAN_REJECTED, "non_ascii_text")
    assert app.store.puts == [] and app.prompts() == 0


def test_a_tool_that_is_no_longer_transactional_is_not_resumed_in_atomic_mode(tmp_path):
    app = App(tmp_path, mode="atomic", transactional=True, approver=ScriptedApprover(False))
    app.run(w("a"))
    app.transactional, app.approver = False, ScriptedApprover(True)
    result = app.resume()
    assert (result.stop, result.detail) == (Stop.PLAN_REJECTED, "atomic_unsupported")
    assert app.store.puts == [] and app.prompts() == 0


def test_an_accepted_write_that_is_not_read_back_does_not_hold_up_the_others(tmp_path):
    app = App(tmp_path, store=Keyed(blind={"a"}), approver=ScriptedApprover(True, False))
    app.run(w("a"), w("b"))
    app.approver = ScriptedApprover(True)
    result = app.resume()
    assert app.store.puts == SENT[:2] and dict(result.outcomes) == {"a": "not_confirmed", "b": "ok"}


def test_an_application_that_can_not_keep_the_list_has_nothing_asked_or_sent(tmp_path):
    def broken(request_id, writes):
        raise OSError("no room")

    app = App(tmp_path, on_declared=broken)
    result = app.run(*ABC)
    assert (result.stop, result.detail) == (Stop.REFUSED, "not_saved") and app.store.puts == [] and app.prompts() == 0
    assert refused_with(result) == [(S.REFUSED, "not_saved")] * 3


# ------------------------------------------------------------------------------------------------ a list that changed
CHANGED = {
    "argument": (w("a"), w("b", text="text B"), w("c")),
    "tool": (w("a"), step_fixed("b", "post", key="b", text="text b"), w("c")),
    "target": (w("a"), w("b", key="elsewhere"), w("c")),
    "key_for_another": (w("a"), w("z", key="b", text="text b"), w("c")),
    "new_key_new_payload": (w("a"), w("b"), w("c"), w("d")),
}
RESHAPED = {"subset": (w("a"), w("b")), "order": (w("b"), w("a"), w("c")),
            "dependency": (w("a"), w("b", after=("a",)), w("c"))}


@pytest.mark.parametrize("name,steps,word", [(n, s, "request_conflict") for n, s in CHANGED.items()]
                         + [(n, s, "plan_changed") for n, s in RESHAPED.items()])
def test_a_changed_list_sends_nothing_and_asks_nobody(tmp_path, name, steps, word):
    app = App(tmp_path, approver=ScriptedApprover(False))
    app.run(*ABC)
    declared, rows = app.declared(), app.journal.snapshot()
    app.approver = ScriptedApprover(True)
    result = app.run(*steps)
    assert (result.stop, result.detail) == (Stop.REFUSED, word) and app.store.puts == [] and app.prompts() == 0
    assert app.declared() == declared
    assert app.journal.snapshot()[:len(rows)] == rows                     # nothing on record was changed
    assert all(r["current_state"] == S.REFUSED and r["dispatched_at"] is None for r in app.journal.snapshot()[len(rows):])
    app.restart()                                                         # and the same after a restart
    again = app.run(*steps)
    assert again.detail == word and app.store.puts == [] and app.prompts() == 0
    assert app.resume().ok and app.store.puts == SENT                     # the list on record still goes


def test_a_changed_mode_is_a_changed_list(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(False))
    app.run(*ABC)
    app.mode, app.approver = "approve_all_first", ScriptedApprover(True)
    result = app.run(*ABC)
    assert result.detail == "plan_changed" and app.store.puts == [] and app.prompts() == 0


@pytest.mark.parametrize("state", ["verified", "unknown", "not_sent"])
def test_a_key_is_never_taken_over_by_another_payload(tmp_path, state):
    app = App(tmp_path, store=Keyed(blind={"a"} if state == "unknown" else (), a="ack_lost" if state == "unknown" else "ok"),
              approver=ScriptedApprover(state != "not_sent"))
    app.run(w("a"))
    def stands():                       # what a run says about an entry is noted on it: that is not the entry's state
        return [dataclasses.replace(r, user_visible_claim="") for r in app.sent_rows()]

    before, sent, declared = app.store.puts[:], stands(), app.declared()
    result = app.run(w("a", text="something else"))
    assert result.detail == "request_conflict" and app.store.puts == before
    assert stands() == sent and app.declared() == declared


def test_two_keys_with_one_payload_are_refused_before_anybody_is_asked(tmp_path):
    app = App(tmp_path)
    result = app.run(w("a"), w("b", key="a", text="text a"))
    assert result.detail == "request_conflict" and app.store.puts == [] and app.prompts() == 0 and app.declared() is None


def test_an_id_already_used_without_a_list_takes_none(tmp_path):
    app = App(tmp_path)
    app.run(w("a"), requests=False)
    result = app.run(w("a"), w("b"))
    assert result.detail == "request_conflict" and app.store.puts == SENT[:1]


def test_a_run_without_the_policy_sends_nothing_under_a_declared_request(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(False))
    app.run(*ABC)
    app.approver = ScriptedApprover(True)
    result = app.run(*ABC, requests=False)
    assert app.store.puts == [] and refused_with(result) == [(S.REFUSED, "plan_changed")] * 3


class Files:
    """A write with a path, a number and an optional argument, to tell one call from two spellings of it."""

    def __init__(self, tmp_path):
        self.sent, self.root = [], tmp_path / "root"
        self.root.mkdir()
        self.journal = FileJournal(tmp_path / "files.json")
        self.kept = ()

    def agent(self, *turns):
        registry = ToolRegistry()

        def keep(path, amount, note=""):
            self.sent.append((path.name, amount, note))
            return "saved ref-%d" % len(self.sent)

        registry.register(Tool("keep", "write", {"path": Param("path", root=str(self.root)),
                                                 "amount": Param("float", minimum=0, maximum=100),
                                                 "note": Param("str", max_len=40, required=False)}, keep))
        write = WritePolicy(lambda a, reply: "success", receipt=lambda a, reply, action_id: reply.split()[1])
        policy = VerificationPolicy(journal=self.journal, tenant_key="tenant_id", contracts={"keep": ToolContract(write=write)},
                                    requests=RequestPolicy(on_declared=lambda rid, writes: setattr(self, "kept", writes)))
        return PlannedAgent(ScriptedModel([say(t) for t in turns]), ToolRunner(registry, authorize=may), verification=policy,
                            policy=PlanPolicy(auto_permissions=frozenset({"write"})))


def one_write(**arguments):
    return (PlannedWrite("a", "keep", arguments),)


@pytest.mark.parametrize("arguments,same", [
    (dict(path="a.txt", amount=5), True), (dict(path="./a.txt", amount=5.0), True),
    (dict(path="a.txt", amount=5.0, note=""), True), (dict(path="a.txt", amount=5.5), False),
    (dict(path="A.txt", amount=5), False), (dict(path="a.txt", amount=5, note=" "), False),
    (dict(path="b.txt", amount=5), False)])
def test_two_spellings_of_one_call_are_one_write_and_anything_else_is_a_conflict(tmp_path, arguments, same):
    app = Files(tmp_path)
    app.agent(plan(step_fixed("a", "keep", path="a.txt", amount=5)), "done").run(NORTH, TASK, request_id="r")
    assert app.sent == [("a.txt", 5.0, "")]
    result = app.agent().resume(NORTH, one_write(**arguments), request_id="r")
    assert app.sent == [("a.txt", 5.0, "")]
    assert (result.detail != "request_conflict") is same


# ------------------------------------------------------------------------------------------------ a write nothing says the end of
def test_an_unknown_write_the_read_back_confirms_lets_the_request_go_on(tmp_path):
    app = App(tmp_path, store=Keyed(b="ack_lost", blind={"b"}))
    steps = (w("a"), w("b"), w("c", after=("b",)))
    first = app.run(*steps)
    assert app.store.puts == SENT[:2] and first.completion == "unknown" and app.status().status == "blocked"
    app.restart()
    app.store.blind.clear()
    result = app.resume()
    assert app.store.puts == SENT and result.ok and app.status().status == "done"
    assert [r.step_id for r in app.approver.seen] == ["a", "b", "c"]


@pytest.mark.parametrize("how", ["lost_before", "silent", "error_text"])
def test_an_unknown_write_the_read_back_does_not_find_stops_every_other_write(tmp_path, how):
    app = App(tmp_path, store=Keyed(b=how), approver=ScriptedApprover(True, True, False, True))
    app.run(*ABC, w("d"))
    assert [key for key, _text in app.store.puts] == ["a", "b", "d"]          # c denied; d is another resource
    app.approver = ScriptedApprover(True)
    result = app.resume()
    assert [key for key, _text in app.store.puts] == ["a", "b", "d"] and app.approver.seen == []
    assert (S.REFUSED, "request_unsettled") in refused_with(result) and app.status().status == "blocked"
    assert [r.current_state for r in app.sent_rows()][1] == S.RECONCILIATION_REQUIRED      # never written as failed


@pytest.mark.parametrize("found", [S.FAILED, S.VERIFIED])
def test_once_a_person_has_looked_the_rest_goes_and_the_unknown_one_still_does_not(tmp_path, found):
    app = App(tmp_path, store=Keyed(b="lost_before"), approver=ScriptedApprover(True, True, False, False))
    app.run(*ABC, w("d", after=("b",)))
    app.journal.reconcile(app.sent_rows()[1].action_id, found, by="ops")
    app.approver = ScriptedApprover(True)
    result = app.resume()
    keys = [key for key, _text in app.store.puts]
    assert keys == (["a", "b", "c", "d"] if found == S.VERIFIED else ["a", "b", "c"])
    assert result.ok is (found == S.VERIFIED)
    assert app.status().status == ("done" if found == S.VERIFIED else "ended_incomplete")


def reworded_in_the_same_run(site, second):
    agent = site.agent()
    agent.model = ScriptedModel([use(call("put", key="a", text="hello")), use(call("put", **second)), say(DONE), say(DONE)])
    inner(agent.run(NORTH, TASK, request_id="req-1"))
    site.store.how_put, site.store.how_get = "ok", "ok"


@pytest.mark.parametrize("second", [dict(key="a", text="hello!"), dict(key="b", text="more")])
@pytest.mark.parametrize("kind", ["plain", "tree"])
def test_without_the_policy_a_retry_sends_no_other_write_beside_an_unknown_one(kind, second):
    site = Site(kind, store=Store(put="ack_lost", get="crash"))
    reworded_in_the_same_run(site, second)
    agent = site.agent()
    agent.model = ScriptedModel([use(call("put", **second)), say(DONE), say(DONE)])
    retry = inner(agent.run(NORTH, TASK, request_id="req-1"))
    assert site.store.puts == [("a", "hello")]
    assert [e.error_class for e in retry.verification.entries] == ["request_unsettled"]


def test_a_planned_retry_asks_nobody_about_a_write_beside_an_unknown_one():
    site = Site("plain", store=Store(put="ack_lost", get="crash"))
    reworded_in_the_same_run(site, dict(key="a", text="hello!"))
    site.kind = "planned"
    retry = site.run(text="hello!")
    assert site.store.puts == [("a", "hello")] and site.approver.seen == []
    assert [e.error_class for e in retry.verification.entries] == ["request_unsettled"]


# ------------------------------------------------------------------------------------------------ atomic
@pytest.mark.parametrize("steps,transactional", [((w("a"),), False), ((w("a"), w("b")), True)])
def test_atomic_takes_one_write_of_a_transactional_tool_and_says_so_before_anybody_is_asked(tmp_path, steps, transactional):
    app = App(tmp_path, mode="atomic", transactional=transactional)
    result = app.run(*steps)
    assert (result.stop, result.detail) == (Stop.PLAN_REJECTED, "atomic_unsupported")
    assert app.store.puts == [] and app.prompts() == 0 and len(app.model.seen) == 1 and app.declared() is None


def test_atomic_sends_its_one_write(tmp_path):
    app = App(tmp_path, mode="atomic", transactional=True)
    assert app.run(w("a")).ok and app.store.puts == SENT[:1]


@pytest.mark.parametrize("mode", ["atomic", "best_effort"])
def test_atomic_leaves_a_partial_write_to_a_person(tmp_path, mode):
    app = App(tmp_path, mode=mode, transactional=True, store=Keyed(a="partial"))
    app.run(w("a"))
    app.store.data["a"] = "text a"                                   # a read-back would now find it
    result = app.resume()
    assert app.store.puts == SENT[:1]
    assert result.ok is (mode == "best_effort")
    assert app.status().status == ("done" if mode == "best_effort" else "blocked")


def test_atomic_reads_an_unknown_write_back(tmp_path):
    app = App(tmp_path, mode="atomic", transactional=True, store=Keyed(a="ack_lost", blind={"a"}))
    app.run(w("a"))
    app.store.blind.clear()
    assert app.resume().ok and app.store.puts == SENT[:1]


@pytest.mark.parametrize("mode", ["best_effort", "approve_all_first", "atomic"])
@pytest.mark.parametrize("gate,code", [(True, "needs_fixed_call"), (False, "undeclared_write")])
def test_a_write_the_list_would_not_hold_is_not_an_accepted_plan(tmp_path, mode, gate, code):
    app = App(tmp_path, mode=mode, transactional=True, gate=gate)
    bad = plan(step_tool("s", "put"))
    result = app.agent(bad, bad, bad).run(NORTH, TASK, request_id="req-1")
    assert (result.stop, result.detail) == (Stop.PLAN_REJECTED, code)
    assert app.store.puts == [] and app.prompts() == 0


def test_a_write_that_runs_unasked_is_still_to_be_a_literal_call(tmp_path):
    app = App(tmp_path, gate=False)
    bad = plan(step_tool("s", "put"))
    result = app.agent(bad, bad, bad).run(NORTH, TASK, request_id="req-1")
    assert result.detail == "undeclared_write" and app.store.puts == []
    assert '"use":"fixed_call"' in app.model.seen[0][1][0].content.replace(" ", "")


def test_writes_need_a_request_id_and_a_plan_without_them_does_not(tmp_path):
    app = App(tmp_path)
    result = app.run(*ABC, rid="")
    assert (result.stop, result.detail) == (Stop.REFUSED, "request_id_required")
    assert app.store.puts == [] and app.prompts() == 0
    assert refused_with(result) == [(S.REFUSED, "request_id_required")] * 3
    assert app.run(step_reason("think"), rid="").stop == Stop.DONE


# ------------------------------------------------------------------------------------------------ one run at a time
def test_while_a_run_sends_no_other_run_works_on_the_request(tmp_path):
    app = App(tmp_path)
    during = []

    def look(key, _text):
        if key != "a":
            return
        app.store.seen = None
        status = app.status().status
        with pytest.raises(JournalError, match="working on this request"):
            app.journal.reconcile(app.sent_rows()[0].action_id, S.FAILED, by="ops")
        other = []
        thread = threading.Thread(target=lambda: other.append(app.resume()))     # another thread: no lock is held here
        thread.start()
        thread.join(timeout=30)
        planning = threading.Thread(target=lambda: other.append(app.run(*ABC)))
        planning.start()
        planning.join(timeout=30)
        assert other[1].detail == "request_busy" and app.model.seen == []           # not even asked for a plan
        during.append((status, other[0].stop, other[0].detail, other[0].ok, other[0].text))

    app.store.seen = look
    result = app.run(*ABC)
    assert result.ok and app.store.puts == SENT
    (status, stop, detail, ok, text), = during
    assert (status, stop, detail, ok) == ("in_progress", Stop.REFUSED, "request_busy", False)
    assert "another run is working on this request" in text
    assert app.resume().ok                                                    # and it is free once the run is over


def test_a_run_turned_away_as_busy_before_anything_is_on_record_is_no_success(tmp_path):
    app = App(tmp_path)
    app.journal.open_run("other", principal_id="u1", request_key=app.key(), owner_key=owner_hash("u1"))
    assert app.journal.lease(app.key(), "other", owner_key=owner_hash("u1")) == ""       # another run is still planning
    result = app.run(*ABC)
    assert (result.stop, result.detail) == (Stop.REFUSED, "request_busy") and app.model.seen == []
    assert not result.ok and result.completion not in ("completed", "no_write")
    assert "another run is working on this request" in result.text and app.store.puts == []


def test_eight_runs_resuming_at_once_send_each_write_once(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(False))
    app.run(*ABC)
    app.approver = lambda principal, request: True
    gate, results = threading.Barrier(8), []

    def go():
        gate.wait()
        results.append(app.resume())

    threads = [threading.Thread(target=go) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    assert sorted(app.store.puts) == SENT and len(results) == 8
    assert {r.detail for r in results} <= {"", "request_busy"} and any(r.ok for r in results)


def test_two_runs_with_one_key_and_two_payloads_send_one_of_them(tmp_path):
    app = App(tmp_path, approver=lambda principal, request: True)
    gate, results = threading.Barrier(2), {}

    def go(text):
        gate.wait()
        while True:
            result = app.run(w("a", text=text))
            if result.detail != "request_busy":
                results[text] = result
                return

    threads = [threading.Thread(target=go, args=(text,)) for text in ("one", "two")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=60)
    (key, sent), = app.store.puts
    loser = "two" if sent == "one" else "one"
    assert results[sent].ok and results[loser].detail == "request_conflict"


def test_an_error_in_a_run_frees_the_request(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(True))

    def dies(key, _text):
        app.store.seen = None
        raise Killed()

    app.store.seen = dies
    with pytest.raises(Killed):
        app.run(*ABC)
    result = app.resume()                               # same process, same journal: the lease went with the run
    assert result.detail != "request_busy" and [k for k, _t in app.store.puts].count("a") <= 1


def test_another_tenant_and_another_user_get_nothing(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(False))
    app.run(*ABC)
    app.approver = ScriptedApprover(True)
    south = app.resume(who=SOUTH)
    assert (south.stop, south.detail) == (Stop.REFUSED, "tenant_identity_conflict")
    other = app.resume(who=NORTH_TOO)                                 # asked nothing of its own, and is shown nothing
    assert other.detail == "request_conflict" and "note" not in other.text and "text a" not in other.text
    assert app.run(*ABC, who=NORTH_TOO).detail == "request_conflict"
    assert app.store.puts == [] and app.prompts() == 0
    assert app.resume().ok


# ------------------------------------------------------------------------------------------------ resume takes only the list
def test_resume_takes_the_whole_list_as_it_is_and_nothing_else(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(False))
    app.run(w("a"), w("b"), w("c", after=("a",)))
    a, b, c = app.kept
    app.approver = ScriptedApprover(True)
    for writes in ((b, a, c), (a, b), (a, b, dataclasses.replace(c, after=())), (c, a, b)):
        result = app.resume(writes)
        assert result.detail == "plan_changed" and app.store.puts == [], writes
    for writes, code in (((a, b, dataclasses.replace(c, after=("nobody",))), "unknown_dependency"),
                         ((a, a), "duplicate_id"), ((dataclasses.replace(a, child_write_key="A B"),), "bad_id"),
                         ((PlannedWrite("a", "get", {"key": "a"}),), "not_a_write"),
                         ((PlannedWrite("a", "nothing", {}),), "unknown_tool")):
        result = app.resume(writes)
        assert (result.stop, result.detail) == (Stop.PLAN_REJECTED, code) and app.store.puts == []
    assert app.prompts() == 0 and app.model.seen == []
    for wrong in ((), ({"child_write_key": "a"},)):
        with pytest.raises(ValueError):
            app.resume(wrong)
    with pytest.raises(ValueError):
        app.resume(app.kept, rid="")
    with pytest.raises(ValueError):
        app.agent(requests=False).resume(NORTH, app.kept, request_id="req-1")
    unknown = app.resume(rid="never-used")
    assert (unknown.stop, unknown.detail) == (Stop.REFUSED, "unknown_request")
    assert app.resume().ok and len(app.store.puts) == 3


def test_a_released_request_takes_a_new_list(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(False))
    app.run(*ABC)
    held = app.status()
    app.journal.release(app.key(), request_id="req-1", generation=held.generation, reason="user_cancelled", by="u1")
    assert app.declared() is None and app.resume().detail == "unknown_request"
    app.approver = ScriptedApprover(True)
    assert app.run(w("a", text="another thing")).ok and app.store.puts == [("a", "another thing")]
    declared = app.declared()
    app.restart()                                       # the file holds the old list too, and the new one counts
    assert app.declared() == declared and declared.generation == 1 and len(declared.writes) == 1


# ------------------------------------------------------------------------------------------------ the journal's own guards
def declared_at_the_journal(tmp_path):
    """A request of two writes, b waiting for a, declared by a run that holds it."""
    journal = FileJournal(tmp_path / "j.json")
    journal.open_run("run-1", principal_id="u1", request_key="k.t", owner_key="me")
    assert journal.lease("k.t", "run-1", owner_key="me") == ""
    writes = tuple({"child_write_key": name, "intent_key": "i-" + name, "payload_key": "p-" + name, "tool_name": "put",
                    "operation": "update", "permission": "write", "target": "note " + name, "after": after,
                    "resources": ("note:" + name,), "arguments": '{"key":"%s"}' % name, "needs_step": False,
                    "call_n": n, "approval_state": "not_required"}
                   for n, (name, after) in enumerate((("a", ()), ("b", (0,))), 1))
    record, made = journal.declare(run_id="run-1", request_key="k.t", principal_id="u1", owner_key="me", mode="best_effort",
                                   writes=writes)
    return journal, record, made, writes


def test_the_digest_covers_the_mode_it_is_given_and_not_only_the_one_on_each_write(tmp_path):
    """`declare` puts the request's mode on every write too, and a saved list whose writes say otherwise does not open, so
    for any list the agent declares the argument adds nothing. The function still has to cover what it is given."""
    _journal, record, _made, _writes = declared_at_the_journal(tmp_path)
    same, other = (write_plan_digest(record.request_key, record.owner_key, mode, record.writes)
                   for mode in ("best_effort", "atomic"))
    assert same == record.digest and other != record.digest
    assert [x.mode for x in record.writes] == ["best_effort", "best_effort"]


def test_dispatch_sends_only_the_declared_write_under_its_key_and_list(tmp_path):
    journal, record, made, _writes = declared_at_the_journal(tmp_path)
    a, b = made[0].action_id, made[1].action_id
    for given, word in ((dict(), "plan_changed"), (dict(child_write_key="a", plan_digest="old"), "plan_changed"),
                        (dict(plan_digest=record.digest), "plan_changed")):
        with pytest.raises(NotNow) as refused:
            journal.dispatch(a, **given)
        assert refused.value.word == word
    for wrong in ("b", "z"):
        with pytest.raises(RequestConflict):
            journal.dispatch(a, child_write_key=wrong, plan_digest=record.digest)
    with pytest.raises(NotNow) as refused:
        journal.dispatch(b, child_write_key="b", plan_digest=record.digest)
    assert refused.value.word == "dependency_open"
    journal.end_lease("run-1")
    with pytest.raises(NotNow) as refused:
        journal.dispatch(a, child_write_key="a", plan_digest=record.digest)
    assert refused.value.word == "request_busy"


def test_a_write_sent_as_part_of_a_list_is_not_sent_when_there_is_no_list(tmp_path):
    journal = FileJournal(tmp_path / "j.json")
    journal.open_run("run-1", principal_id="u1", request_key="k.t", owner_key="me")
    action = journal.request(intent_key="i", run_id="run-1", principal_id="u1", tool_name="put", operation="update",
                             target="note a", request_key="k.t", owner_key="me")
    for given in (dict(child_write_key="a"), dict(plan_digest="d")):
        with pytest.raises(NotNow) as refused:
            journal.dispatch(action.action_id, **given)
        assert refused.value.word == "plan_changed"


def test_the_list_is_declared_by_the_run_that_holds_the_request_and_only_by_its_holder(tmp_path):
    journal, record, _made, writes = declared_at_the_journal(tmp_path)
    assert journal.lease("k.t", "run-2", owner_key="me") == "request_busy"
    assert journal.lease("k.t", "run-2", owner_key="someone") == "request_conflict"
    given = dict(run_id="run-2", request_key="k.t", principal_id="u2", mode="best_effort", writes=writes)
    journal.open_run("run-2", principal_id="u2", request_key="k.t", owner_key="me")
    with pytest.raises(NotNow) as refused:
        journal.declare(owner_key="me", **given)
    assert refused.value.word == "request_busy"
    journal.end_lease("run-1")
    assert journal.lease("k.t", "run-2", owner_key="me") == ""
    before = journal.snapshot()
    with pytest.raises(RequestConflict):
        journal.declare(owner_key="someone", **given)
    with pytest.raises(NotNow) as refused:
        journal.declare(owner_key="me", **{**given, "mode": "atomic"})
    assert refused.value.word == "plan_changed"
    changed = (writes[0], {**writes[1], "payload_key": "p-other"})
    with pytest.raises(RequestConflict):
        journal.declare(owner_key="me", **{**given, "writes": changed})
    assert journal.snapshot() == before and journal.declared("k.t") == record


def test_a_run_that_ends_without_closing_is_on_record_as_interrupted(tmp_path):
    journal, _record, _made, _writes = declared_at_the_journal(tmp_path)
    journal.end_lease("run-1")
    assert (journal.run_record("run-1").status, journal.run_record("run-1").completion) == ("interrupted", "unknown")


# ------------------------------------------------------------------------------------------------ what the user is told
@pytest.mark.parametrize("language", composer.LANGUAGES)
@pytest.mark.parametrize("word", ["request_busy", "request_unsettled", "request_halted", "request_id_required", "plan_changed",
                                  "not_saved", "dependency_open", "run_needed"])
def test_every_new_reason_has_words_in_every_language(language, word):
    assert composer.why(word, language) != word.replace("_", " ")


# ------------------------------------------------------------------------------------------------ the list is in the journal
def test_the_journal_holds_each_write_whole(tmp_path):
    app = App(tmp_path)
    app.run(w("a"), w("b", after=("a",)))
    app.restart()
    a, b = app.declared().writes
    assert (a.child_write_key, a.tool_name, a.target, a.operation, a.permission, a.mode, a.after) == (
        "a", "put", ("note:a",), "update", "write", "best_effort", ())
    assert (b.child_write_key, b.target, b.after) == ("b", ("note:b",), (0,))
    assert (a.arguments, b.arguments) == ('{"key":"a","text":"text a"}', '{"key":"b","text":"text b"}')
    assert a.child_key == child_hash("a") and b.child_key == child_hash("b")
    assert [x.payload_key for x in (a, b)] == [r.payload_key for r in app.sent_rows()]


# the first run is another process, and it dies where nothing can be handled, closed or flushed
DIES = """
import os, sys
from pathlib import Path
from test_multi_write import ABC, App, Keyed
from hermes_agent.testing import ScriptedApprover

WHERE = sys.argv[2]

def approver(principal, request):
    if WHERE == "before_b" and request.step_id == "b":
        os._exit(9)
    return True

def seen(key, text):
    if WHERE == "sending_b" and key == "b":
        os._exit(9)

store = Keyed()
store.seen = seen
App(Path(sys.argv[1]), approver=approver, store=store, on_declared=lambda rid, writes: None).run(*ABC)
"""


def dies(folder, where):
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(os.path.abspath(p) for p in sys.path if p),
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}
    done = subprocess.run([sys.executable, "-B", "-c", DIES, str(folder), where], env=env, capture_output=True,
                          text=True, timeout=120)
    assert done.returncode == 9, done.stderr


def test_after_the_process_dies_another_one_finishes_the_request_from_the_journal_alone(tmp_path):
    dies(tmp_path, "before_b")
    app = App(tmp_path)                             # nothing of the first run but the file: no list, no plan, an empty store
    assert app.kept == () and [x[2] for x in app.status().writes] == ["verified", "not_sent", "not_sent"]
    result = app.recover()
    assert app.store.puts == SENT[1:] and [r.step_id for r in app.approver.seen] == ["b", "c"]
    assert result.ok and result.completion == "completed" and app.status().status == "done"
    assert [status for _id, status in result.outcomes] == ["ok"] * 3 and app.model.seen == []


@pytest.mark.parametrize("found", [S.VERIFIED, S.FAILED])
def test_a_write_a_dead_process_was_sending_waits_for_a_person(tmp_path, found):
    dies(tmp_path, "sending_b")
    app = App(tmp_path)
    for _ in range(2):
        result = app.recover()
        assert not result.ok and app.store.puts == [] and app.approver.seen == []
        assert app.status().status == "blocked"
    assert [x[2] for x in app.status().writes] == ["verified", "blocking", "not_sent"]
    write = app.declared().writes[1]                # what the person is to look for, from the journal
    assert (write.tool_name, write.target, json.loads(write.arguments)) == ("put", ("note:b",), {"key": "b", "text": "text b"})
    entry, = [e for e in app.journal.request_entries(app.key())
              if e.payload_key == write.payload_key and e.dispatched_at is not None and e.current_state != S.REFUSED]
    app.journal.reconcile(entry.action_id, found, by="ops")
    result = app.recover()
    assert app.store.puts == [SENT[2]]              # c alone: a is verified, and b is never sent again
    assert result.ok is (found == S.VERIFIED)
    assert app.status().status == ("done" if found == S.VERIFIED else "ended_incomplete")


def test_a_read_back_that_finds_the_write_a_dead_process_was_sending_lets_the_rest_go(tmp_path):
    dies(tmp_path, "sending_b")
    app = App(tmp_path)
    app.store.data["b"] = "text b"                  # it had arrived
    result = app.recover()
    assert app.store.puts == [SENT[2]] and result.ok and app.status().status == "done"


def test_a_write_the_journal_has_as_verified_is_not_dispatched_again(tmp_path):
    app = App(tmp_path)
    app.run(*ABC)
    asked = app.prompts()
    for _ in range(2):
        app.restart()
        app.kept = ()
        result = app.recover()
        assert app.store.puts == SENT and app.prompts() == asked
        assert result.ok and result.completion == "completed" and [s for _id, s in result.outcomes] == ["ok"] * 3
    assert [r.target for r in app.sent_rows()] == ["note a", "note b", "note c"]


@pytest.mark.parametrize("what", ["default", "operation", "target", "permission", "mode"])
def test_a_listed_write_that_today_reads_as_another_one_is_plan_changed(tmp_path, what):
    app = App(tmp_path, approver=ScriptedApprover(True, False))
    app.changed = {"default": "x"} if what == "default" else {}
    app.run(w("a"), w("b"))
    assert app.store.puts == SENT[:1]
    declared = app.declared()
    app.restart()
    if what == "default":
        app.changed = {"default": "y"}              # the handler now does something else when `note` is left out
    elif what == "operation":
        app.changed = {"operation": "append"}
    elif what == "target":
        app.changed = {"resources": lambda arguments: ("page:" + arguments["key"],)}
    elif what == "permission":
        app.permission = "release"
    else:
        app.mode = "approve_all_first"
    app.approver = ScriptedApprover(True)
    result = app.recover()
    assert (result.stop, result.detail) == (Stop.REFUSED, "plan_changed") and not result.ok
    assert app.store.puts == SENT[:1] and app.approver.seen == [] and app.plan_approver.seen == []
    assert app.declared() == declared
    words = [error for _state, error in refused_with(result)]
    assert "plan_changed" in words and "request_conflict" not in words
    app.changed = {"default": "x"} if what == "default" else {}     # with everything as it was, the request goes on
    app.permission, app.mode = "write", "best_effort"
    assert app.recover().ok and app.store.puts == SENT[:2]


def test_a_new_path_root_makes_the_listed_write_another_one(tmp_path):
    app = Files(tmp_path)
    app.journal = NoDispatch(tmp_path / "other.json")
    app.agent(plan(step_fixed("a", "keep", path="a.txt", amount=5)), "done").run(NORTH, TASK, request_id="r")
    app.journal.close()
    app.journal = FileJournal(tmp_path / "other.json")
    app.root = tmp_path / "elsewhere"
    app.root.mkdir()
    result = app.agent().resume(NORTH, request_id="r")
    assert result.detail == "plan_changed" and app.sent == []


def test_what_goes_from_the_journal_is_what_was_first_asked(tmp_path):
    app = Files(tmp_path)
    app.journal = NoDispatch(tmp_path / "other.json")
    app.agent(plan(step_fixed("a", "keep", path="./a.txt", amount=5)), "done").run(NORTH, TASK, request_id="r")
    assert app.sent == []
    app.journal.close()
    app.journal = FileJournal(tmp_path / "other.json")
    write, = app.journal.declared(request_key(NORTH, "r", app.journal, "tenant_id")).writes
    assert write.arguments == '{"amount":5,"path":"./a.txt"}'       # as asked: the spelling is not rewritten
    result = app.agent().resume(NORTH, request_id="r")
    assert app.sent == [("a.txt", 5.0, "")] and result.completion == "unconfirmed"          # a receipt is no read-back


@pytest.mark.parametrize("how", ["run", "resume"])
@pytest.mark.parametrize("changed", [step_fixed("b", "put", key="b", text="other"),
                                     step_fixed("b", "post", key="b", text="text b"),
                                     step_fixed("b", "put", key="z", text="text b")], ids=["arguments", "tool", "target"])
def test_after_a_restart_a_key_is_not_taken_over_by_a_changed_descriptor(tmp_path, how, changed):
    app = App(tmp_path, approver=ScriptedApprover(True, False))
    app.run(*ABC)
    app.restart()
    app.approver = ScriptedApprover(True)
    declared = app.declared()
    steps = (w("a"), changed, w("c"))
    result = app.run(*steps) if how == "run" else app.resume(tuple(
        PlannedWrite(s["id"], s["call"]["name"], s["call"]["arguments"]) for s in steps))
    assert result.detail == "request_conflict" and app.store.puts == SENT[:1] and app.approver.seen == []
    assert app.declared() == declared
    assert app.recover().ok and app.store.puts == SENT             # the list on record is still the one


def test_the_list_in_the_journal_is_carried_out_only_for_who_holds_it(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(False))
    app.run(*ABC)
    app.restart()
    app.approver = ScriptedApprover(True)
    for who, word in ((SOUTH, "tenant_identity_conflict"), (NORTH_TOO, "request_conflict")):
        result = app.recover(who=who)
        assert result.detail == word and not result.ok
        assert app.store.puts == [] and app.approver.seen == [] and "text a" not in result.text
    assert app.recover().ok and app.store.puts == SENT


def rewritten(path, change):
    """The journal file with its write list changed, and every hash in it made to fit again."""
    document = json.loads(path.read_text(encoding="utf-8"))
    record = document["body"]["requests"][0]
    change(record["writes"])
    writes = tuple(DeclaredWrite(**{**x, "after": tuple(x["after"]), "target": tuple(x["target"])}) for x in record["writes"])
    record["digest"] = write_plan_digest(record["request_key"], record["owner_key"], record["mode"], writes)
    document["sha256"] = hashlib.sha256(json.dumps(document["body"], sort_keys=True,
                                                   separators=(",", ":")).encode("ascii")).hexdigest()
    path.write_text(json.dumps(document), encoding="utf-8")


@pytest.mark.parametrize("field,value", [("arguments", '{"key":"a","text":"sent elsewhere"}'), ("child_write_key", "z"),
                                         ("target", ["note:z"]), ("mode", "atomic")])
def test_a_list_edited_on_disk_does_not_open(tmp_path, field, value):
    app = App(tmp_path, approver=ScriptedApprover(False))
    app.run(w("a"))
    app.journal.close()
    document = json.loads(app.path.read_text(encoding="utf-8"))
    document["body"]["requests"][0]["writes"][0][field] = value
    document["sha256"] = hashlib.sha256(json.dumps(document["body"], sort_keys=True,
                                                   separators=(",", ":")).encode("ascii")).hexdigest()
    app.path.write_text(json.dumps(document), encoding="utf-8")
    with pytest.raises(JournalCorrupt, match="digest"):
        FileJournal(app.path)


@pytest.mark.parametrize("field,value", [("child_write_key", "z"), ("mode", "atomic"), ("arguments", "[]"),
                                         ("arguments", "not json")])
def test_a_list_that_does_not_fit_itself_does_not_open(tmp_path, field, value):
    app = App(tmp_path, approver=ScriptedApprover(False))
    app.run(w("a"))
    app.journal.close()
    rewritten(app.path, lambda writes: writes[0].__setitem__(field, value))
    with pytest.raises(JournalCorrupt, match="write list|Expecting"):
        FileJournal(app.path)


@pytest.mark.parametrize("edited", ['{"key":"b","text":"sent elsewhere"}', '{"key":"z","text":"text b"}'])
def test_arguments_that_are_not_the_fingerprinted_ones_are_not_sent(tmp_path, edited):
    app = App(tmp_path, approver=ScriptedApprover(True, False))
    app.run(w("a"), w("b"))
    app.journal.close()
    rewritten(app.path, lambda writes: writes[1].__setitem__("arguments", edited))
    app.journal = FileJournal(app.path)
    app.approver = ScriptedApprover(True)
    result = app.recover()
    assert result.detail == "plan_changed" and app.store.puts == SENT[:1] and app.approver.seen == []


def test_a_write_that_carries_a_secret_is_never_put_on_record(tmp_path):
    app = App(tmp_path)
    refused = plan(w("a"), w("b", text=SECRET))
    result = app.agent(refused, refused, refused).run(NORTH, TASK, request_id="req-1")
    assert (result.stop, result.detail) == (Stop.PLAN_REJECTED, "secret_in_plan") and app.store.puts == []
    assert app.declared() is None and SECRET not in app.path.read_text(encoding="utf-8")


def test_the_dependencies_in_the_journal_hold_on_a_resume(tmp_path):
    app = App(tmp_path, store=Keyed(blind={"a"}))
    app.run(w("a"), w("b", after=("a",)), w("c"))
    app.restart()
    result = app.recover()
    assert app.store.puts == [SENT[0], SENT[2]] and dict(result.outcomes)["b"] == "skipped"


@pytest.mark.parametrize("mode", ["approve_all_first", "atomic"])
def test_every_mode_resumes_from_the_journal(tmp_path, mode):
    steps = ABC if mode == "approve_all_first" else ABC[:1]
    app = App(tmp_path, mode=mode, transactional=True, approver=ScriptedApprover(False), plan_approver=PlanYes(False))
    app.run(*steps)
    assert app.store.puts == []
    app.restart()
    app.approver, app.plan_approver = ScriptedApprover(True), PlanYes(True)
    result = app.recover()
    assert result.ok and app.store.puts == SENT[:len(steps)] and app.status().status == "done"


def test_another_spelling_of_a_listed_write_is_not_a_changed_list(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(True, False))
    app.changed = {"default": "x"}
    app.run(w("a"), w("b"))
    a, b = app.kept
    app.approver = ScriptedApprover(True)
    result = app.resume((a, dataclasses.replace(b, arguments={**b.arguments, "note": "x"})))   # the default, written out
    assert result.ok and app.store.puts == SENT[:2]
    assert [json.loads(x.arguments) for x in app.declared().writes] == [a.arguments, b.arguments]    # the list is as it was


# ------------------------------------------------------------------------------------------------ a write behind another step
LOOK = step_tool("look", "get")
GATED = (LOOK, w("b", after=("look",)), w("c", after=("b",)), w("d"))


def looked(app, *steps):
    """A run whose "look" step reads key zz before it answers."""
    return app.agent(plan(*steps), use(call("get", key="zz")), "looked", DONE).run(NORTH, TASK, request_id="req-1")


@pytest.mark.parametrize("how", ["kept", "journal"])
def test_resume_does_not_send_a_write_that_waits_for_a_step_it_does_not_run(tmp_path, how):
    app = App(tmp_path, store=Keyed(blind={"zz"}))
    first = looked(app, *GATED)
    assert app.store.puts == [("d", "text d")]
    assert dict(first.outcomes) == {"look": "call_failed", "b": "skipped", "c": "skipped", "d": "ok"}
    assert [x.needs_step for x in app.declared().writes] == [True, False, False]
    app.restart()
    app.approver = ScriptedApprover(True)
    result = app.resume() if how == "kept" else app.recover()
    assert app.store.puts == [("d", "text d")] and app.approver.seen == [] and not result.ok
    assert dict(result.outcomes) == {"b": "call_refused", "c": "call_refused", "d": "ok"}
    assert {(S.REFUSED, "run_needed"), (S.REFUSED, "dependency_open")} <= set(refused_with(result))
    app.store.blind.clear()                         # a new run does the looking again, and then the writes go
    again = looked(app, *GATED)
    assert app.store.puts == [("d", "text d"), SENT[1], SENT[2]] and again.ok


def test_behind_a_write_that_was_sent_the_other_step_is_behind_too(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(True, False))
    looked(app, LOOK, w("b", after=("look",)), w("c", after=("b",)))
    assert app.store.puts == [SENT[1]]
    app.restart()
    app.approver = ScriptedApprover(True)
    assert app.recover().ok and app.store.puts == SENT[1:]


def test_under_approve_all_first_a_write_that_does_not_wait_for_an_unreachable_one_still_goes(tmp_path):
    app = App(tmp_path, mode="approve_all_first", plan_approver=PlanYes(False))
    looked(app, w("a"), LOOK, w("b", after=("look",)), w("c"))
    app.restart()
    app.plan_approver = PlanYes(True)
    app.recover()
    assert app.store.puts == [SENT[0], SENT[2]]                        # only `b`, which waits for the step, is left unsent


def test_a_run_that_drops_the_step_a_write_waited_for_is_plan_changed(tmp_path):
    app = App(tmp_path, store=Keyed(blind={"zz"}))
    looked(app, LOOK, w("b", after=("look",)))
    app.restart()
    result = app.run(w("b"))
    assert result.detail == "plan_changed" and app.store.puts == []


# ------------------------------------------------------------------------------------------------ the read-back budget
# `max_probes=None`: as many reads as the write list can need. A number is the limit as it is.
def keys(n, prefix="k"):
    return [f"{prefix}{i:02d}" for i in range(n)]


def chain(ids):
    return tuple(w(id, after=tuple(ids[:place][-1:])) for place, id in enumerate(ids))


def of(app):
    """What became of each write of the list, and of the list."""
    held = app.status()
    return [state for _seq, _tool, state in held.writes], held.status


def sent_keys(app):
    return [key for key, _text in app.store.puts]


class FailsOnce(Keyed):
    """The first read-back of each key in `first` raises `how`; later ones work."""

    def __init__(self, *first, how=RuntimeError, **more):
        super().__init__(**more)
        self.first, self.how = set(first), how

    def get(self, key):
        if key in self.first:
            self.first.discard(key)
            self.gets.append(key)
            raise self.how("read failed")
        return super().get(key)


class Long(App):
    limits = Limits(max_steps=40, max_plan_steps=20, max_plan_chars=20_000)


def receipt_only(app):
    """`put` answers with a receipt and can not be read back."""
    app.changed = {"probe": None, "receipt": lambda arguments, reply, action_id: "r-" + arguments["key"]}
    return app


ON = "not_sent"


@pytest.mark.parametrize("found, after, unreadable, stuck, budget", [
    ([ON] * 8, {}, (), (), 8),
    ([ON], {}, (), (), 4),                                                          # never below the default
    ([ON] * 40, {}, (), (), 32),                                                    # never above the ceiling
    (["verified"] * 6 + ["unverified", "blocking"] + [ON] * 5, {}, (), (), 7),      # verified ones are not read again
    (["failed"] + [ON] * 10, {p: (0,) for p in range(1, 6)}, (), (), 5),            # nothing goes behind a failed write
    ([ON] * 12, {p: (0,) for p in range(1, 5)}, (0,), (), 7),                       # nor behind one that can not be confirmed
    (["verified"] + [ON] * 6, {p: (0,) for p in range(1, 7)}, (0,), (), 6),         # unless it already is
    (["unverified"] + [ON] * 7, {p: tuple(range(p)) for p in range(1, 8)}, (), (), 8),      # a chain that a read can open
    (["unverified"] + [ON] * 9, {p: (0,) for p in range(1, 5)}, (0,), (), 5),
    ([ON] * 9, {}, (), (0, 1, 2), 6),                                               # this run will not send these
    (["failed"] * 6 + [ON] * 6, {}, (), (), 6),
])
def test_the_budget_counts_the_writes_a_run_can_need_to_read_back(found, after, unreadable, stuck, budget):
    from hermes_agent.verify import read_back_budget
    waits = [after.get(place, ()) for place in range(len(found))]
    readable = [place not in unreadable for place in range(len(found))]
    assert read_back_budget(found, waits, readable, set(stuck)) == budget


def test_by_default_every_write_of_a_list_is_read_back(tmp_path):
    app = App(tmp_path, probes=None)
    result = app.run(*[w(key) for key in keys(8)])
    assert result.ok and of(app) == (["verified"] * 8, "done") and app.store.gets == keys(8)


def test_by_default_a_chain_of_writes_goes_through(tmp_path):
    app = App(tmp_path, probes=None)
    assert app.run(*chain(keys(8))).ok and sent_keys(app) == keys(8) and of(app) == (["verified"] * 8, "done")


def test_one_write_is_read_back_once(tmp_path):
    app = App(tmp_path, probes=None)
    assert app.run(w("a")).ok and app.store.gets == ["a"] and app.store.puts == SENT[:1]


def test_a_list_past_the_tool_limit_is_finished_by_the_next_run_and_none_is_left_unread(tmp_path):
    app = Long(tmp_path, probes=None)
    first = app.run(*[w(key) for key in keys(20)])
    assert (first.stop, first.detail) == (Stop.BUDGET, "tool_calls")
    assert of(app) == (["verified"] * 12 + [ON] * 8, "resumable")
    assert app.resume().ok and of(app) == (["verified"] * 20, "done") and sent_keys(app) == keys(20)


def test_a_budget_that_is_set_is_the_most_a_run_reads_and_the_rest_waits_unsent(tmp_path):
    ids = keys(6)
    app = App(tmp_path, probes=2)
    first = app.run(*chain(ids))
    assert (first.stop, first.detail) == (Stop.BUDGET, "probes")
    assert of(app) == (["verified"] * 2 + [ON] * 4, "resumable") and len(app.store.gets) == 2
    assert [r.step_id for r in app.approver.seen] == ids[:2]            # nobody is asked about a write that can not go
    app.resume()
    assert of(app)[0] == ["verified"] * 4 + [ON] * 2
    assert app.resume().ok and of(app) == (["verified"] * 6, "done") and sent_keys(app) == ids


def test_a_budget_that_is_set_bounds_the_reading_again_too(tmp_path):
    app = App(tmp_path, probes=None, store=FailsOnce("a", "b"))
    app.run(w("a"), w("b"))
    app.probes = 1
    app.resume()
    assert app.store.gets == ["a", "b", "a"] and of(app)[0] == ["verified", "unverified"]
    app.resume()
    assert of(app) == (["verified", "verified"], "done") and app.store.puts == SENT[:2]


def test_a_write_is_not_sent_when_no_tool_call_is_left_to_read_it_back(tmp_path):
    class Three(App):
        limits = Limits(max_steps=40, max_tool_calls=3)

    app = Three(tmp_path, probes=None)
    first = app.run(*ABC)
    assert (first.stop, first.detail) == (Stop.BUDGET, "tool_calls") and app.store.puts == SENT[:1]
    assert of(app) == (["verified", ON, ON], "resumable")
    app.resume()
    app.resume()
    assert app.store.puts == SENT and of(app) == (["verified"] * 3, "done")


def test_a_write_that_can_never_be_read_does_not_use_up_the_budget_of_one_still_to_send(tmp_path):
    app = App(tmp_path, probes=1, store=Keyed(blind={"a"}))
    app.run(w("a"), w("c"))
    assert app.store.puts == [SENT[0]]
    app.resume()
    assert app.store.puts == [SENT[0], SENT[2]] and of(app) == (["unverified", "verified"], "done")


def test_the_tool_calls_a_waiting_write_needs_are_not_spent_on_reading_again(tmp_path):
    class Two(App):
        limits = Limits(max_steps=40, max_tool_calls=2)

    app = Two(tmp_path, probes=None, store=Keyed(blind={"a"}))
    app.run(w("a"), w("c"))
    assert app.store.puts == [SENT[0]]
    app.resume()
    assert app.store.puts == [SENT[0], SENT[2]] and of(app)[0] == ["unverified", "verified"]


def test_the_unconfirmed_write_that_others_wait_for_is_read_first(tmp_path):
    app = App(tmp_path, probes=None, store=FailsOnce("b", blind={"a"}))
    app.run(w("a"), w("b"), w("c", after=("b",)))
    assert app.store.puts == SENT[:2] and of(app)[0] == ["unverified", "unverified", ON]
    app.probes = 1
    app.resume()                                    # the one read goes to b, which c waits for
    assert of(app) == (["unverified", "verified", ON], "resumable")
    app.resume()                                    # and the next one to c
    assert app.store.puts == SENT and of(app) == (["unverified", "verified", "verified"], "done")


def test_a_blocked_list_keeps_no_room_for_a_write_it_will_not_send(tmp_path):
    app = App(tmp_path, probes=None, store=FailsOnce("b", a="ack_lost", blind={"a"}), approver=ScriptedApprover(True, True, False))
    app.run(w("a"), w("b"), w("c"))
    assert of(app)[0] == ["blocking", "unverified", ON]
    app.probes, app.approver = 2, ScriptedApprover(True)
    app.resume()
    assert of(app) == (["blocking", "verified", ON], "blocked") and app.store.puts == SENT[:2]


def test_a_confirmation_that_can_not_be_saved_is_not_reported_as_done(tmp_path):
    for at in range(1, 8):
        folder = tmp_path / str(at)
        folder.mkdir()
        journal = Faulty(folder / "journal.json")
        app = App(folder, journal=journal, probes=None, store=FailsOnce("a"))
        app.run(w("a"))
        journal.saves, journal.fail = 0, at
        result = app.resume()
        assert result.ok is False or of(app)[0] == ["verified"], (at, result.completion, of(app))
        assert app.store.puts == SENT[:1]
        app.journal.close()


@pytest.mark.parametrize("how", ["kept", "journal", "new run"])
def test_a_read_back_that_failed_once_is_made_again_by_the_next_run_and_nothing_is_sent_again(tmp_path, how):
    app = App(tmp_path, probes=None, store=FailsOnce("a"))
    steps = (w("a"), w("b", after=("a",)))
    first = app.run(*steps)
    assert dict(first.outcomes) == {"a": "not_confirmed", "b": "skipped"}
    assert of(app) == (["unverified", ON], "ended_incomplete")
    app.restart()
    result = app.run(*steps) if how == "new run" else app.resume() if how == "kept" else app.recover()
    assert result.ok and app.store.puts == SENT[:2] and of(app) == (["verified", "verified"], "done")


def test_a_process_that_dies_while_reading_back_is_recovered_by_reading_again(tmp_path):
    app = App(tmp_path, probes=None, store=FailsOnce("a", how=Killed))
    with pytest.raises(Killed):
        app.run(w("a"), w("b", after=("a",)))
    app.restart()
    assert of(app)[0] == ["unverified", ON]
    assert app.recover().ok and app.store.puts == SENT[:2] and of(app) == (["verified", "verified"], "done")


def test_a_run_cancelled_before_the_read_back_leaves_it_to_the_next_one(tmp_path):
    app = App(tmp_path, probes=None)
    steps = (w("a"), w("b", after=("a",)))
    first = app.agent(plan(*steps), DONE).run(NORTH, TASK, request_id="req-1", cancel=lambda: bool(app.store.puts))
    assert first.stop == Stop.CANCELLED and app.store.gets == [] and of(app)[0] == ["unverified", ON]
    assert app.resume().ok and app.store.puts == SENT[:2] and of(app)[0] == ["verified", "verified"]


def test_a_later_read_back_that_does_not_find_the_write_settles_nothing(tmp_path):
    app = App(tmp_path, probes=None, store=FailsOnce("a", a="silent"))
    app.run(w("a"), w("b", after=("a",)))
    for runs in (2, 3):
        assert not app.resume().ok
        assert app.store.gets == ["a"] * runs and app.store.puts == SENT[:1]           # one read a run, never a send
        assert of(app) == (["unverified", ON], "ended_incomplete")
    assert not [e for e in app.status().entries if e.current_state in (S.VERIFIED, S.FAILED, S.RECONCILIATION_REQUIRED)]


def test_a_write_only_a_receipt_stands_behind_is_not_read_and_what_waits_for_it_stays(tmp_path):
    app = receipt_only(App(tmp_path, probes=None))
    app.run(w("a"), w("b", after=("a",)))
    app.resume()
    assert app.store.puts == SENT[:1] and app.store.gets == [] and of(app) == (["unverified", ON], "ended_incomplete")


def test_a_write_with_no_read_back_is_not_held_up_by_the_budget(tmp_path):
    class Three(App):
        limits = Limits(max_steps=40, max_tool_calls=3)          # one tool call each: none is kept for a read-back

    app = receipt_only(Three(tmp_path, probes=1))
    app.run(*ABC)
    assert app.store.puts == SENT and of(app) == (["unverified"] * 3, "done")


def test_one_run_reads_the_unconfirmed_writes_and_all_that_then_go(tmp_path):
    before, behind = keys(6, "a"), keys(6, "b")
    app = Long(tmp_path, probes=None, store=FailsOnce(*before))
    app.run(*[w(key) for key in before], *[w(second, after=(first,)) for first, second in zip(before, behind)])
    assert sent_keys(app) == before
    assert app.resume().ok and sent_keys(app) == before + behind and of(app) == (["verified"] * 12, "done")


def test_a_confirmed_write_opens_the_whole_chain_behind_it_in_one_run(tmp_path):
    ids = keys(8)
    app = App(tmp_path, probes=None, store=FailsOnce(ids[0]))
    app.run(*chain(ids))
    assert sent_keys(app) == ids[:1]
    assert app.resume().ok and sent_keys(app) == ids and of(app) == (["verified"] * 8, "done")


@pytest.mark.parametrize("how", ["fail", "die before", "die after"])
def test_whatever_save_is_lost_while_reading_again_nothing_is_sent_twice(tmp_path, how):
    for at in range(1, 40):
        folder = tmp_path / str(at)
        folder.mkdir()
        journal = Faulty(folder / "journal.json")
        app = App(folder, journal=journal, probes=None, store=FailsOnce("a"))
        app.run(w("a"), w("b", after=("a",)))
        journal.saves = 0
        if how == "fail":
            journal.fail = at
        else:
            journal.die, journal.after = at, how == "die after"
        try:
            app.resume()
        except Killed:
            pass
        reached = journal.saves >= at
        app.restart()
        app.resume()
        counts = collections.Counter(sent_keys(app))
        states = of(app)[0]
        assert counts["a"] == 1 and counts["b"] <= 1 and states[0] == "verified", (at, counts, states)
        # b is left open only where its dispatch is on record: it is read, never sent
        assert states[1] == "blocking" or (states[1] == "verified" and counts["b"] == 1), (at, counts, states)
        app.journal.close()
        if not reached:
            break
    assert 1 < at < 39


def test_under_approve_all_first_an_unconfirmed_write_is_read_before_the_person_is_asked(tmp_path):
    app = App(tmp_path, mode="approve_all_first", probes=None, store=FailsOnce("a"))
    app.run(w("a"), w("b", after=("a",)), w("c"))
    assert app.store.puts == SENT[:1]                                   # nothing after the write that could not go
    assert app.resume().ok and app.store.puts == SENT
    assert [r.step_id for r in app.plan_approver.seen[-1].writes] == ["b", "c"]


@pytest.mark.parametrize("probes, tools", [(1, 24), (None, 2)])
def test_under_approve_all_first_a_write_that_can_not_go_yet_does_not_stall_the_rest(tmp_path, probes, tools):
    class Tight(App):
        limits = Limits(max_steps=40, max_tool_calls=tools)

    app = Tight(tmp_path, mode="approve_all_first", probes=probes, store=FailsOnce("a"))
    app.run(w("a"), w("b", after=("a",)), w("c"))
    assert app.store.puts == SENT[:1] and of(app)[0] == ["unverified", ON, ON]
    for _ in range(3):                                                  # `b` waits until `a` is read; `c` does not wait for `b`
        app.resume()
    assert app.store.puts == [SENT[0], SENT[2], SENT[1]] and of(app) == (["verified"] * 3, "done")


def test_under_best_effort_room_is_kept_for_a_ready_write_though_another_can_not_go(tmp_path):
    app = App(tmp_path, probes=1, store=Keyed(blind={"a"}))
    app.run(w("a"), w("b", after=("a",)), w("c"))
    assert app.store.puts == SENT[:1]
    app.resume()
    assert app.store.puts == [SENT[0], SENT[2]] and of(app)[0] == ["unverified", ON, "verified"]


def test_under_approve_all_first_a_write_left_for_a_new_run_holds_back_none_before_it(tmp_path):
    app = App(tmp_path, mode="approve_all_first", probes=1, store=Keyed(blind={"a"}))
    app.run(w("a"), w("c"), step_reason("think"), w("d", after=("a", "think")))
    assert app.store.puts == SENT[:1]
    app.recover()                                       # `d` is left for a new run, so `c` still goes and keeps its room
    assert app.store.puts == [SENT[0], SENT[2]] and of(app)[0] == ["unverified", "verified", ON]


def test_under_approve_all_first_a_wait_for_a_write_still_to_go_holds_nothing_back(tmp_path):
    app = App(tmp_path, mode="approve_all_first", probes=1, store=Keyed(blind={"a"}))
    app.run(w("a"), w("b"), w("c", after=("b",)))
    assert app.store.puts == SENT[:1]
    app.resume()
    assert app.store.puts == SENT[:2] and of(app)[0] == ["unverified", "verified", ON]
    app.resume()
    assert app.store.puts == SENT and of(app)[0] == ["unverified", "verified", "verified"]


@pytest.mark.parametrize("mode", ["approve_all_first", "atomic"])
def test_nobody_is_asked_when_all_that_is_left_is_to_read(tmp_path, mode):
    app = App(tmp_path, mode=mode, transactional=True, probes=None, store=FailsOnce("a"))
    app.run(w("a"))
    asked = app.prompts()
    assert app.resume().ok and app.prompts() == asked and app.store.puts == SENT[:1]
    assert of(app) == (["verified"], "done")


@pytest.mark.parametrize("probes, reads", [(None, 4), (8, 5), (2, 2)])
def test_without_a_request_policy_the_budget_is_as_it_was_and_no_write_is_held_back(tmp_path, probes, reads):
    app = App(tmp_path, probes=probes)
    app.agent(plan(*[w(key) for key in keys(5)]), DONE, requests=False).run(NORTH, TASK, request_id="req-1")
    assert sent_keys(app) == keys(5) and len(app.store.gets) == reads
