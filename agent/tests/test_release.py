"""Releasing a request id: only when no run of it is going, only when nothing of it was ever sent, and with a record that
stays. Nothing releases by itself.

Offline: the scripted model and fake tools.
"""
import dataclasses
import itertools
import json
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest
import test_intent_identity
import test_write_truth
from helpers import Principal
from test_intent_identity import TWO_WRITES, _run_and_be_killed, one_write, replace_put
from test_write_truth import DONE, Store, plan, put

from hermes_agent import (Completion, MemoryJournal, ReleaseRefused, VerificationPolicy, WriteState)
from hermes_agent import journal as journal_module
from hermes_agent.journal import JournalError
from hermes_agent.loop import request_key
from hermes_agent.testing import ScriptedApprover, call, step_fixed, use
from hermes_store import FileJournal
from hermes_store.file_journal import JournalCorrupt, _canonical
from secbase.core import events

S = WriteState


@dataclass(frozen=True)
class Member(Principal):
    tenant_id: str = "t1"                                  # a release needs a tenant on both sides


WRITER = Member("writer", frozenset({"read", "write"}))
OWNER = Member("writer", frozenset({"read", "write", "release"}))          # the caller whose request it is
OPERATOR = Member("ops", frozenset({"operate"}))
POLICY = {"release_permission": "release", "operator_permission": "operate"}
TASK = "Do the task and report."


class App(test_write_truth.App):
    def __init__(self, *turns, **settings):
        super().__init__(*turns, **{"tenant_key": "tenant_id", **settings})

    def run(self, **kwargs):
        return self.agent.run(WRITER, TASK, **kwargs)


def app(store, journal, turns=None, approver=None, **extra):
    """A planned run whose writes a person has to approve, in an application that lets a request be released."""
    return App(turns or one_write(), DONE, planned=True, gate=True, approver=approver, store=store, journal=journal,
               **{**POLICY, **extra})


def desk(store, journal):
    """The application's side: the agent it calls, with no run going."""
    return app(store, journal).agent


def release(agent, generation=0, reason="user_cancelled", actor=OWNER, request_id="req-1"):
    return agent.release_request(actor, WRITER, request_id, generation=generation, reason=reason)


def view(agent, actor=OWNER):
    return agent.reservation(actor, WRITER, "req-1")


def why_not(function, *args, **kwargs):
    with pytest.raises(ReleaseRefused) as stop:
        function(*args, **kwargs)
    return stop.value.why


def key_of(journal, principal=WRITER, request_id="req-1"):
    return request_key(principal, request_id, journal, "tenant_id")


def one_read_then_write():
    return plan(step_fixed("s1", "get", key="a"), step_fixed("s2", "put", key="a", text="hello"))


def turned_down(store, journal, key="a"):
    """A run whose write was put to a person, who said no."""
    return app(store, journal, one_write(key), ScriptedApprover(False)).run(request_id="req-1")


def entries(journal):
    return journal.request_entries(key_of(journal))


# ------------------------------------------------------------------------------------------------ what may be released
def test_release_after_a_cancel_frees_the_id():
    store, journal, asked = Store(), MemoryJournal(), []

    def approve(*_):
        asked.append(True)
        return True

    first = app(store, journal, approver=approve).run(request_id="req-1", cancel=lambda: bool(asked))
    assert first.completion == Completion.FAILED and store.puts == []
    agent = desk(store, journal)
    held = view(agent)
    assert (held.generation, held.releasable, held.why) == (0, True, "")
    (entry,) = held.entries
    record = release(agent)
    assert (record.generation, record.reason, record.by, record.request_id) == (0, "user_cancelled", "writer", "req-1")
    assert record.request_key == key_of(journal) and record.intent_keys == (entry.intent_key,)
    assert record.entries == ((entry.action_id, S.CANCELLED, "approved"),)
    assert (view(agent).generation, view(agent).entries, view(agent).why) == (1, (), "nothing_held")


@pytest.mark.parametrize("ending", ["denied", "stale", "no_approver", "out_of_time", "refused_by_a_check"])
def test_release_after_an_end_that_sent_nothing(ending):
    store, journal, now = Store(), MemoryJournal(), [0.0]
    run = app(store, journal, approver=ScriptedApprover(False))
    if ending == "no_approver":
        run.agent.approver = None
    elif ending == "stale":
        run.agent.approver = lambda *_: replace_put(run, store) or True
    elif ending == "out_of_time":
        run.agent.approver, run.agent.clock = lambda *_: now.__setitem__(0, 10_000.0) or True, lambda: now[0]
    if ending == "refused_by_a_check":                                      # it has to read the note first, and did not
        App(use(put()), DONE, store=store, journal=journal, put_needs_a_read=True).run(request_id="req-1")
    else:
        run.run(request_id="req-1")
    record = release(desk(store, journal), reason="approval_expired")
    assert record.generation == 0 and len(record.entries) >= 1 and store.puts == []


def test_a_call_the_runner_turned_down_after_its_dispatch_is_not_released():
    store, journal = Store(), MemoryJournal()
    App(use(call("put", key="a")), DONE, store=store, journal=journal).run(request_id="req-1")        # no `text`
    (entry,) = entries(journal)
    assert entry.current_state == S.REFUSED and entry.dispatched_at is not None and store.puts == []
    assert why_not(release, desk(store, journal)) == "dispatched"


def test_a_released_id_takes_a_new_intent_which_is_asked_about_and_sent_once():
    store, journal, approver = Store(), MemoryJournal(), ScriptedApprover(True)
    turned_down(store, journal)
    refused = app(store, journal, one_write("b"), approver).run(request_id="req-1")
    assert approver.seen == [] and refused.completion == Completion.FAILED                      # held until released
    release(desk(store, journal), reason="approval_denied")
    again = app(store, journal, one_write("b"), approver).run(request_id="req-1")
    assert len(approver.seen) == 1 and store.puts == [("b", "hello")] and again.completion == Completion.COMPLETED and again.ok
    nothing = App(DONE, store=store, journal=journal).run(request_id="req-1")
    assert nothing.completion == Completion.NO_WRITE                          # what was released is not reported again
    other = app(store, journal, one_write("a"), approver).run(request_id="req-1")              # the id is now b's
    assert len(approver.seen) == 1 and len(store.puts) == 1 and other.completion == Completion.FAILED


# ------------------------------------------------------------------------------------------------ a running run
def test_a_running_run_is_not_released():
    store, journal, seen = Store(), MemoryJournal(), {}

    def approve(*_):
        agent = desk(store, journal)
        seen["view"], seen["why"] = view(agent), why_not(release, agent)
        return True

    first = app(store, journal, approver=approve).run(request_id="req-1")
    assert seen["why"] == "run_still_running" and not seen["view"].releasable
    assert first.completion == Completion.COMPLETED and store.puts == [("a", "hello")] and journal.releases() == ()


def test_a_run_of_the_request_that_has_not_written_yet_blocks_release_too():
    journal, seen = MemoryJournal(), {}

    class Reading(Store):
        def get(self, key):
            seen.setdefault("why", why_not(release, desk(self, journal)))     # the first read is before the write
            return super().get(key)

    store = Reading()
    turned_down(store, journal)
    app(store, journal, one_read_then_write(), ScriptedApprover(True)).run(request_id="req-1")
    assert seen["why"] == "run_still_running" and journal.releases() == ()


def test_cancel_first_and_release_once_the_run_has_stopped():
    store, journal, cancelled, seen = Store(), MemoryJournal(), [], {}

    def approve(*_):
        cancelled.append(True)                                      # the user gives up while the approver is still open
        seen["early"] = why_not(release, desk(store, journal))
        return True

    app(store, journal, approver=approve).run(request_id="req-1", cancel=lambda: bool(cancelled))
    assert seen["early"] == "run_still_running" and store.puts == []
    release(desk(store, journal))
    again = app(store, journal, one_write("b"), ScriptedApprover(True)).run(request_id="req-1")
    assert again.completion == Completion.COMPLETED and store.puts == [("b", "hello")]


def test_an_orchestrated_run_holds_the_request_until_it_is_closed():
    from test_tree_journal import BOSS, Tree, of_request
    seen = []

    class Watch(MemoryJournal):
        def close_run(self, run_id, **what):
            if self.run_record(run_id).kind == "orchestration":              # its own root run has already ended
                seen.append(self.reservation(request_key(BOSS, "req-1", self, "", "one")).why)
            return super().close_run(run_id, **what)

    store, journal = Store(), Watch()
    app(store, journal, approver=ScriptedApprover(False), single_tenant="one").agent.run(BOSS, TASK, request_id="req-1")
    of_request(Tree(DONE, store=store, journal=journal))
    assert seen == ["run_still_running"]
    assert journal.reservation(request_key(BOSS, "req-1", journal, "", "one")).releasable


# ------------------------------------------------------------------------------------------------ what was sent
def test_a_write_in_flight_is_not_released_and_stays_dispatched():
    journal, seen = MemoryJournal(), {}

    class Flying(Store):
        def put(self, key, text):
            seen["why"] = why_not(release, desk(self, journal))
            seen["state"] = entries(journal)[0].current_state
            return super().put(key, text)

    app(Flying(), journal).run(request_id="req-1")
    assert seen == {"why": "dispatched", "state": S.DISPATCHED} and journal.releases() == ()
    assert why_not(release, desk(Store(), journal)) == "dispatched"


def test_a_cancel_that_comes_after_the_dispatch_releases_nothing():
    journal, cancelled = MemoryJournal(), []

    class Late(Store):
        def put(self, key, text):
            cancelled.append(True)
            return super().put(key, text)

    store = Late()
    app(store, journal).run(request_id="req-1", cancel=lambda: bool(cancelled))
    assert len(store.puts) == 1 and why_not(release, desk(store, journal)) == "dispatched"


@pytest.mark.parametrize("how_put,how_get,state", [
    ("ok", "ok", S.VERIFIED),
    ("ack_lost", "crash", S.UNKNOWN_WRITE),
    ("ok", "crash", S.ACKNOWLEDGED_UNVERIFIED),
    ("silent", "ok", S.RECONCILIATION_REQUIRED),
    ("partial", "ok", S.PARTIALLY_COMPLETED),
    ("rejects", "ok", S.FAILED),
])
def test_a_sent_write_is_never_released(how_put, how_get, state):
    store, journal = Store(put=how_put, get=how_get), MemoryJournal()
    App(use(put()), DONE, store=store, journal=journal, final=state == S.FAILED).run(request_id="req-1")
    (entry,) = entries(journal)
    assert entry.current_state == state and entry.dispatched_at is not None
    agent = desk(store, journal)
    assert why_not(release, agent) == "dispatched" and why_not(agent.confirm_not_sent, OPERATOR, WRITER, "req-1",
                                                               entry.action_id) == "dispatched"
    assert journal.get(entry.action_id) == entry and journal.releases() == ()
    if state in (S.UNKNOWN_WRITE, S.ACKNOWLEDGED_UNVERIFIED, S.RECONCILIATION_REQUIRED, S.PARTIALLY_COMPLETED):
        journal.reconcile(entry.action_id, S.FAILED, by="someone")          # "it did not happen": it was still sent
        assert why_not(release, agent) == "dispatched"


def test_one_sent_write_holds_the_whole_request():
    store, journal = Store(), MemoryJournal()
    app(store, journal, TWO_WRITES, lambda principal, asked: asked.step_number == 1).run(request_id="req-1")
    assert len(store.puts) == 1 and why_not(release, desk(store, journal)) == "dispatched"


@pytest.mark.parametrize("how", ["in_place", "open_elsewhere"])
def test_a_write_that_was_never_sent_but_may_exist_is_not_released(how):
    store, journal = Store(put="ack_lost", get="crash"), MemoryJournal()
    App(use(put()), DONE, store=store, journal=journal).run(request_id="other" if how == "open_elsewhere" else "")
    store.how_put, store.how_get = "ok", "ok" if how == "in_place" else "crash"
    App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    (entry,) = entries(journal)
    assert entry.dispatched_at is None and entry.error_class in ("in_place", "reconciliation_required")
    agent = desk(store, journal)
    assert why_not(release, agent) == "effect_may_exist"
    assert why_not(agent.confirm_not_sent, OPERATOR, WRITER, "req-1", entry.action_id) == "effect_may_exist"


# ------------------------------------------------------------------------------------------------ after a crash
def _run_and_be_killed_as_the_caller(path, marks, where):
    """test_intent_identity's killed run, made by this file's caller, in this file's application."""
    test_write_truth.WRITER = WRITER
    test_intent_identity.App = App                 # in the killed process only
    _run_and_be_killed(path, marks, where)


def killed(path, *args, module="test_release", function="_run_and_be_killed_as_the_caller"):
    code = f"import sys; from {module} import {function} as run; run(*sys.argv[1:])"
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(Path(__file__).parent), *(p for p in sys.path if p)]))
    done = subprocess.run([sys.executable, "-B", "-c", code, str(path), *args], env=env, capture_output=True, timeout=60)
    assert done.returncode == 9, done.stderr.decode(errors="replace")[-2000:]


@pytest.mark.parametrize("where", ["reserved", "asking", "approved"])
def test_a_killed_process_releases_nothing_until_a_person_has_looked(tmp_path, where):
    file, store = tmp_path / "journal.json", Store()
    killed(file, str(tmp_path / "asked"), where)
    with FileJournal(file) as journal:
        assert journal.releases() == ()                                       # the restart releases nothing
        agent = desk(store, journal)
        (entry,) = view(agent).entries
        assert view(agent).why == "reconciliation_required_first"
        assert why_not(release, agent) == "reconciliation_required_first"
        assert why_not(agent.confirm_not_sent, OWNER, WRITER, "req-1", entry.action_id) == "not_authorized"
        found = agent.confirm_not_sent(OPERATOR, WRITER, "req-1", entry.action_id)
        assert found.current_state == S.CANCELLED and ("person", "ops") in found.evidence and found.dispatched_at is None
        assert agent.confirm_not_sent(OPERATOR, WRITER, "req-1", entry.action_id) == found       # said already
        assert journal.releases() == ()                                       # a finding releases nothing by itself
        release(agent, reason="not_sent_confirmed")
    with FileJournal(file) as journal:
        again = app(store, journal, one_write("b")).run(request_id="req-1")
    assert again.completion == Completion.COMPLETED and store.puts == [("b", "hello")]


def test_a_process_killed_while_sending_is_never_released(tmp_path):
    file = tmp_path / "journal.json"
    killed(file, str(tmp_path / "asked"), "sending")
    with FileJournal(file) as journal:
        agent = desk(Store(), journal)
        (entry,) = view(agent).entries
        assert why_not(release, agent) == "dispatched"
        assert why_not(agent.confirm_not_sent, OPERATOR, WRITER, "req-1", entry.action_id) == "dispatched"


def _release_and_be_killed(path, where):
    """In its own process: a release that is killed before or after its one write reaches the disk."""
    class Killed(FileJournal):
        @staticmethod
        def _replace(source, target):
            releasing = b'"releases"' in Path(source).read_bytes()
            if releasing and where == "before":
                os._exit(9)
            FileJournal._replace(source, target)
            if releasing and where == "after":
                os._exit(9)

    with Killed(path) as journal:
        release(desk(Store(), journal))


@pytest.mark.parametrize("where,done", [("before", 0), ("after", 1)])
def test_a_process_killed_during_release_leaves_all_of_it_or_none(tmp_path, where, done):
    file = tmp_path / "journal.json"
    with FileJournal(file) as journal:
        turned_down(Store(), journal)
    killed(file, where, module="test_release", function="_release_and_be_killed")
    with FileJournal(file) as journal:
        assert len(journal.releases()) == done
        record = release(desk(Store(), journal))                               # asking again is safe either way
        assert journal.releases() == (record,)


def _give_up_and_be_killed(path):
    """In its own process: a turned-down write is on record, and the process dies before its run is closed."""
    class Killed(FileJournal):
        def close_run(self, run_id, **what):
            os._exit(9)

    with Killed(path) as journal:
        turned_down(Store(), journal)


def test_a_run_cut_off_after_it_gave_the_write_up_still_needs_a_finding(tmp_path):
    file = tmp_path / "journal.json"
    killed(file, module="test_release", function="_give_up_and_be_killed")
    with FileJournal(file) as journal:
        agent = desk(Store(), journal)
        (entry,) = view(agent).entries
        assert entry.current_state == S.REFUSED and why_not(release, agent) == "reconciliation_required_first"
        found = agent.confirm_not_sent(OPERATOR, WRITER, "req-1", entry.action_id)
        assert (found.current_state, found.error_class) == (S.REFUSED, entry.error_class)     # it stays what it was
        assert ("person", "ops") in found.evidence and journal.releases() == ()
        release(agent, reason="not_sent_confirmed")
    with FileJournal(file) as journal:
        assert len(journal.releases()) == 1 and entries(journal) == ()


def test_no_finding_is_recorded_while_the_run_is_open():
    store, journal, seen = Store(), MemoryJournal(), {}

    def approve(*_):
        agent = desk(store, journal)
        (entry,) = view(agent).entries
        seen["why"] = why_not(agent.confirm_not_sent, OPERATOR, WRITER, "req-1", entry.action_id)
        seen["unchanged"] = journal.get(entry.action_id) == entry
        return True

    app(store, journal, approver=approve).run(request_id="req-1")
    assert seen == {"why": "run_still_running", "unchanged": True} and store.puts == [("a", "hello")]


# ------------------------------------------------------------------------------------------------ the record
def test_release_adds_a_record_and_changes_no_entry(tmp_path):
    file, store = tmp_path / "journal.json", Store()
    with FileJournal(file) as journal:
        turned_down(store, journal)
        before = journal.snapshot(), journal.run_snapshot()
        assert json.loads(file.read_bytes())["version"] == 3 and "releases" not in json.loads(file.read_bytes())["body"]
        first = release(desk(store, journal))
        assert (journal.snapshot(), journal.run_snapshot()) == before
        assert json.loads(file.read_bytes())["version"] == 4
    with FileJournal(file) as journal:
        assert journal.releases() == (first,)
        turned_down(store, journal, "b")
        second = release(desk(store, journal), generation=1)
        assert journal.releases() == (first, second) and journal.releases(key_of(journal)) == (first, second)
        app(store, journal, one_write("c")).run(request_id="req-1")
    with FileJournal(file) as journal:
        assert journal.releases() == (first, second) and len(journal.snapshot()) == 3


def test_releasing_twice_changes_nothing_more():
    store, journal = Store(), MemoryJournal()
    turned_down(store, journal)
    agent, out, start = desk(store, journal), [], threading.Barrier(8)

    def go():
        start.wait()
        out.append(release(agent))

    threads = [threading.Thread(target=go) for _ in range(8)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert len(out) == 8 and len(set(out)) == 1 and journal.releases() == (out[0],)
    assert release(agent, reason="approval_denied") == out[0]                  # the first account of it stands


def test_a_late_repeat_does_not_release_what_was_reserved_since():
    store, journal = Store(), MemoryJournal()
    turned_down(store, journal)
    agent = desk(store, journal)
    first = release(agent)
    turned_down(store, journal, "b")
    assert release(agent, generation=0) == first and len(journal.releases()) == 1
    assert view(agent).generation == 1 and [e.target for e in view(agent).entries] == ["note b"]
    assert why_not(release, agent, generation=2) == "unknown_generation"


def test_a_release_that_can_not_be_written_did_not_happen(tmp_path, monkeypatch):
    file = tmp_path / "journal.json"
    with FileJournal(file) as journal:
        turned_down(Store(), journal)
        agent, before = desk(Store(), journal), file.read_bytes()

        def full(*_):
            raise OSError("full")

        monkeypatch.setattr(FileJournal, "_replace", staticmethod(full))
        with pytest.raises(OSError):
            release(agent)
        monkeypatch.undo()
        assert journal.releases() == () and len(entries(journal)) == 1 and file.read_bytes() == before
        record = release(agent)                                             # once it can be written, it is
        assert journal.releases() == (record,) and entries(journal) == ()


# ------------------------------------------------------------------------------------------------ races
def test_release_and_reserve_exclude_each_other():
    seen = {}

    class Slow(MemoryJournal):
        def _commit(self, rows, runs, releases=None):
            if releases is not None:                                    # the release is being written
                other = threading.Thread(target=lambda: seen.setdefault("reserved", self.reserve(
                    intent_key="other", run_id="r2", principal_id="writer", tool_name="put", operation="update",
                    target="note b", request_key=key_of(self))))
                other.start()
                other.join(0.3)
                seen["waited"], seen["thread"] = other.is_alive(), other
            super()._commit(rows, runs, releases)

    journal = Slow()
    turned_down(Store(), journal)
    release(desk(Store(), journal))
    seen["thread"].join(10)
    assert seen["waited"] and seen["reserved"].approval_state == "pending_approval"      # it saw the release, whole


def test_a_dispatch_and_a_release_can_not_both_win():
    journal = MemoryJournal()
    journal.open_run("r1", request_key="k")
    entry = journal.request(intent_key="i", run_id="r1", principal_id="writer", tool_name="put", operation="update",
                            target="note a", request_key="k")
    assert why_not(journal.release, "k", request_id="req-1", generation=0, reason="user_cancelled", by="writer") == (
        "run_still_running")
    journal.dispatch(entry.action_id)
    assert why_not(journal.release, "k", request_id="req-1", generation=0, reason="user_cancelled", by="writer") == (
        "dispatched")
    assert journal.get(entry.action_id).current_state == S.DISPATCHED and journal.releases() == ()


def test_release_racing_new_runs_never_lets_a_second_write_through():
    for _ in range(25):
        store, journal = Store(), MemoryJournal()
        turned_down(store, journal)
        agent, start = desk(store, journal), threading.Barrier(5)

        def releaser():
            start.wait()
            for _ in range(200):
                try:
                    return release(agent)
                except ReleaseRefused:
                    time.sleep(0.001)

        def writer(key):
            start.wait()
            app(store, journal, one_write(key), ScriptedApprover(True)).run(request_id="req-1")

        threads = [threading.Thread(target=releaser)] + [threading.Thread(target=writer, args=(key,)) for key in "bcbc"]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert len(store.puts) <= 1 and len(journal.releases()) <= 1
        assert all(journal.get(action).dispatched_at is None for record in journal.releases()
                   for action, *_ in record.entries)


# ------------------------------------------------------------------------------------------------ who may
def test_release_is_off_until_the_application_names_a_permission():
    store, journal = Store(), MemoryJournal()
    turned_down(store, journal)
    closed = app(store, journal, release_permission="", operator_permission="").agent
    assert why_not(release, closed) == "not_authorized" and why_not(release, closed, actor=OPERATOR) == "not_authorized"


@pytest.mark.parametrize("actor", [None, WRITER, Member("someone", frozenset({"release"})),
                                   Member("writer", frozenset())])
def test_release_is_refused_without_the_permission(actor):
    store, journal = Store(), MemoryJournal()
    run = app(store, journal, approver=ScriptedApprover(False))
    run.run(request_id="req-1")
    assert why_not(release, run.agent, actor=actor) == "not_authorized" and journal.releases() == ()
    assert why_not(view, run.agent, actor=actor) == "not_authorized"
    assert run.sink.of_type(events.AUTHZ_DENIED)


def test_an_operator_may_release_another_callers_request_in_their_own_tenant_only():
    store, journal = Store(), MemoryJournal()
    caller = Member("writer", frozenset({"read", "write"}))
    run = app(store, journal, approver=ScriptedApprover(False))
    run.agent.run(caller, TASK, request_id="req-1")

    def as_(actor):
        return run.agent.release_request(actor, caller, "req-1", generation=0, reason="approval_denied")

    assert why_not(as_, Member("ops", frozenset({"operate"}), "t2")) == "not_authorized"
    untenanted = Principal("ops", frozenset({"operate"}))
    assert why_not(as_, untenanted) == "not_authorized"                                 # no tenant is not this tenant
    assert why_not(as_, Member("writer", frozenset({"release"}), "t2")) == "not_authorized"
    assert as_(Member("ops", frozenset({"operate"}))).by == "ops"


@pytest.mark.parametrize("change", [{"reason": "because"}, {"generation": -1}, {"generation": True}, {"generation": "0"},
                                    {"request_id": ""}])
def test_a_release_says_what_it_means_in_fixed_words(change):
    store, journal = Store(), MemoryJournal()
    turned_down(store, journal)
    assert why_not(release, desk(store, journal), **change) == "bad_request" and journal.releases() == ()


def test_an_action_of_another_request_can_not_be_confirmed_through_this_one():
    store, journal = Store(), MemoryJournal()
    turned_down(store, journal)
    (entry,) = entries(journal)
    agent = desk(store, journal)
    assert why_not(agent.confirm_not_sent, OPERATOR, WRITER, "req-2", entry.action_id) == "not_held"
    assert why_not(agent.confirm_not_sent, OPERATOR, WRITER, "req-1", "no-such-id") == "not_held"


# ------------------------------------------------------------------------------------------------ the journal and the file
def rewrite(file, change):
    """The file with `change` made to it and the checksum made right again."""
    import hashlib
    document = json.loads(file.read_bytes())
    change(document)
    document["sha256"] = hashlib.sha256(_canonical(document["body"])).hexdigest()
    file.write_bytes(_canonical(document))


@pytest.mark.parametrize("change", [
    lambda d: d.update(version=1),                                                     # releases in an old-format file
    lambda d: d["body"].pop("releases"),
    lambda d: d["body"]["releases"][0].update(generation=3),
    lambda d: d["body"]["releases"].append(dict(d["body"]["releases"][0])),             # one generation twice
    lambda d: d["body"]["releases"][0].pop("reason"),
    lambda d: d["body"]["actions"].clear(),                                            # released entries that are gone
    lambda d: d["body"]["actions"][0].update(dispatched_at=1.0),                       # a release of a sent write
    lambda d: d["body"]["actions"][0].update(current_state="requested"),               # of one that was not given up
    lambda d: d["body"]["actions"][0].update(request_key="of another request"),
    lambda d: d["body"]["releases"][0].update(intent_keys=["another intent"]),
    lambda d: d["body"]["releases"][0].update(reason="because"),
    lambda d: d["body"]["releases"][0].update(event="something_else"),
])
def test_a_release_record_that_does_not_fit_keeps_the_journal_shut(tmp_path, change):
    file = tmp_path / "journal.json"
    with FileJournal(file) as journal:
        turned_down(Store(), journal)
        release(desk(Store(), journal))
    rewrite(file, change)
    before = file.read_bytes()
    with pytest.raises(JournalCorrupt):
        FileJournal(file)
    assert file.read_bytes() == before


@pytest.mark.parametrize("missing", ["reservation", "release", "releases", "confirm_not_sent"])
def test_a_journal_that_can_not_release_is_refused_where_release_is_on(missing):
    journal = MemoryJournal()
    setattr(journal, missing, None)
    VerificationPolicy(journal=journal)                                          # release is off: nothing is needed
    with pytest.raises(ValueError):
        VerificationPolicy(journal=journal, release_permission="release")
    with pytest.raises(ValueError):
        VerificationPolicy(journal=journal, operator_permission="operate")
    with pytest.raises(ValueError):
        VerificationPolicy(journal=MemoryJournal(), release_permission=None)


def test_a_refusal_is_a_journal_error():
    assert issubclass(ReleaseRefused, JournalError) and ReleaseRefused("dispatched").why == "dispatched"


# ------------------------------------------------------------------------------ a second run of a request that is waiting
def click_twice(store, journal, end="denied"):
    """A second run of the request arrives while the first waits for a person. It is turned away, and its entry stays on
    record beside the first's. The first then ends with nothing sent."""
    cancelled = []

    def approve(*_):
        app(store, journal).run(request_id="req-1")
        if end == "cancelled":
            cancelled.append(True)
        return end == "cancelled"

    app(store, journal, approver=approve).run(request_id="req-1", cancel=lambda: bool(cancelled))


@pytest.mark.parametrize("end,given_up,reason", [("denied", S.REFUSED, "approval_denied"),
                                                 ("cancelled", S.CANCELLED, "user_cancelled")])
def test_a_release_after_a_second_run_was_turned_away_leaves_a_journal_that_opens(tmp_path, end, given_up, reason):
    file, store = tmp_path / "journal.json", Store()
    with FileJournal(file) as journal:
        click_twice(store, journal, end)
        assert [(e.current_state, e.approval_state == "not_asked") for e in entries(journal)] == [
            (given_up, False), (S.RECONCILIATION_REQUIRED, True)]
        record = release(desk(store, journal), reason=reason)
        assert [state for _id, state, _approval in record.entries] == [given_up, S.RECONCILIATION_REQUIRED]
    with FileJournal(file) as journal:
        assert journal.releases() == (record,) and entries(journal) == () and store.puts == []
        again = app(store, journal, approver=ScriptedApprover(True)).run(request_id="req-1")
    assert again.completion == Completion.COMPLETED and store.puts == [("a", "hello")]


def _click_twice_and_be_killed(path):
    """In its own process: the second run is turned away while the first waits, and the process dies there."""
    store = Store()
    with FileJournal(path) as journal:
        def approve(*_):
            app(store, journal).run(request_id="req-1")
            os._exit(9)

        app(store, journal, approver=approve).run(request_id="req-1")


def test_a_release_after_a_crash_with_a_turned_away_run_leaves_a_journal_that_opens(tmp_path):
    file = tmp_path / "journal.json"
    killed(file, module="test_release", function="_click_twice_and_be_killed")
    with FileJournal(file) as journal:
        agent = desk(Store(), journal)
        waiting, turned_away = view(agent).entries
        assert (waiting.current_state, turned_away.current_state) == (S.REQUESTED, S.RECONCILIATION_REQUIRED)
        agent.confirm_not_sent(OPERATOR, WRITER, "req-1", waiting.action_id)
        record = release(agent, reason="not_sent_confirmed")
    with FileJournal(file) as journal:
        assert journal.releases() == (record,) and entries(journal) == ()


def test_two_threads_on_one_request_and_then_a_release_leave_a_journal_that_opens(tmp_path):
    file, store = tmp_path / "journal.json", Store()
    asked, answer = threading.Event(), threading.Event()

    def approve(*_):
        asked.set()
        answer.wait(20)
        return False

    with FileJournal(file) as journal:
        first = threading.Thread(target=lambda: app(store, journal, approver=approve).run(request_id="req-1"))
        first.start()
        try:
            assert asked.wait(20)
            app(store, journal).run(request_id="req-1")                              # the second click
        finally:
            answer.set()
            first.join(20)
        record = release(desk(store, journal), reason="approval_denied")
        assert len(record.entries) == 2
    with FileJournal(file) as journal:
        assert journal.releases() == (record,)
    assert store.puts == []


class Died(BaseException):
    """The process, as far as its journal file goes: this save and every later one is not made."""


def dying_at(save):
    class Dying(FileJournal):
        saves = 0

        def _commit(self, *args, **kwargs):
            Dying.saves += 1
            if Dying.saves >= save:
                raise Died()
            super()._commit(*args, **kwargs)

    return Dying


def test_a_death_at_any_save_of_a_double_click_and_its_release_leaves_a_journal_that_opens(tmp_path):
    for save in range(1, 50):
        file, store = tmp_path / f"journal-{save}.json", Store()
        dying = dying_at(save)
        journal = dying(file)
        try:
            click_twice(store, journal)
            release(desk(store, journal), reason="approval_denied")
        except Died:
            pass
        finally:
            journal.close()
        with FileJournal(file) as journal:                              # the next process: a person looks, then releases
            agent = desk(store, journal)
            for entry in view(agent).entries:
                try:
                    agent.confirm_not_sent(OPERATOR, WRITER, "req-1", entry.action_id)
                except ReleaseRefused:
                    pass
            if view(agent).releasable:
                release(agent, generation=view(agent).generation, reason="not_sent_confirmed")
        FileJournal(file).close()
        assert store.puts == []
        if dying.saves < save:                                          # nothing was left to die in
            break
    assert 5 < save < 49


def interrupted_at(stop, code, action):
    """Run `action` with a KeyboardInterrupt raised before the `stop`th instruction `code` runs. False when it runs fewer. A
    signal is looked at only between some instructions, and which ones differs from version to version: this tries them all."""
    reached = 0

    def inside(frame, event, arg):
        nonlocal reached
        if event == "opcode":
            reached += 1
            if reached == stop:
                raise KeyboardInterrupt
        return inside

    def outside(frame, event, arg):
        if frame.f_code is not code:
            return None
        frame.f_trace = inside                  # 3.13 and later need the tracer on the frame before the next line takes
        frame.f_trace_opcodes = True
        return inside

    before = sys.gettrace()
    sys._getframe().f_trace_opcodes = True      # 3.12 reports instructions only if a frame has asked as the tracer is set
    sys.settrace(outside)
    try:
        action()
    except KeyboardInterrupt:
        return True
    finally:
        sys.settrace(before)
    return False


def test_an_interrupt_anywhere_in_release_leaves_a_journal_that_opens(tmp_path):
    """The process catches the Ctrl+C, goes on with the same journal and releases again. A release that had reached the list of
    releases and not the entries it names was written twice then, and the file could not be opened."""
    first = tmp_path / "first.json"
    with FileJournal(first) as journal:
        turned_down(Store(), journal)
        key = key_of(journal)
    ask = dict(request_id="req-1", reason="approval_denied", by="writer")
    for stop in itertools.count(1):
        file = tmp_path / f"journal-{stop}.json"
        file.write_bytes(first.read_bytes())
        with FileJournal(file) as journal:
            if not interrupted_at(stop, MemoryJournal.release.__code__, lambda: journal.release(key, generation=0, **ask)):
                break
            found = journal.reservation(key)
            assert bool(found.entries) != bool(journal.releases(key)), stop             # in memory whole, or not at all
            if found.releasable:
                journal.release(key, generation=found.generation, **ask)
        with FileJournal(file) as journal:
            assert len(journal.releases(key)) == 1 and journal.request_entries(key) == (), stop
    assert stop > 50                                                    # the instructions were in fact stepped through


def test_a_release_that_would_not_read_back_is_never_written(tmp_path, monkeypatch):
    """What may be released and what the file is read by are two rules. Should they ever part, the release fails and the file
    stays as it was."""
    file, store = tmp_path / "journal.json", Store()
    with FileJournal(file) as journal:
        app(store, journal).run(request_id="req-1")                                  # sent: never to be released
        before = file.read_bytes()
        monkeypatch.setattr(journal_module, "_keeps_the_id", lambda record: "")      # a hole in the first rule
        with pytest.raises(JournalError, match="does not fit its entries"):
            release(desk(store, journal))
        assert journal.releases() == () and file.read_bytes() == before and len(entries(journal)) == 1
    FileJournal(file).close()


APPROVALS = ("not_required", "pending_approval", "approved", "denied", "stale", "no_approver", "not_asked")


def read_back(journal):
    """What the next process would make of what this one holds: through the loader a file goes through."""
    saved = json.loads(json.dumps([journal.snapshot(), journal.run_snapshot(),
                                   [dataclasses.asdict(r) for r in journal.releases()]]))
    return MemoryJournal(saved[0], runs=saved[1], releases=saved[2])


@pytest.mark.parametrize("state", sorted(WriteState.ALL))
def test_whatever_release_accepts_can_be_read_back(state):
    for approval, sent, error in itertools.product(APPROVALS, (False, True), ("", "reconciliation_required")):
        first = MemoryJournal()
        first.open_run("r1", request_key="k")
        first.request(intent_key="i", run_id="r1", principal_id="writer", tool_name="put", operation="update",
                      target="note a", request_key="k")
        first.close_run("r1", stop="done")
        rows = first.snapshot()
        rows[0].update(current_state=state, approval_state=approval, error_class=error, dispatched_at=1.0 if sent else None,
                       evidence=[["person", "ops"]] if state == S.VERIFIED else [])
        journal = MemoryJournal(rows, runs=first.run_snapshot())
        if journal.reservation("k").releasable:
            journal.release("k", request_id="req-1", generation=0, reason="approval_denied", by="writer")
            assert read_back(journal).releases() == journal.releases(), (approval, sent, error)


@pytest.mark.parametrize("change", [
    {"approval_state": "approved"},                      # not reconciled, and not one that was turned away
    {"dispatched_at": 1.0},
    {"current_state": "requested"},
    {"current_state": "unknown_write"},
    {"current_state": "failed"},
], ids=["asked", "sent", "requested", "unknown", "failed"])
def test_no_other_unreconciled_entry_passes_for_a_turned_away_one(tmp_path, change):
    file = tmp_path / "journal.json"
    with FileJournal(file) as journal:
        click_twice(Store(), journal)
        release(desk(Store(), journal), reason="approval_denied")
    FileJournal(file).close()                                                        # as written, it opens
    rewrite(file, lambda d: d["body"]["actions"][1].update(change))
    before = file.read_bytes()
    with pytest.raises(JournalCorrupt):
        FileJournal(file)
    assert file.read_bytes() == before


# ------------------------------------------------------------------------- what was released keeps state and approval
def released_after_two_clicks(store, journal):
    click_twice(store, journal)
    release(desk(store, journal), reason="approval_denied")
    return journal.snapshot()


@pytest.mark.parametrize("state", sorted(WriteState.ALL))
def test_a_released_entry_is_never_changed(tmp_path, state):
    file = tmp_path / "journal.json"
    proof = {"readback": "passed", "evidence": (("readback", "passed"),)} if state == S.VERIFIED else {}
    with FileJournal(file) as journal:
        rows = released_after_two_clicks(Store(), journal)
        before, accepted = file.read_bytes(), []
        for row, approval in itertools.product(rows, ("", "granted", "denied")):
            try:
                journal.settle(row["action_id"], state, approval_state=approval, **proof)
            except JournalError:
                continue
            accepted.append((row["current_state"], approval))
        assert accepted == [] and file.read_bytes() == before and journal.snapshot() == rows
    with FileJournal(file) as journal:
        assert len(journal.releases()) == 1


def test_no_other_call_changes_a_released_entry_either(tmp_path):
    file = tmp_path / "journal.json"
    with FileJournal(file) as journal:
        rows = released_after_two_clicks(Store(), journal)
        before = file.read_bytes()
        for row in rows:
            with pytest.raises(JournalError):
                journal.reconcile(row["action_id"], S.FAILED, by="ann")
            with pytest.raises(JournalError):
                journal.confirm_not_sent(row["action_id"], request_key=row["request_key"], by="ann")
            with pytest.raises(JournalError):
                journal.dispatch(row["action_id"])
        assert file.read_bytes() == before
        for row in rows:
            journal.claim(row["action_id"], "noted")             # still rewritten: a release does not name the sentence
    with FileJournal(file) as journal:
        assert len(journal.releases()) == 1


def test_a_release_of_a_later_generation_with_turned_away_runs_opens(tmp_path):
    file, store = tmp_path / "journal.json", Store()
    with FileJournal(file) as journal:
        for generation in range(3):
            click_twice(store, journal)
            release(desk(store, journal), generation=generation, reason="approval_denied")
    with FileJournal(file) as journal:
        assert [r.generation for r in journal.releases()] == [0, 1, 2] and store.puts == []


def test_nothing_is_sent_once_close_is_called(tmp_path):
    file, store = tmp_path / "journal.json", Store()
    journal, asked = FileJournal(file), []

    def approve(*_):
        asked.append(True)
        journal.close()
        return True

    result = app(store, journal, approver=approve).run(request_id="req-1")
    assert asked and store.puts == [] and result.completion != Completion.COMPLETED
    with FileJournal(file) as again:
        assert [r["dispatched_at"] for r in again.snapshot()] == [None]


def test_a_release_after_a_run_turned_away_at_dispatch_opens(tmp_path):
    file, store = tmp_path / "journal.json", Store()
    with FileJournal(file) as journal:
        def approve(*_):                               # an unplanned agent asks nobody: it is stopped at the send itself
            App(use(put()), DONE, store=store, journal=journal, **POLICY).run(request_id="req-1")
            return False

        app(store, journal, approver=approve).run(request_id="req-1")
        states = [(e.current_state, e.approval_state) for e in entries(journal)]
        assert (S.RECONCILIATION_REQUIRED, "not_asked") in states, states
        release(desk(store, journal), reason="approval_denied")
    with FileJournal(file) as journal:
        assert len(journal.releases()) == 1 and store.puts == []
