"""A save that fails, or a process that dies, while another request asks for a write that is still open, and a lease that could
not be saved on its way out. Every save the waiting run makes is failed in turn, and what reached the service is counted."""
import json
import os

import pytest
from test_multi_write import ABC, SENT, App, Keyed, Killed, PlanYes, S, refused_with, w
from test_write_truth import DONE, Store, put, use
from test_write_truth import App as Plain

from hermes_agent.effects import OPEN
from hermes_agent.journal import RequestSpent
from hermes_agent.testing import ScriptedApprover
from hermes_store import FileJournal

# one save fails; that one and every later one; the process dies before it, or right after it
FAULTS = ("once", "outage", "kill_before", "kill_after")
ASKERS = [("best_effort", True), ("approve_all_first", True), ("best_effort", False)]       # (mode, under a RequestPolicy)


@pytest.fixture(autouse=True)
def no_wait_for_the_disk(monkeypatch):
    """The faults here are made above the disk, and the sweeps save thousands of times."""
    monkeypatch.setattr(os, "fsync", lambda _file: None)


class Fault(FileJournal):
    """Counts the saves from `arm` on and goes wrong at the one asked for."""

    at = seen = 0
    how = "once"
    hit = False

    def arm(self, at, how):
        self.at, self.how, self.seen, self.hit = at, how, 0, False

    def _commit(self, rows, runs, releases=None, requests=None):
        if not self.at:
            return super()._commit(rows, runs, releases, requests)
        self.seen += 1
        now = self.seen == self.at
        self.hit = self.hit or now
        if self.how.startswith("kill") and (self.seen > self.at or (now and self.how == "kill_before")):
            raise Killed()
        if (self.how == "once" and now) or (self.how == "outage" and self.seen >= self.at):
            raise OSError("disk full")
        super()._commit(rows, runs, releases, requests)
        if now and self.how == "kill_after":
            raise Killed()


def until_it_dies(run):
    try:
        run()
    except Killed:
        pass


def every_save():
    """(n, whether the other request is retried before anyone has said what became of the open write)."""
    return ((n, retried) for n in range(1, 60) for retried in (False, True))


def settle_what_is_open(app):
    """A person looks: everything still open was made."""
    for row in app.sent_rows():
        if row.current_state in OPEN:
            app.journal.reconcile(row.action_id, S.VERIFIED, by="ops")
    app.store.blind.clear()
    app.store.by_key.clear()


def noted(app, rid="req-2", target="note a"):
    """Did the other request's ask for the write get onto the record at all?"""
    return any(r["request_key"] == app.key(rid=rid) and r["target"] == target for r in app.journal.snapshot())


def sends_of(app, key="a"):
    return sum(1 for sent, _text in app.store.puts if sent == key)


def ask_again(app, requests):
    app.run(w("a"), rid="req-2", requests=requests)
    if requests:
        app.recover(rid="req-2")


@pytest.mark.parametrize("how", FAULTS)
@pytest.mark.parametrize("mode, requests", ASKERS)
def test_no_lost_save_lets_the_other_request_send_the_open_write_again(tmp_path, mode, requests, how):
    for n, retried in every_save():
        folder = tmp_path / f"{n}-{int(retried)}"
        folder.mkdir()
        journal = Fault(folder / "journal.json")
        app = App(folder, mode=mode, store=Keyed(a="ack_lost", blind={"a"}), journal=journal)
        app.run(w("a"), rid="req-0", requests=requests)
        journal.arm(n, how)
        until_it_dies(lambda: app.run(w("a"), rid="req-2", requests=requests))
        reached, journal.at = journal.hit, 0
        if how.startswith("kill"):
            app.restart()
        on_record = noted(app)
        if retried:
            ask_again(app, requests)
            assert sends_of(app) == 1, ("sent while the first is unknown", n)
        settle_what_is_open(app)
        if on_record or retried:
            assert not app.journal.reservation(app.key(rid="req-2")).releasable, ("released to send", n)
        ask_again(app, requests)
        # with nothing at all on record of its ask, it can not be told from a request that was never made
        assert sends_of(app) == (1 if on_record or retried else 2), (n, retried, on_record, sends_of(app))
        app.journal.close()
        if not reached and retried:
            break
    assert n > 2


@pytest.mark.parametrize("how", FAULTS)
@pytest.mark.parametrize("mode, requests", ASKERS)
def test_no_lost_save_after_a_read_back_finds_the_open_write_lets_it_go_again(tmp_path, mode, requests, how):
    for n, retried in every_save():
        folder = tmp_path / f"{n}-{int(retried)}"
        folder.mkdir()
        journal = Fault(folder / "journal.json")
        app = App(folder, mode=mode, store=Keyed(a="ack_lost", blind={"a"}), journal=journal)
        app.run(w("a"), rid="req-0", requests=requests)
        app.store.blind.clear()                     # it can be read now, and the other request's read-back finds it
        app.store.by_key.clear()
        journal.arm(n, how)
        until_it_dies(lambda: app.run(w("a"), rid="req-2", requests=requests))
        reached, journal.at = journal.hit, 0
        if how.startswith("kill"):
            app.restart()
        on_record = noted(app)
        if retried:
            ask_again(app, requests)
            assert sends_of(app) == 1, ("sent while the first is unknown", n)
        settle_what_is_open(app)
        if on_record or retried:
            assert not app.journal.reservation(app.key(rid="req-2")).releasable, ("released to send", n)
        ask_again(app, requests)
        assert sends_of(app) == (1 if on_record or retried else 2), (n, retried, on_record, sends_of(app))
        app.journal.close()
        if not reached and retried:
            break
    assert n > 2


@pytest.mark.parametrize("how", FAULTS)
@pytest.mark.parametrize("mode, requests", ASKERS)
def test_it_holds_too_where_the_ask_was_on_record_before_the_other_one_sent(tmp_path, mode, requests, how):
    """`req-2` sends "b" and then "a". While "b" is on its way, `req-0` sends "a" and nothing says what became of it."""
    for n, retried in every_save():
        folder = tmp_path / f"{n}-{int(retried)}"
        folder.mkdir()
        journal = Fault(folder / "journal.json")
        app = App(folder, mode=mode, store=Keyed(blind={"a"}), journal=journal)

        def meanwhile(key, _text, app=app, journal=journal):
            if key != "b":
                return
            app.store.seen = None
            app.store.by_key["a"] = "ack_lost"
            app.run(w("a"), rid="req-0", requests=requests)
            journal.arm(n, how)

        app.store.seen = meanwhile
        until_it_dies(lambda: app.run(w("b"), w("a"), rid="req-2", requests=requests))
        reached, journal.at = journal.hit, 0
        assert sends_of(app) == 1
        if how.startswith("kill"):
            app.restart()
        on_record = noted(app)
        if retried:
            app.run(w("b"), w("a"), rid="req-2", requests=requests)
            assert sends_of(app) == 1, ("sent while the first is unknown", n)
        settle_what_is_open(app)
        app.run(w("b"), w("a"), rid="req-2", requests=requests)
        assert sends_of(app) == 1, (n, retried, on_record, sends_of(app))
        assert sends_of(app, "b") == 1
        app.journal.close()
        if not reached and retried:
            break
    assert n > 2


@pytest.mark.parametrize("how", FAULTS)
@pytest.mark.parametrize("readable", [False, True])
def test_a_plain_agent_holds_it_through_any_lost_save(tmp_path, readable, how):
    for n, retried in every_save():
        path = tmp_path / f"{n}-{int(retried)}.json"
        journal = Fault(path)
        store = Store(put="ack_lost", get="crash")

        def ask(rid):
            return Plain(use(put()), DONE, store=store, journal=journal, single_tenant="one").run(request_id=rid)

        ask("A")
        store.how_put, store.how_get = "ok", "ok" if readable else "crash"
        journal.arm(n, how)
        until_it_dies(lambda: ask("B"))
        reached, journal.at = journal.hit, 0
        if how.startswith("kill"):
            journal.close()
            journal = Fault(path)
        on_record = len(journal.snapshot()) > 1                 # `A` has one entry
        if retried:
            ask("B")
            assert len(store.puts) == 1, ("sent while the first is unknown", n)
        for row in journal.snapshot():
            if row["dispatched_at"] and row["current_state"] in OPEN:
                journal.reconcile(row["action_id"], S.VERIFIED, by="ops")
        store.how_get = "ok"
        ask("B")
        ask("B")
        assert len(store.puts) == (1 if on_record or retried else 2), (n, retried, on_record, sends_of(app))
        journal.close()
        if not reached and retried:
            break
    assert n > 2


@pytest.mark.parametrize("made", [True, False])
@pytest.mark.parametrize("mode", ["best_effort", "approve_all_first"])
def test_turned_down_beside_an_open_write_it_is_held_only_once_that_one_is_confirmed_made(tmp_path, mode, made):
    """A person says no to the second request while the first one's write is open, and yes later."""
    no = {"approver": ScriptedApprover(False)} if mode == "best_effort" else {"plan_approver": PlanYes(False)}
    app = App(tmp_path, mode=mode, store=Keyed(a="ack_lost", blind={"a"}))
    app.run(w("a"), rid="req-0")
    yes, app.approver, app.plan_approver = (app.approver, app.plan_approver), *(
        no.get("approver", app.approver), no.get("plan_approver", app.plan_approver))
    app.run(w("a"), rid="req-2")
    assert sends_of(app) == 1
    app.approver, app.plan_approver = yes
    app.journal.reconcile(app.sent_rows()[0].action_id, S.VERIFIED if made else S.FAILED, by="ops")
    app.store.blind.clear()
    app.store.by_key.clear()
    if not made:
        app.store.data.clear()
    for _ in range(2):
        app.run(w("a"), rid="req-2")
    assert sends_of(app) == (1 if made else 2)
    assert app.run(w("a"), rid="req-3").ok and sends_of(app) == (2 if made else 3)      # a new request id means it anew


def test_a_request_noted_beside_an_open_write_is_not_released_to_send_it(tmp_path):
    journal = Fault(tmp_path / "journal.json")
    app = App(tmp_path, store=Keyed(a="ack_lost", blind={"a"}), journal=journal)
    app.run(w("a"), rid="req-0")
    journal.arm(3, "once")                          # its refusal is not saved: nothing but the note says what it met
    app.run(w("a"), rid="req-2")
    journal.at = 0
    held = app.journal.reservation(app.key(rid="req-2"))
    assert not held.releasable and sends_of(app) == 1


# ------------------------------------------------------------------------------------------------ what is not held
def another_one_sends_it_and_it_is_confirmed(app, rid="req-0"):
    app.store.blind, app.store.by_key["a"] = {"a"}, "ack_lost"
    app.run(w("a"), rid=rid)
    settle_what_is_open(app)


def test_an_ask_that_was_over_before_the_other_one_sent_is_not_held(tmp_path):
    app = App(tmp_path, approver=ScriptedApprover(False))
    app.run(w("a"), rid="req-2")
    app.approver = ScriptedApprover(True)
    another_one_sends_it_and_it_is_confirmed(app)
    assert sends_of(app) == 1
    assert app.run(w("a"), rid="req-2").ok and sends_of(app) == 2


def test_what_a_dead_run_left_is_not_taken_for_an_ask_beside_a_later_send(tmp_path):
    journal = Fault(tmp_path / "journal.json")
    app = App(tmp_path, journal=journal)
    journal.arm(3, "kill_before")                   # its list is on record, and nothing more
    until_it_dies(lambda: app.run(w("a"), rid="req-2"))
    app.restart()
    assert noted(app) and sends_of(app) == 0
    another_one_sends_it_and_it_is_confirmed(app)
    assert app.run(w("a"), rid="req-2").ok and sends_of(app) == 2


def test_an_ask_beside_one_that_was_not_made_is_not_held_by_a_later_send(tmp_path):
    app = App(tmp_path, store=Keyed(a="ack_lost", blind={"a"}))
    app.run(w("a"), rid="req-0")
    app.approver = ScriptedApprover(False)
    app.run(w("a"), rid="req-2")
    app.journal.reconcile(app.sent_rows()[0].action_id, S.FAILED, by="ops")
    app.approver = ScriptedApprover(True)
    another_one_sends_it_and_it_is_confirmed(app, rid="req-3")
    assert app.run(w("a"), rid="req-2").ok and sends_of(app) == 3


@pytest.mark.parametrize("answer", ["ok", "ack_lost"])
def test_waiting_for_approval_while_another_request_sends_it(tmp_path, answer):
    """Sent and read back in one go, it was never in doubt: two request ids are two requests. Where its outcome was not
    known and a person settled it, the waiting one does not send it too."""
    app = App(tmp_path)

    def while_asked(_principal, _request):
        app.approver = ScriptedApprover(True)
        if answer == "ok":
            app.run(w("a"), rid="req-0")
        else:
            another_one_sends_it_and_it_is_confirmed(app)
        assert sends_of(app) == 1
        return True

    app.approver = while_asked
    app.run(w("a"), rid="req-2", requests=False)
    assert sends_of(app) == (2 if answer == "ok" else 1)


def two_requests(tmp_path):
    """A journal with an open run for each of two requests, and what both ask for."""
    journal = FileJournal(tmp_path / "j.json")
    wish = dict(intent_key="i", principal_id="u", tool_name="put", operation="update", target="note a", payload_key="p",
                owner_key="me")
    for run_id, key in (("r1", "one.t"), ("r2", "two.t")):
        journal.open_run(run_id, principal_id="u", request_key=key, owner_key="me")
    return journal, wish


@pytest.mark.parametrize("end", ["nothing on record", "denied", "refused"])
def test_an_entry_in_hand_at_a_clean_send_holds_a_later_run_only_where_nothing_says_why(tmp_path, end):
    """`two` has it in hand while `one` sends it and reads it back. Refused while it was in flight and that not saved, or a
    death, leaves nothing on record: a later run of `two` can not tell that it did not meet it."""
    journal, wish = two_requests(tmp_path)
    waiting = journal.request(run_id="r2", request_key="two.t", **wish)
    first = journal.request(run_id="r1", request_key="one.t", **wish)
    journal.dispatch(first.action_id)
    journal.settle(first.action_id, S.ACKNOWLEDGED_UNVERIFIED, receipt="ref-1")
    journal.settle(first.action_id, S.VERIFIED, readback="passed", evidence=(("readback", "passed"),))
    if end == "denied":
        journal.answered(waiting.action_id, "denied")
    elif end == "refused":
        journal.settle(waiting.action_id, S.REFUSED, error_class="stopped")
    journal.end_lease("r2")
    journal.open_run("r3", principal_id="u", request_key="two.t", owner_key="me")
    later = journal.request(run_id="r3", request_key="two.t", **wish)
    if end == "nothing on record":
        with pytest.raises(RequestSpent):
            journal.dispatch(later.action_id)
    else:
        assert journal.dispatch(later.action_id).current_state == S.DISPATCHED
    journal.close()


@pytest.mark.parametrize("end", ["denied", "refused"])
def test_an_entry_in_hand_is_held_where_the_send_was_left_unconfirmed(tmp_path, end):
    """The run that sent it is over with nothing read back, and only later is it read: what came of it was not known."""
    journal, wish = two_requests(tmp_path)
    waiting = journal.request(run_id="r2", request_key="two.t", **wish)
    first = journal.request(run_id="r1", request_key="one.t", **wish)
    journal.dispatch(first.action_id)
    journal.settle(first.action_id, S.ACKNOWLEDGED_UNVERIFIED, receipt="ref-1")
    if end == "denied":
        journal.answered(waiting.action_id, "denied")
    else:
        journal.settle(waiting.action_id, S.REFUSED, error_class="stopped")
    journal.end_lease("r2")
    journal.end_lease("r1")
    journal.settle(first.action_id, S.VERIFIED, readback="passed", evidence=(("readback", "passed"),))
    journal.open_run("r3", principal_id="u", request_key="two.t", owner_key="me")
    later = journal.request(run_id="r3", request_key="two.t", **wish)
    with pytest.raises(RequestSpent):
        journal.dispatch(later.action_id)
    journal.close()


def test_a_refusal_saved_after_the_open_write_was_read_back_still_holds(tmp_path):
    """`two` had it in hand before `one` sent it, and found it in flight. It is read back before that refusal is saved."""
    journal, wish = two_requests(tmp_path)
    waiting = journal.request(run_id="r2", request_key="two.t", **wish)
    first = journal.request(run_id="r1", request_key="one.t", **wish)
    journal.dispatch(first.action_id)
    journal.settle(first.action_id, S.ACKNOWLEDGED_UNVERIFIED, receipt="ref-1")
    journal.settle(first.action_id, S.VERIFIED, readback="passed", evidence=(("readback", "passed"),))
    journal.settle(waiting.action_id, S.RECONCILIATION_REQUIRED, error_class="reconciliation_required")
    journal.end_lease("r2")
    journal.open_run("r3", principal_id="u", request_key="two.t", owner_key="me")
    later = journal.request(run_id="r3", request_key="two.t", **wish)
    with pytest.raises(RequestSpent):
        journal.dispatch(later.action_id)
    journal.close()


def test_the_journal_does_not_send_an_entry_whose_open_twin_has_just_been_confirmed(tmp_path):
    journal = FileJournal(tmp_path / "j.json")
    wish = dict(intent_key="i", principal_id="u", tool_name="put", operation="update", target="note a", payload_key="p",
                owner_key="me")
    for run_id, key in (("r1", "one.t"), ("r2", "two.t")):
        journal.open_run(run_id, principal_id="u", request_key=key, owner_key="me")
    first = journal.request(run_id="r1", request_key="one.t", **wish)
    journal.dispatch(first.action_id)
    journal.settle(first.action_id, S.UNKNOWN_WRITE)
    second = journal.request(run_id="r2", request_key="two.t", **wish)
    journal.reconcile(first.action_id, S.VERIFIED, by="ops")            # after the second was read, before it is sent
    with pytest.raises(RequestSpent):
        journal.dispatch(second.action_id)
    journal.close()


# ------------------------------------------------------------------------------------------------ a lease that is not saved
class Outage(FileJournal):
    down = False

    def _commit(self, rows, runs, releases=None, requests=None):
        if self.down:
            raise OSError("disk full")
        super()._commit(rows, runs, releases, requests)


def disk_dies_during_the_first_send(tmp_path, mode="best_effort", blind=("a",)):
    """"a" reaches the service; from then to the end of the run nothing can be saved. The disk works again afterwards."""
    app = App(tmp_path, mode=mode, store=Keyed(blind=blind), journal=Outage(tmp_path / "journal.json"))

    def fill(_key, _text):
        app.journal.down = True
        app.store.seen = None

    app.store.seen = fill
    app.run(*ABC)
    app.journal.down = False
    assert app.store.puts == SENT[:1]
    return app


@pytest.mark.parametrize("mode", ["best_effort", "approve_all_first"])
@pytest.mark.parametrize("restarted", [False, True])
def test_a_request_is_not_left_busy_after_its_run_could_not_save_its_end(tmp_path, mode, restarted):
    app = disk_dies_during_the_first_send(tmp_path, mode)
    if restarted:
        app.restart()
    assert app.status().status != "in_progress"
    again = app.recover()
    assert again.detail != "request_busy" and app.store.puts == SENT[:1]           # what may have happened is not sent
    assert {word for _state, word in refused_with(again)} == {"request_unsettled"} and app.status().status == "blocked"
    app.journal.reconcile(app.sent_rows()[0].action_id, S.VERIFIED, by="ops")      # a person can settle it
    app.store.blind.clear()
    assert app.recover().ok and app.store.puts == SENT
    assert app.recover().ok and app.store.puts == SENT and app.status().status == "done"


@pytest.mark.parametrize("restarted", [False, True])
def test_where_it_can_be_read_back_the_request_is_finished_from_the_journal(tmp_path, restarted):
    app = disk_dies_during_the_first_send(tmp_path, blind=())
    if restarted:
        app.restart()
    again = app.recover()
    assert again.detail != "request_busy" and app.store.puts[:1] == SENT[:1] and sends_of(app) == 1
    if restarted:                                # the file says it was sent: read back, found, and the rest follows
        assert app.store.puts == SENT


def test_a_request_is_not_left_busy_when_nothing_at_all_could_be_saved(tmp_path):
    app = App(tmp_path, journal=Outage(tmp_path / "journal.json"))
    app.journal.down = True
    assert app.run(*ABC).detail == "journal" and app.store.puts == []
    app.journal.down = False
    assert app.run(*ABC).ok and app.store.puts == SENT


def test_a_lease_is_let_go_though_the_end_of_its_run_can_not_be_saved(tmp_path):
    journal = Outage(tmp_path / "journal.json")
    for run_id in ("r1", "r2"):
        journal.open_run(run_id, principal_id="u", request_key="k.t", owner_key="me")
    assert journal.lease("k.t", "r1", owner_key="me") == ""
    assert journal.lease("k.t", "r2", owner_key="me") == "request_busy"
    journal.down = True
    with pytest.raises(OSError):
        journal.end_lease("r2")                                        # another run's end takes no live lease with it
    journal.down = False
    journal.open_run("r3", principal_id="u", request_key="k.t", owner_key="me")
    assert journal.lease("k.t", "r3", owner_key="me") == "request_busy"
    journal.down = True
    with pytest.raises(OSError):
        journal.end_lease("r1")
    assert journal.run_record("r1").status == "interrupted"
    journal.down = False
    assert journal.lease("k.t", "r3", owner_key="me") == ""
    journal.open_run("r4", principal_id="u")                           # the next save that works writes it down
    saved = json.loads((tmp_path / "journal.json").read_text("ascii"))["body"]["runs"]
    assert {r["run_id"]: r["status"] for r in saved}["r1"] == "interrupted"
    journal.close()


def test_a_run_that_is_still_going_keeps_its_request(tmp_path):
    app, second = App(tmp_path), []

    def meanwhile(_key, _text):
        app.store.seen = None
        second.append(app.run(*ABC).detail)
        second.append(app.status().status)

    app.store.seen = meanwhile
    assert app.run(*ABC).ok
    assert second == ["request_busy", "in_progress"] and app.store.puts == SENT


def test_after_a_death_at_any_save_a_restarted_request_is_never_busy_and_sends_nothing_twice(tmp_path):
    for n in range(1, 60):
        folder = tmp_path / str(n)
        folder.mkdir()
        journal = Fault(folder / "journal.json")
        app = App(folder, journal=journal)
        journal.arm(n, "kill_after")
        until_it_dies(lambda: app.run(*ABC))
        reached = journal.hit
        app.restart()
        assert app.recover().detail != "request_busy" and app.status().status != "in_progress", n
        app.run(*ABC)
        assert all(sends_of(app, key) <= 1 for key in "abc"), n
        app.journal.close()
        if not reached:
            break
    assert n > 5
