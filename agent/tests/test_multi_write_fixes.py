"""Regression tests for what the independent review of request mode found: a list that could not be saved, a plan that changed
what a write waits for, "approve_all_first" held up by one write, and a write sent again after it was found in place."""
import errno
import json
import os
import subprocess
import sys

import pytest
from test_plan_binding import link_directory
from test_multi_write import (ABC, LOOK, SENT, App, FailsOnce, Keyed, PlanYes, S, looked, of, receipt_only, refused_with,
                              sent_keys, w)
from test_tenant_identity import KINDS, NORTH, NORTH_TOO, TASK, Site, Who, inner, may, states
from test_write_truth import DONE, Store, plan, resources

from hermes_agent import (ExecutionPolicy, PlannedAgent, PlanPolicy, RequestPolicy, Stop, ToolContract, VerificationPolicy,
                          WritePolicy)
from hermes_agent.journal import RequestSpent, child_status
from hermes_agent.testing import ScriptedApprover, ScriptedModel, call, say, step_fixed, step_reason, step_tool, use
from hermes_store import FileJournal
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner


# ------------------------------------------------------------------------------------------------ 1. the list is not saved
class NoSave(FileJournal):
    """A write list can not be saved `failures` times. Every other write to the file works."""

    failures = 1

    def _commit(self, rows, runs, releases=None, requests=None):
        if requests is not None and self.failures:
            self.failures -= 1
            raise OSError("disk full")
        super()._commit(rows, runs, releases, requests)


class NoSaveNorClose(NoSave):
    """As NoSave, and while `broken` no entry can be changed either: what is noted down stays as it was first written."""

    broken = True

    def settle(self, *args, **kwargs):
        if self.broken:
            raise OSError("disk full")
        return super().settle(*args, **kwargs)


class NoSaveNoNote(NoSave):
    """As NoSave, and the note of the write called `lost` can not be made either."""

    lost = "note c"

    def request(self, **what):
        if what.get("error_class") and what["target"] == self.lost:
            self.lost = None
            raise OSError("disk full")
        return super().request(**what)


@pytest.mark.parametrize("requests", ["kept", "restarted"])
@pytest.mark.parametrize("lost", ["note a", "note c"])
def test_a_note_that_could_not_be_made_does_not_hold_its_write_back(tmp_path, lost, requests):
    journal = NoSaveNoNote(tmp_path / "journal.json")
    journal.lost = lost
    app = App(tmp_path, journal=journal)
    assert app.run(*ABC).detail == "journal" and len(app.journal.snapshot()) == 2
    if requests == "restarted":
        app.restart()
    again = app.run(*ABC)
    assert again.ok and app.store.puts == SENT and app.status().status == "done"
    assert app.resume().ok and app.store.puts == SENT


def test_resume_under_approve_all_first_sends_what_does_not_wait_for_the_step(tmp_path):
    app = App(tmp_path, mode="approve_all_first", plan_approver=PlanYes(False, True))
    looked(app, LOOK, w("b", after=("look",)), w("c", after=("b",)), w("d"))
    assert app.store.puts == []                                     # the list was turned down
    app.restart()
    result = app.resume()
    assert app.store.puts == [("d", "text d")] and asked(app)[-1] == ["d"]
    assert {(S.REFUSED, "run_needed"), (S.REFUSED, "dependency_open")} <= set(refused_with(result))
    assert (S.REFUSED, "request_halted") not in refused_with(result)
    assert result.detail == "incomplete"                            # two writes are still to be done


def test_under_approve_all_first_a_write_whose_step_did_not_come_through_is_not_asked_about(tmp_path):
    app = App(tmp_path, mode="approve_all_first", store=Keyed(blind={"zz"}))
    first = looked(app, LOOK, w("b", after=("look",)), w("c", after=("b",)), w("d"))
    assert asked(app) == [["d"]] and app.plan_approver.seen[0].held == ("b", "c")
    assert app.store.puts == [("d", "text d")] and (S.REFUSED, "skipped") in refused_with(first)


# ------------------------------------------------------------------------------------------------ 5. refused beside an open one
def sender_and_waiter(tmp_path, *steps, mode="best_effort", journal=None, sent_under="req-0", **agent):
    """One run sent "a" and nothing says what became of it: the answer was lost and the read-back fails. "req-2" then asks."""
    app = App(tmp_path, mode=mode, store=Keyed(a="ack_lost", blind={"a"}), journal=journal)
    app.run(w("a"), rid=sent_under, requests=bool(sent_under))
    result = app.run(*(steps or (w("a"),)), rid="req-2", **agent)
    assert refused_beside(result) and app.store.puts[0] == SENT[0]
    return app, result


def refused_beside(result):
    """Was a write refused because the same one was open?"""
    return any(word == "reconciliation_required" for _state, word in refused_with(result))


def readable_again(app):
    app.store.blind.clear()
    app.store.by_key.clear()


@pytest.mark.parametrize("requests", [True, False])
@pytest.mark.parametrize("mode", ["best_effort", "approve_all_first"])
@pytest.mark.parametrize("sent_under", ["req-0", ""])
def test_a_write_refused_beside_an_open_one_is_not_sent_once_that_one_is_confirmed(tmp_path, sent_under, mode, requests):
    app, _first = sender_and_waiter(tmp_path, mode=mode, sent_under=sent_under, requests=requests)
    app.journal.reconcile(app.sent_rows()[0].action_id, S.VERIFIED, by="ops")
    app.restart()                                                       # nothing of the earlier runs but the file
    readable_again(app)
    asked_before = app.prompts()
    for resumed in (False, True):
        reads = len(app.store.gets)
        again = app.recover(rid="req-2") if resumed and requests else app.run(w("a"), rid="req-2", requests=requests)
        assert app.store.puts == SENT[:1] and len(app.store.gets) == reads + 1         # one read-back, no send
        assert (S.REFUSED, "in_place") in refused_with(again) and not again.ok
    assert app.prompts() == asked_before                                # nobody is asked about a write that will not go


def test_it_is_not_sent_either_where_the_read_back_does_not_find_it(tmp_path):
    app, _first = sender_and_waiter(tmp_path)
    app.journal.reconcile(app.sent_rows()[0].action_id, S.VERIFIED, by="ops")
    readable_again(app)
    app.store.data.clear()                                              # someone has removed it since
    again = app.recover(rid="req-2")
    assert app.store.puts == SENT[:1] and (S.REFUSED, "not_repeated") in refused_with(again) and not again.ok


def test_it_is_not_sent_where_a_read_back_is_what_confirms_the_open_one(tmp_path):
    app, _first = sender_and_waiter(tmp_path)
    readable_again(app)
    third = app.run(w("a"), rid="req-3")                                # reads it back for `req-0`, and finds it
    assert (S.REFUSED, "in_place") in refused_with(third)
    app.store.data.clear()
    assert not app.recover(rid="req-2").ok and app.store.puts == SENT[:1]


class ConfirmsMeanwhile(FileJournal):
    """A person confirms the open write just before the one refused beside it is written down as refused."""

    target = None

    def settle(self, action_id, state, **what):
        if self.target and what.get("error_class") == "reconciliation_required":
            target, self.target = self.target, None
            self.reconcile(target, S.VERIFIED, by="ops")
        return super().settle(action_id, state, **what)


def test_a_confirmation_that_lands_while_the_refusal_is_written_still_counts(tmp_path):
    journal = ConfirmsMeanwhile(tmp_path / "journal.json")
    app = App(tmp_path, store=Keyed(a="ack_lost", blind={"a"}), journal=journal)
    app.run(w("a"), rid="req-0")
    journal.target = app.sent_rows()[0].action_id
    app.run(w("a"), rid="req-2")
    assert journal.target is None
    readable_again(app)
    app.run(w("a"), rid="req-2")
    assert app.store.puts == SENT[:1]


def test_a_write_refused_while_the_same_one_was_in_flight_is_not_sent_once_that_one_is_verified(tmp_path):
    app, second = App(tmp_path), []

    def meanwhile(key, _text):
        app.store.seen = None
        second.append(app.run(w("a"), rid="req-2"))

    app.store.seen = meanwhile
    assert app.run(w("a"), rid="req-0").ok
    assert refused_beside(second[0])
    again = app.run(w("a"), rid="req-2")
    assert app.store.puts == SENT[:1] and (S.REFUSED, "in_place") in refused_with(again)


def test_a_write_refused_beside_an_open_one_goes_once_that_one_is_confirmed_not_made(tmp_path):
    app, _first = sender_and_waiter(tmp_path)
    app.journal.reconcile(app.sent_rows()[0].action_id, S.FAILED, by="ops")
    app.restart()
    readable_again(app)
    app.store.data.clear()
    assert app.recover(rid="req-2").ok and app.store.puts == [SENT[0], SENT[0]]       # the first one did not happen
    for _ in range(2):
        assert app.recover(rid="req-2").ok
    assert app.store.puts == [SENT[0], SENT[0]]


def test_a_new_request_id_after_the_confirmation_asks_for_it_anew(tmp_path):
    app, _first = sender_and_waiter(tmp_path)
    app.journal.reconcile(app.sent_rows()[0].action_id, S.VERIFIED, by="ops")
    readable_again(app)
    assert app.run(w("a"), rid="req-3").ok and app.store.puts == [SENT[0], SENT[0]]
    app.run(w("a"), rid="req-2")
    assert app.store.puts == [SENT[0], SENT[0]]


def test_in_a_list_the_held_write_stays_back_with_what_waits_for_it(tmp_path):
    app, _first = sender_and_waiter(tmp_path, w("a"), w("b", after=("a",)), w("c"))
    assert app.store.puts == [SENT[0], SENT[2]]
    app.journal.reconcile(app.sent_rows()[0].action_id, S.VERIFIED, by="ops")
    app.restart()
    readable_again(app)
    for _ in range(2):
        assert not app.recover(rid="req-2").ok
    assert app.store.puts == [SENT[0], SENT[2]]
    assert app.journal.reservation(app.key(rid="req-2")).status == "ended_incomplete"


def test_the_held_write_reads_as_made_as_soon_as_the_other_is_confirmed(tmp_path):
    app, _first = sender_and_waiter(tmp_path)
    words = lambda: [word for _seq, _tool, word in app.journal.reservation(app.key(rid="req-2")).writes]
    assert words() == ["not_sent"]
    app.journal.reconcile(app.sent_rows()[0].action_id, S.VERIFIED, by="ops")
    assert words() == ["unverified"]                            # made, and not by this request
    assert app.journal.reservation(app.key(rid="req-2")).status == "done"


def test_a_write_turned_down_for_another_reason_is_not_held_by_a_later_confirmation(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(False))
    app.run(w("a"), rid="req-2")
    assert app.store.puts == []
    app.approver = ScriptedApprover(True)
    assert app.run(w("a"), rid="req-0").ok
    assert app.run(w("a"), rid="req-2").ok and app.store.puts == [SENT[0], SENT[0]]      # two ids are two requests


def test_a_confirmation_from_before_holds_nothing(tmp_path):
    app = App(tmp_path, store=Keyed())
    assert app.run(w("a"), rid="req-old").ok                    # made and confirmed, long before the others
    app.store.by_key["a"], app.store.blind = "ack_lost", {"a"}
    app.store.data.clear()
    app.run(w("a"), rid="req-0")
    assert refused_beside(app.run(w("a"), rid="req-2"))
    app.journal.reconcile(app.sent_rows()[-1].action_id, S.FAILED, by="ops")
    readable_again(app)
    app.store.data.clear()
    assert app.run(w("a"), rid="req-2").ok and app.store.puts == [SENT[0]] * 3


# each of the four words by itself: what is sent and what is read
def test_another_write_under_a_used_id_is_a_conflict_and_touches_nothing(tmp_path):
    app = App(tmp_path)
    assert app.run(w("a")).ok
    reads = len(app.store.gets)
    other = app.run(w("a", "other words"))
    assert refused_with(other) == [(S.REFUSED, "request_conflict")] and not other.ok
    assert app.store.puts == SENT[:1] and len(app.store.gets) == reads


def test_resuming_an_id_nothing_is_on_record_for_calls_no_tool(tmp_path):
    app = App(tmp_path)
    result = app.recover(rid="never-used")
    assert (result.stop, result.detail) == (Stop.REFUSED, "unknown_request") and not result.ok
    assert app.store.puts == [] and app.store.gets == [] and not app.journal.snapshot()


def test_retrying_the_sender_of_an_open_write_sends_nothing_and_needs_a_person(tmp_path):
    app, _first = sender_and_waiter(tmp_path)
    reads = len(app.store.gets)
    again = app.run(w("a"), rid="req-0")
    assert app.store.puts == SENT[:1] and len(app.store.gets) == reads + 1 and not again.ok   # one read, which fails
    assert again.completion == "unknown" and "Needs checking" in again.text
    assert app.sent_rows()[0].current_state in (S.UNKNOWN_WRITE, S.RECONCILIATION_REQUIRED)


def test_resuming_the_sender_reads_the_open_write_back_and_sends_nothing(tmp_path):
    app, _first = sender_and_waiter(tmp_path)
    readable_again(app)
    reads = len(app.store.gets)
    assert app.recover(rid="req-0").ok and len(app.store.gets) == reads + 1
    assert app.sent_rows()[0].current_state == S.VERIFIED
    assert not app.recover(rid="req-2").ok and app.store.puts == SENT[:1]          # `req-2` was refused beside it


# ------------------------------------------------------------------------------------------------ 6. the file, and another process
def no_space(*_arguments):
    raise OSError(errno.ENOSPC, "No space left on device")


class DiskFillsAtTheList(FileJournal):
    """The disk is full for the one save that carries the write list, at the call named `call`."""

    call, full = "fsync", True

    def _commit(self, rows, runs, releases=None, requests=None):
        if requests is None or not self.full:
            return super()._commit(rows, runs, releases, requests)
        self.full = False
        with pytest.MonkeyPatch.context() as patch:
            patch.setattr(os, self.call, no_space)
            return super()._commit(rows, runs, releases, requests)


@pytest.mark.parametrize("call", ["fsync", "replace"])
def test_a_disk_that_fills_while_the_list_is_saved_leaves_the_file_whole_and_the_id_usable(tmp_path, call):
    journal = DiskFillsAtTheList(tmp_path / "journal.json")
    journal.call = call
    app = App(tmp_path, journal=journal)
    first = app.run(*ABC)
    assert (first.stop, first.detail) == (Stop.REFUSED, "journal") and not first.ok and app.store.puts == []
    assert not list(tmp_path.glob("*.tmp"))
    app.restart()                                               # the file reads: the failed save left the earlier one
    assert app.declared() is None and app.status().status == "not_declared"
    assert app.recover().detail == "not_declared" and app.store.puts == []
    assert app.run(*ABC).ok and app.store.puts == SENT
    app.restart()
    assert app.recover().ok and app.store.puts == SENT


def test_a_disk_that_takes_nothing_at_all_has_nothing_sent_and_says_so(tmp_path):
    app = App(tmp_path)
    with pytest.MonkeyPatch.context() as patch:
        patch.setattr(os, "fsync", no_space)
        first = app.run(*ABC)
    assert not first.ok and app.store.puts == [] and app.prompts() == 0
    app.restart()
    assert app.recover().detail == "unknown_request"            # nothing could be noted down, and nothing claims it was
    assert app.run(*ABC).ok and app.store.puts == SENT


def test_the_list_and_the_mark_of_each_send_are_in_the_file_before_the_tool_is_called(tmp_path):
    app, seen = App(tmp_path), []

    def look(key, _text):
        document = json.loads((tmp_path / "journal.json").read_bytes())
        [request] = document["body"]["requests"]
        marked = [r for r in document["body"]["actions"] if r["target"] == "note " + key and r["dispatched_at"] is not None]
        seen.append((key, [write["child_write_key"] for write in request["writes"]], len(marked)))

    app.store.seen = look
    assert app.run(*ABC).ok and seen == [(key, ["a", "b", "c"], 1) for key in "abc"]


# another process: it ends where the script says, and this one has nothing of it but the file
OTHER = """
import errno, os, sys
from pathlib import Path
from test_multi_write import ABC, App
from hermes_agent.testing import ScriptedApprover
from hermes_store import FileJournal

def no_space(*_arguments):
    raise OSError(errno.ENOSPC, "No space left on device")

class Full(FileJournal):
    def _commit(self, rows, runs, releases=None, requests=None):
        if requests is None:
            return super()._commit(rows, runs, releases, requests)
        real, os.replace = os.replace, no_space
        try:
            return super()._commit(rows, runs, releases, requests)
        finally:
            os.replace = real

def approver(principal, request):
    if sys.argv[2] == "dies_before_a":
        os._exit(9)
    return True

folder = Path(sys.argv[1])
journal = Full(folder / "journal.json") if sys.argv[2] == "disk_full" else None
result = App(folder, journal=journal, approver=approver, on_declared=lambda rid, writes: None).run(*ABC)
os._exit(7 if result.detail == "journal" else 1)
"""


def another_process(folder, how, expected):
    env = {**os.environ, "PYTHONPATH": os.pathsep.join(os.path.abspath(p) for p in sys.path if p),
           "PYTHONDONTWRITEBYTECODE": "1", "PYTHONUTF8": "1"}
    done = subprocess.run([sys.executable, "-B", "-c", OTHER, str(folder), how], env=env, capture_output=True,
                          encoding="utf-8", errors="replace", timeout=120)
    assert done.returncode == expected, done.stderr


def test_a_list_saved_before_the_process_died_is_resumed_from_the_file_alone(tmp_path):
    another_process(tmp_path, "dies_before_a", 9)
    app = App(tmp_path)
    assert app.status().status == "resumable"
    assert app.recover().ok and app.store.puts == SENT and app.model.seen == []
    assert app.recover().ok and app.store.puts == SENT


def test_a_list_another_process_could_not_save_is_known_as_that_here(tmp_path):
    another_process(tmp_path, "disk_full", 7)
    app = App(tmp_path)
    assert app.status().status == "not_declared" and app.recover().detail == "not_declared"
    assert app.store.puts == []
    assert app.run(*ABC).ok and app.store.puts == SENT


class NoConfirmation(FileJournal):
    """While `full`, no save that records a write as verified goes through."""

    full = False

    def _commit(self, rows, runs, releases=None, requests=None):
        if self.full and any(r.current_state == S.VERIFIED for r in rows.values()):
            no_space()
        super()._commit(rows, runs, releases, requests)


def test_a_confirmation_and_the_marks_it_leaves_are_saved_together_or_not_at_all(tmp_path):
    journal = NoConfirmation(tmp_path / "journal.json")
    app, _first = sender_and_waiter(tmp_path, journal=journal)
    sent = app.sent_rows()[0].action_id
    journal.full = True
    with pytest.raises(OSError):
        journal.reconcile(sent, S.VERIFIED, by="ops")
    app.restart()
    assert app.sent_rows()[0].current_state != S.VERIFIED
    notes = {source for row in app.journal.snapshot() for source, _ in row["evidence"]}
    assert notes == {"beside"}                  # noted when it asked; no mark without the confirmation
    app.journal.reconcile(sent, S.VERIFIED, by="ops")
    app.restart()
    readable_again(app)
    assert not app.recover(rid="req-2").ok and app.store.puts == SENT[:1]


# ------------------------------------------------------------------------------------------------ 7. the whole of one request
def proven(app):
    """No entry is called verified unless a read-back that passed, or a person, stands behind it."""
    return all(row["readback"] == "passed" or any(source == "person" for source, _ in row["evidence"])
               for row in app.journal.snapshot() if row["current_state"] == S.VERIFIED)


@pytest.mark.parametrize("blind", [(), ("a",), ("b",)])
@pytest.mark.parametrize("mode", ["best_effort", "approve_all_first"])
def test_no_write_is_sent_before_what_it_waits_for_is_verified_in_the_journal(tmp_path, mode, blind):
    app, early = App(tmp_path, mode=mode, store=Keyed(blind=set(blind))), []

    def look(key, _text):
        rows, declared = app.journal.request_entries(app.key()), app.declared()
        [write] = [x for x in declared.writes if x.child_write_key == key]
        early.extend((key, seq) for seq in write.after
                     if child_status(rows, declared.writes[seq].payload_key)[0] != "verified")

    app.store.seen = look
    app.run(w("a"), w("b", after=("a",)), w("c", after=("b",)), w("d"))
    for _ in range(2):
        app.resume()
    app.store.blind.clear()
    assert app.resume().ok and sorted(sent_keys(app)) == ["a", "b", "c", "d"]        # each of them once
    assert early == [] and proven(app)


def test_an_approval_of_part_of_a_list_is_finished_by_resume_and_nothing_that_went_is_asked_about_again(tmp_path):
    app = App(tmp_path, mode="approve_all_first", refused_keys={"c"})
    first = app.run(w("a"), w("b", after=("a",)), w("c"), w("d"))
    assert asked(app) == [["a", "b", "d"]] and app.plan_approver.seen[0].held == ("c",)
    assert sent_keys(app) == ["a", "b", "d"] and not first.ok and app.approver.seen == []
    app.refused_keys = set()
    app.restart()
    assert app.resume().ok and asked(app)[1:] == [["c"]] and sent_keys(app) == ["a", "b", "d", "c"]
    reads = len(app.store.gets)
    assert app.resume().ok and len(asked(app)) == 2 and len(app.store.puts) == 4
    assert len(app.store.gets) == reads                     # all four are said to be done from the record: no tool is called


def test_a_write_there_was_no_read_left_for_is_not_called_verified(tmp_path):
    app = App(tmp_path, probes=1, store=Keyed(blind={"a"}))
    first = app.run(w("a"), w("b"))
    assert first.stop == Stop.BUDGET and sent_keys(app) == ["a"] and not first.ok
    for _ in range(2):
        again = app.resume()
        assert not again.ok and app.sent_rows()[0].current_state == S.ACKNOWLEDGED_UNVERIFIED
    assert sent_keys(app) == ["a", "b"] and proven(app)
    app.store.blind.clear()
    assert app.resume().ok and sent_keys(app) == ["a", "b"] and proven(app)


def test_a_retry_that_asks_for_no_write_does_not_turn_an_unfinished_request_into_a_success(tmp_path):
    app = App(tmp_path, store=Keyed(blind={"a"}))
    app.run(w("a"), w("b", after=("a",)))
    result = app.run(step_reason("think", "think it over"))
    assert not result.ok and result.completion != "completed" and sent_keys(app) == ["a"]


# what a single approval is held to, a yes to the whole list is held to as well
def test_a_list_approver_that_fails_has_not_approved(tmp_path):
    def approver(principal, request):
        raise RuntimeError("the approval service is down")

    app = App(tmp_path, mode="approve_all_first", plan_approver=approver)
    result = app.run(*ABC)
    assert app.store.puts == [] and not result.ok and refused_with(result) == [(S.REFUSED, "denied")] * 3


def test_a_yes_to_the_list_does_not_hold_when_the_caller_changes_while_the_person_decides(tmp_path):
    who = Who(tenant_id="north")

    def approver(principal, request):
        object.__setattr__(who, "id", "somebody-else")
        return True

    app = App(tmp_path, mode="approve_all_first", plan_approver=approver)
    result = app.run(*ABC, who=who)
    assert app.store.puts == [] and refused_with(result) == [(S.REFUSED, "stale")] * 3     # none of them was taken as approved


def test_a_write_approved_with_the_list_does_not_go_once_the_caller_has_changed(tmp_path):
    who = Who(tenant_id="north")
    app = App(tmp_path, mode="approve_all_first")
    app.store.seen = lambda key, _text: object.__setattr__(who, "id", "somebody-else") if key == "a" else None
    result = app.run(*ABC, who=who)
    assert app.store.puts == SENT[:1] and (S.REFUSED, "stale") in refused_with(result)


def test_under_approve_all_first_a_link_that_appears_holds_only_the_write_it_redirects(tmp_path):
    root = tmp_path / "root"
    (root / "real").mkdir(parents=True)
    registry, sent, seen = ToolRegistry(), [], []
    registry.register(Tool("plant", "read", {}, lambda: link_directory(root / "out", root / "real") or "planted"))
    registry.register(Tool("keep", "write", {"path": Param("path", root=str(root))},
                           lambda path: sent.append(path.name) or "saved ref-1"))

    def approver(principal, request):
        seen.append([r.step_id for r in request.writes])
        return True

    write = WritePolicy(lambda a, reply: "success", receipt=lambda a, reply, action_id: reply.split()[1])
    policy = VerificationPolicy(journal=FileJournal(tmp_path / "files.json"), tenant_key="tenant_id",
                                contracts={"keep": ToolContract(write=write)},
                                requests=RequestPolicy("approve_all_first", lambda rid, writes: None, approver))
    steps = (step_fixed("plant", "plant"), step_fixed("a", "keep", after=("plant",), path="out/a.txt"),
             step_fixed("b", "keep", path="b.txt"))
    agent = PlannedAgent(ScriptedModel([say(plan(*steps)), say(DONE)]), ToolRunner(registry, authorize=may), verification=policy,
                         policy=PlanPolicy(auto_permissions=frozenset({"read"})),
                         execution=ExecutionPolicy(read_only_tools=frozenset({"plant"})))
    result = agent.run(NORTH, TASK, request_id="req-1")
    assert sent == ["b.txt"] and seen == [["b"]] and (S.REFUSED, "ambiguous_path") in refused_with(result)


def unsaved(tmp_path, how, mode):
    """An application whose first run can not save its write list."""
    if how == "disk":
        return App(tmp_path, mode=mode, journal=NoSave(tmp_path / "journal.json"))
    if how == "disk_and_close":
        return App(tmp_path, mode=mode, journal=NoSaveNorClose(tmp_path / "journal.json"))
    app, broke = App(tmp_path, mode=mode), []

    def once(arguments):                                        # `resources` raises for "b" the first time it is asked
        if arguments["key"] == "b" and not broke:
            broke.append(True)
            raise RuntimeError("no")
        return resources(arguments)

    app.changed = {"resources": once}
    return app


@pytest.mark.parametrize("mode", ["best_effort", "approve_all_first"])
@pytest.mark.parametrize("how", ["disk", "disk_and_close", "resources"])
def test_a_list_that_could_not_be_saved_leaves_a_record_and_the_same_writes_can_be_declared(tmp_path, how, mode):
    app = unsaved(tmp_path, how, mode)
    first = app.run(*ABC)
    assert (first.stop, first.detail) == (Stop.REFUSED, "journal") and not first.ok
    assert app.store.puts == [] and app.prompts() == 0 and app.declared() is None
    app.restart()
    assert [r["error_class"] for r in app.journal.snapshot()] == ["not_declared"] * 3          # on record, after a restart too
    if how != "disk_and_close":                                 # an entry still open keeps the id until a person looks
        assert app.status().releasable and app.status().status == "not_declared"
    for _ in range(2):                                          # `resume` has no list to go by, and says which case this is
        resumed = app.recover()
        assert (resumed.stop, resumed.detail) == (Stop.REFUSED, "not_declared") and not resumed.ok
        assert app.store.puts == [] and app.prompts() == 0
    again = app.run(*ABC)
    assert again.ok and app.store.puts == SENT and app.status().status == "done"
    assert app.resume().ok and app.store.puts == SENT


def test_after_a_list_that_could_not_be_saved_other_writes_are_still_a_conflict(tmp_path):
    app = unsaved(tmp_path, "disk", "best_effort")
    app.run(*ABC)
    other = app.run(w("a"), w("b", text="text B"), w("c"))
    assert other.detail == "request_conflict" and app.store.puts == [] and app.declared() is None
    assert app.run(w("x")).detail == "request_conflict" and app.store.puts == []
    another_user = app.run(*ABC, who=NORTH_TOO)
    assert another_user.detail == "request_conflict" and app.store.puts == []
    assert app.run(*ABC).ok and app.store.puts == SENT          # the refused attempts did not take the id away


def test_a_disk_that_stays_broken_refuses_every_run_the_same_way(tmp_path):
    app = unsaved(tmp_path, "disk", "best_effort")
    app.journal.failures = 3
    for _ in range(3):
        result = app.run(*ABC)
        assert (result.stop, result.detail) == (Stop.REFUSED, "journal") and app.store.puts == []
    assert app.run(*ABC).ok and app.store.puts == SENT


def test_a_write_sent_without_a_policy_after_a_list_was_not_saved_takes_the_id(tmp_path):
    app = unsaved(tmp_path, "disk", "best_effort")
    app.run(w("a"))
    assert app.run(w("a"), requests=False).ok and app.store.puts == SENT[:1]
    result = app.run(w("a"))
    assert result.detail == "request_conflict" and app.store.puts == SENT[:1]


# ------------------------------------------------------------------------------------------------ 2. what a write waits for
CHECKED = (w("a"), LOOK, w("b", after=("look",)))
OTHER_CHECKS = {
    "added_to_the_check": (w("a"), LOOK, step_reason("think"), w("b", after=("look", "think"))),
    "another_key_for_it": (w("a"), step_tool("check", "get"), w("b", after=("check",))),
    "another_kind": (w("a"), step_reason("look"), w("b", after=("look",))),
    "a_literal_read": (w("a"), step_fixed("look", "get", key="yy"), w("b", after=("look",))),
}


def check_ran(app, *steps):
    """A run whose "look" step, or the reasoning step in its place, goes through."""
    thought = [use(call("get", key="zz")) if s["kind"] == "tool" else "thought"
               for s in steps if s["kind"] in ("tool", "reason")]
    turns = []
    for turn in thought:
        turns += [turn] if turn == "thought" else [turn, "looked"]
    return app.agent(plan(*steps), *turns, DONE).run(NORTH, TASK, request_id="req-1")


def test_a_check_added_before_a_write_is_sent_is_plan_changed(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(True, False), store=Keyed(blind={"zz"}))
    app.run(w("a"), w("b"))
    assert app.store.puts == SENT[:1]
    declared = app.declared()
    app.approver = ScriptedApprover(True)
    result = check_ran(app, *CHECKED)
    assert (result.stop, result.detail) == (Stop.REFUSED, "plan_changed") and app.store.puts == SENT[:1]
    assert app.prompts() == 0 and app.store.gets == ["a"] and app.declared() == declared     # the new plan is not run at all


@pytest.mark.parametrize("name", sorted(OTHER_CHECKS))
def test_another_check_than_the_one_on_record_is_plan_changed(tmp_path, name):
    app = App(tmp_path, approver=ScriptedApprover(True, False))
    check_ran(app, *CHECKED)
    assert app.store.puts == SENT[:1]
    declared = app.declared()
    app.approver = ScriptedApprover(True)
    result = check_ran(app, *OTHER_CHECKS[name])
    assert (result.stop, result.detail) == (Stop.REFUSED, "plan_changed") and app.store.puts == SENT[:1]
    assert app.prompts() == 0 and app.declared() == declared
    app.restart()
    assert check_ran(app, *CHECKED).ok and app.store.puts == SENT[:2]                        # the same plan goes on


def test_a_check_that_failed_can_not_be_swapped_for_one_that_passes(tmp_path):
    app = App(tmp_path, store=Keyed(blind={"zz"}))
    first = looked(app, LOOK, w("b", after=("look",)))
    assert dict(first.outcomes) == {"look": "call_failed", "b": "skipped"} and app.store.puts == []
    result = check_ran(app, step_reason("look"), w("b", after=("look",)))
    assert result.detail == "plan_changed" and app.store.puts == []
    resumed = app.recover()                                     # the check on record has not passed: `resume` does not send
    assert (S.REFUSED, "run_needed") in refused_with(resumed) and app.store.puts == []


def test_a_check_that_now_waits_for_another_write_is_plan_changed(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(False))
    check_ran(app, w("a"), LOOK, w("b", after=("a", "look")))
    app.approver = ScriptedApprover(True)
    result = check_ran(app, w("a"), step_tool("look", "get", after=("a",)), w("b", after=("look",)))
    assert result.detail == "plan_changed" and app.store.puts == [] and app.prompts() == 0


def test_the_wording_of_a_check_is_not_part_of_the_list(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(False))
    check_ran(app, w("a"), step_tool("look", "get", title="look first"), w("b", after=("look",)))
    app.approver = ScriptedApprover(True)
    assert check_ran(app, w("a"), step_tool("look", "get", title="check again"), w("b", after=("look",))).ok
    assert app.store.puts == SENT[:2]


@pytest.mark.parametrize("given, now", [("best_effort", "approve_all_first"), ("approve_all_first", "best_effort")])
def test_a_changed_mode_sends_nothing_by_run_or_by_resume(tmp_path, given, now):
    app = App(tmp_path, mode=given, approver=ScriptedApprover(False), plan_approver=PlanYes(False))
    app.run(*ABC)
    app.mode, app.approver, app.plan_approver = now, ScriptedApprover(True), PlanYes(True)
    for result in (app.run(*ABC), app.resume(), app.recover()):
        assert (result.stop, result.detail) == (Stop.REFUSED, "plan_changed") and app.store.puts == []
    assert app.prompts() == 0


# ------------------------------------------------------------------------------------------------ 3. "approve_all_first"
def asked(app):
    """The writes each question was about."""
    return [[r.step_id for r in request.writes] for request in app.plan_approver.seen]


def test_approval_is_asked_for_the_writes_that_can_go_and_the_others_stay_unsent(tmp_path):
    app = App(tmp_path, mode="approve_all_first", refused_keys={"b"})
    result = app.run(*ABC)
    assert app.store.puts == [SENT[0], SENT[2]] and not result.ok
    assert asked(app) == [["a", "c"]] and app.plan_approver.seen[0].held == ("b",)
    assert (S.REFUSED, "precheck") in refused_with(result)
    assert of(app) == (["verified", "not_sent", "verified"], "resumable")
    for _ in range(2):                                          # while its check still fails, nobody is asked again
        assert not app.resume().ok
    assert asked(app) == [["a", "c"]] and app.store.puts == [SENT[0], SENT[2]]
    app.refused_keys = set()
    assert app.resume().ok
    assert asked(app) == [["a", "c"], ["b"]] and app.plan_approver.seen[1].done == ("a", "c")
    assert app.store.puts == [SENT[0], SENT[2], SENT[1]] and of(app) == (["verified"] * 3, "done")


def test_what_waits_for_a_write_that_can_not_go_is_left_out_with_it(tmp_path):
    app = App(tmp_path, mode="approve_all_first", refused_keys={"a"})
    steps = (w("a"), w("b", after=("a",)), w("c", after=("b",)), w("d"))
    result = app.run(*steps)
    assert asked(app) == [["d"]] and sent_keys(app) == ["d"]
    assert {(S.REFUSED, "precheck"), (S.REFUSED, "dependency_open")} <= set(refused_with(result))
    assert of(app) == (["not_sent"] * 3 + ["verified"], "resumable")
    app.refused_keys = set()
    assert app.resume().ok and asked(app)[1:] == [["a", "b", "c"]] and sent_keys(app) == ["d", "a", "b", "c"]


def test_when_no_write_can_go_nobody_is_asked(tmp_path):
    app = App(tmp_path, mode="approve_all_first", refused_keys={"a"})
    result = app.run(w("a"), w("b", after=("a",)))
    assert app.prompts() == 0 and app.store.puts == [] and not result.ok
    assert refused_with(result) == [(S.REFUSED, "precheck"), (S.REFUSED, "dependency_open")]
    app.refused_keys = set()
    assert app.resume().ok and asked(app) == [["a", "b"]] and app.store.puts == SENT[:2]


class NotBefore:
    """Stands in for `refused_keys`: the check of `key` fails until `first` is in the store."""

    def __init__(self, store, key, first):
        self.store, self.key, self.first = store, key, first

    def __contains__(self, name):
        return name == self.key and self.first not in self.store.data

    def __bool__(self):
        return True


def test_a_write_that_waits_for_another_is_checked_just_before_it_goes_and_not_when_asked(tmp_path):
    app = App(tmp_path, mode="approve_all_first")
    app.refused_keys = NotBefore(app.store, "b", "a")
    assert app.run(w("a"), w("b", after=("a",))).ok
    assert asked(app) == [["a", "b"]] and app.store.puts == SENT[:2]


def test_the_check_of_a_write_that_was_approved_still_stops_it(tmp_path):
    app = App(tmp_path, mode="approve_all_first")
    app.refused_keys = NotBefore(app.store, "b", "never")
    result = app.run(w("a"), w("b", after=("a",)))
    assert asked(app) == [["a", "b"]] and app.store.puts == SENT[:1] and (S.REFUSED, "precheck") in refused_with(result)


def test_what_waits_for_a_write_that_can_not_be_confirmed_is_not_put_to_the_person_again_and_again(tmp_path):
    app = receipt_only(App(tmp_path, mode="approve_all_first"))           # `a` can never be read back
    first = app.run(w("a"), w("b", after=("a",)), w("c"))
    assert asked(app) == [["a", "c"]] and app.store.puts == [SENT[0], SENT[2]]
    assert (S.REFUSED, "dependency_open") in refused_with(first)
    for _ in range(3):
        assert not app.resume().ok
    assert asked(app) == [["a", "c"]] and app.store.puts == [SENT[0], SENT[2]]


def test_a_dependent_write_waits_until_what_it_waits_for_is_verified(tmp_path):
    app = App(tmp_path, mode="approve_all_first", store=Keyed(blind={"a"}))
    steps = (w("a"), w("b", after=("a",)), w("c"))
    app.run(*steps)
    for _ in range(2):
        app.resume()
        assert sent_keys(app) == ["a", "c"] and of(app)[0] == ["unverified", "not_sent", "verified"]
    app.store.blind.clear()
    assert app.resume().ok and sent_keys(app) == ["a", "c", "b"] and asked(app)[-1] == ["b"]


def test_nobody_is_asked_when_there_is_no_read_back_left_for_the_first_write(tmp_path):
    app = App(tmp_path, mode="approve_all_first", probes=1, store=FailsOnce("a"))
    app.run(w("a"), w("b", after=("a",)))
    assert asked(app) == [["a", "b"]] and sent_keys(app) == ["a"]
    result = app.resume()                                       # the one read-back goes to `a`: `b` can not be read after
    assert result.stop == Stop.BUDGET and len(asked(app)) == 1 and sent_keys(app) == ["a"]
    assert app.resume().ok and asked(app)[1:] == [["b"]] and sent_keys(app) == ["a", "b"]


# ------------------------------------------------------------------------------------------------ 4. it is never sent twice
def found_in_place(tmp_path, mode="best_effort", **more):
    """An application where "a" arrived under another request id and nothing there says so: a read finds it now."""
    app = App(tmp_path, mode=mode, store=Keyed(a="ack_lost", blind={"a"}), **more)
    app.run(w("a"), rid="req-0")
    assert app.store.puts == SENT[:1] and app.store.data["a"] == "text a"
    app.store.blind.clear()
    app.store.by_key.clear()
    return app


def test_under_approve_all_first_a_write_found_in_place_stops_that_run_and_no_later_one(tmp_path):
    app = found_in_place(tmp_path, "approve_all_first")
    first = app.run(w("a"), w("b"))
    assert app.store.puts == SENT[:1]                               # it was tried and not accepted, so this run stops
    assert {(S.REFUSED, "in_place"), (S.REFUSED, "request_halted")} <= set(refused_with(first))
    app.run(w("a"), w("b"))                                         # `b` does not wait for `a`: a later run sends it
    assert app.store.puts == SENT[:2] and asked(app)[-1] == ["b"]


@pytest.mark.parametrize("requests", [True, False])
@pytest.mark.parametrize("mode", ["best_effort", "approve_all_first"])
def test_a_write_found_in_place_is_not_sent_by_a_later_run_of_the_same_request(tmp_path, mode, requests):
    app = found_in_place(tmp_path, mode)
    first = app.run(w("a"), requests=requests)
    assert (S.REFUSED, "in_place") in refused_with(first) and app.store.puts == SENT[:1]
    asked_so_far = app.prompts()
    for restarted in (False, True):
        if restarted:
            app.restart()
        again = app.run(w("a"), requests=requests)
        assert app.store.puts == SENT[:1] and not again.ok
        assert (S.REFUSED, "in_place") in refused_with(again)
    assert app.prompts() == asked_so_far                        # nobody is asked about it again


@pytest.mark.parametrize("how", ["kept", "journal"])
def test_resume_does_not_send_a_write_found_in_place(tmp_path, how):
    app = found_in_place(tmp_path)
    app.run(w("a"), w("b"))
    assert app.store.puts == [SENT[0], SENT[1]]
    for _ in range(2):
        app.restart()
        result = app.resume() if how == "kept" else app.recover()
        assert app.store.puts == [SENT[0], SENT[1]] and not result.ok and app.store.gets[-1] == "a"       # read, not sent
        assert dict(result.outcomes) == {"a": "not_confirmed", "b": "ok"}
    assert of(app) == (["unverified", "verified"], "done")


def test_a_write_found_in_place_and_then_not_found_is_still_not_sent(tmp_path):
    app = found_in_place(tmp_path)
    app.run(w("a"))
    del app.store.data["a"]                                     # someone removed it since
    for result in (app.resume(), app.run(w("a")), app.run(w("a"), requests=False)):
        assert app.store.puts == SENT[:1] and not result.ok and (S.REFUSED, "not_repeated") in refused_with(result)
    assert of(app) == (["failed"], "ended_incomplete")
    app.store.data["a"] = "text a"
    assert (S.REFUSED, "in_place") in refused_with(app.resume()) and app.store.puts == SENT[:1]


def test_what_waits_for_a_write_found_in_place_does_not_go(tmp_path):
    app = found_in_place(tmp_path)
    steps = (w("a"), w("b", after=("a",)), w("c"))
    app.run(*steps)
    for _ in range(2):
        app.resume()
    assert sent_keys(app) == ["a", "c"] and of(app) == (["unverified", "not_sent", "verified"], "ended_incomplete")


@pytest.mark.parametrize("kind", KINDS)
def test_without_a_policy_a_retry_of_the_request_does_not_send_what_it_saw_in_place(kind):
    site = Site(kind, store=Store(put="ack_lost", get="crash"))
    site.run(request_id="req-0")
    site.store.how_put, site.store.how_get = "ok", "ok"
    first = site.run()
    assert len(site.store.puts) == 1 and (S.REFUSED, "in_place") in states(first)
    for _ in range(2):
        again = site.run()
        assert len(site.store.puts) == 1 and not again.ok and (S.REFUSED, "in_place") in states(again)


def test_one_run_does_not_send_what_it_saw_in_place():
    site = Site("plain", store=Store(put="ack_lost", get="crash"))
    site.run(request_id="")
    site.store.how_put, site.store.how_get = "ok", "ok"
    agent = site.agent()
    agent.model = ScriptedModel([use(call("put", key="a", text="hello")), use(call("put", key="a", text="hello")), say(DONE),
                                 say(DONE)])
    result = inner(agent.run(NORTH, TASK))
    assert len(site.store.puts) == 1 and not result.ok
    assert [s for s in states(result) if s[0] == S.REFUSED] == [(S.REFUSED, "in_place")] * 2


def test_the_journal_itself_does_not_send_what_a_request_saw_in_place(tmp_path):
    journal = FileJournal(tmp_path / "j.json")
    journal.open_run("r1", principal_id="u", request_key="k.t", owner_key="me")
    journal.open_run("r2", principal_id="u", request_key="k.t", owner_key="me")
    wish = dict(intent_key="i", principal_id="u", tool_name="put", operation="update", target="note a", request_key="k.t",
                payload_key="p", owner_key="me")
    seen = journal.request(run_id="r1", **wish)
    journal.settle(seen.action_id, S.REFUSED, error_class="in_place")
    later = journal.reserve(run_id="r2", **wish)
    assert later.approval_state == "not_asked"                  # nobody is asked
    plain = journal.request(run_id="r2", **wish)
    with pytest.raises(RequestSpent):
        journal.dispatch(plain.action_id)


@pytest.mark.parametrize("requests", [True, False])
@pytest.mark.parametrize("how", ["ok", "blind", "lost_before", "partial", "rejects", "ack_lost"])
def test_no_end_of_a_send_lets_the_same_request_send_it_again(tmp_path, how, requests):
    store = Keyed(blind={"a"}) if how == "blind" else Keyed(a=how, blind={"a"} if how == "ack_lost" else ())
    app = App(tmp_path, store=store)
    app.run(w("a"), requests=requests)
    for restarted in (False, True):
        if restarted:
            app.restart()
        app.run(w("a"), requests=requests)
        if requests:
            app.resume()
    assert app.store.puts == SENT[:1]
