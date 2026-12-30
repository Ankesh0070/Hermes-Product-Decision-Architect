"""Step 1A: the action journal on its own. Offline."""
import contextlib
import dataclasses
import itertools
import json

import pytest

from hermes_agent import ActionRecord, JournalError, MemoryJournal, WriteState, current_action
from hermes_agent.journal import DuplicateIntent, RequestConflict, RequestSpent, acting, intent_key
from hermes_store import FileJournal
from test_release import interrupted_at

S = WriteState
ASKED_FOR = {"action_id", "intent_key", "idempotency_key", "tool_name", "operation", "target", "requested_at", "dispatched_at",
             "completed_at", "current_state", "approval_state", "receipt", "readback", "evidence", "error_class", "retry_count",
             "reconciliation_required", "user_visible_claim"}


def new(journal, key="k", run="r1"):
    return journal.request(intent_key=key, run_id=run, principal_id="u", tool_name="put", operation="update", target="a")


def test_an_entry_has_the_asked_for_fields():
    assert ASKED_FOR <= {f.name for f in dataclasses.fields(ActionRecord)}
    entry = new(MemoryJournal(now=lambda: 5.0))
    assert (entry.current_state, entry.requested_at, entry.dispatched_at, entry.completed_at) == (S.REQUESTED, 5.0, None, None)
    assert entry.idempotency_key == entry.action_id and not entry.reconciliation_required


def test_verified_needs_a_passed_read_back_or_a_person():
    journal = MemoryJournal()
    entry = new(journal)
    journal.dispatch(entry.action_id)
    journal.settle(entry.action_id, S.ACKNOWLEDGED_UNVERIFIED, receipt="r-1")
    for what in ({}, {"readback": "unclear"}, {"receipt": "r-2"}, {"evidence": (("receipt", "x"),)}):
        with pytest.raises(JournalError):
            journal.settle(entry.action_id, S.VERIFIED, **what)
    assert journal.settle(entry.action_id, S.VERIFIED, readback="passed",
                          evidence=(("readback", "passed"),)).current_state == S.VERIFIED


def test_a_state_is_not_skipped_or_taken_back():
    journal = MemoryJournal()
    entry = new(journal)
    with pytest.raises(JournalError):
        journal.settle(entry.action_id, S.VERIFIED, readback="passed")      # nothing was sent
    with pytest.raises(JournalError):
        journal.settle(entry.action_id, S.DISPATCHED)                       # only `dispatch` sends
    journal.settle(entry.action_id, S.CANCELLED)
    for later in (S.VERIFIED, S.ACKNOWLEDGED_UNVERIFIED, S.FAILED):
        with pytest.raises(JournalError):
            journal.settle(entry.action_id, later, readback="passed")
    with pytest.raises(JournalError):
        journal.dispatch(entry.action_id)


def test_an_open_intent_is_not_sent_twice():
    journal = MemoryJournal()
    first, second = new(journal), new(journal, run="r2")
    assert second.retry_count == 1
    journal.dispatch(first.action_id)
    with pytest.raises(JournalError):
        journal.dispatch(second.action_id)
    journal.settle(first.action_id, S.FAILED)
    assert journal.dispatch(second.action_id).current_state == S.DISPATCHED


def test_a_person_settles_an_open_write():
    journal = MemoryJournal()
    entry = new(journal)
    with pytest.raises(JournalError):
        journal.reconcile(entry.action_id, S.VERIFIED, by="ops")            # nothing was sent
    journal.dispatch(entry.action_id)
    journal.settle(entry.action_id, S.UNKNOWN_WRITE)
    for bad in ({"outcome": S.CANCELLED, "by": "ops"}, {"outcome": S.VERIFIED, "by": " "}):
        with pytest.raises(JournalError):
            journal.reconcile(entry.action_id, **bad)
    done = journal.reconcile(entry.action_id, S.VERIFIED, by="ops")
    assert done.current_state == S.VERIFIED and ("person", "ops") in done.evidence
    assert journal.open_actions("k") == ()


def test_a_change_that_can_not_be_written_does_not_happen():
    fail = []

    def on_write(row):
        if fail:
            raise OSError("disk")

    journal = MemoryJournal(on_write=on_write)
    fail.append(1)
    with pytest.raises(OSError):
        new(journal)
    fail.clear()
    entry = new(journal)
    fail.append(1)
    with pytest.raises(OSError):
        journal.dispatch(entry.action_id)
    assert journal.get(entry.action_id).current_state == S.REQUESTED


def test_a_saved_journal_is_loaded_and_a_call_that_was_running_is_not_known():
    saved: dict = {}
    journal = MemoryJournal(on_write=lambda row: saved.update({row["action_id"]: json.dumps(row)}))
    entry = new(journal)
    journal.dispatch(entry.action_id)                                       # the process ends here
    again = MemoryJournal([json.loads(row) for row in saved.values()])
    loaded = again.get(entry.action_id)
    assert (loaded.current_state, loaded.error_class, loaded.reconciliation_required) == (S.UNKNOWN_WRITE, "restart", True)
    assert again.open_actions("k") == (loaded,)
    assert MemoryJournal(again.snapshot()).entries("r1") == (loaded,)


@pytest.mark.parametrize("change", [{"current_state": "done"}, {"action_id": ""}, {"extra": 1}])
def test_a_saved_entry_that_is_not_one_is_refused(change):
    journal = MemoryJournal()
    new(journal)
    with pytest.raises(JournalError):
        MemoryJournal([{**journal.snapshot()[0], **change}])


def test_the_intent_is_the_caller_the_tool_and_the_arguments():
    one = intent_key("u", "put", {"a": "1", "b": "2"})
    assert one == intent_key("u", "put", {"b": "2", "a": "1"})
    assert len({one, intent_key("v", "put", {"a": "1", "b": "2"}), intent_key("u", "send", {"a": "1", "b": "2"}),
                intent_key("u", "put", {"a": "1", "b": "3"})}) == 4


def test_a_handler_sees_only_the_ids_of_its_own_action():
    entry = new(MemoryJournal())
    assert current_action() is None
    with acting(entry):
        assert current_action() == (entry.action_id, entry.idempotency_key)
    assert current_action() is None


# ------------------------------------------------------------------------------------------------ a wish asked for twice
def asked(journal, run):
    return journal.request(intent_key="same", run_id=run, principal_id="p", tool_name="put", operation="update", target="t")


def confirm(journal, entry):
    journal.dispatch(entry.action_id)
    journal.settle(entry.action_id, WriteState.ACKNOWLEDGED_UNVERIFIED)
    journal.settle(entry.action_id, WriteState.VERIFIED, readback="passed", evidence=(("readback", "passed"),))


@pytest.mark.parametrize("winner", [0, 1])
def test_of_two_entries_that_overlap_only_one_is_sent(winner):
    journal = MemoryJournal()
    both = asked(journal, "r1"), asked(journal, "r2")
    confirm(journal, both[winner])
    with pytest.raises(DuplicateIntent):
        journal.dispatch(both[1 - winner].action_id)
    later = asked(journal, "r3")                                    # asked after it was confirmed: meant twice
    assert journal.dispatch(later.action_id).current_state == WriteState.DISPATCHED


def test_an_entry_a_person_confirms_while_another_waits_stops_the_other():
    journal = MemoryJournal()
    first = asked(journal, "r1")
    journal.dispatch(first.action_id)
    journal.settle(first.action_id, WriteState.UNKNOWN_WRITE)
    second = asked(journal, "r2")
    journal.reconcile(first.action_id, WriteState.VERIFIED, by="operator")
    with pytest.raises(DuplicateIntent):
        journal.dispatch(second.action_id)


def test_an_entry_that_failed_does_not_stop_the_one_that_waited():
    journal = MemoryJournal()
    first, second = asked(journal, "r1"), asked(journal, "r2")
    journal.dispatch(first.action_id)
    journal.settle(first.action_id, WriteState.FAILED)
    assert journal.dispatch(second.action_id).current_state == WriteState.DISPATCHED


@pytest.mark.parametrize("child", [False, True])
def test_a_run_that_was_going_on_at_the_confirmation_does_not_send_it_again(child):
    journal = MemoryJournal()
    journal.open_run("r1")
    journal.open_run("old")
    if child:                                                       # a task counts from the run it belongs to
        first = asked(journal, "r1")
        confirm(journal, first)
        journal.open_run("late", parent_run_id="old")
    else:
        confirm(journal, asked(journal, "r1"))
    with pytest.raises(DuplicateIntent):
        journal.dispatch(asked(journal, "late" if child else "old").action_id)
    journal.open_run("new")
    assert journal.dispatch(asked(journal, "new").action_id).current_state == WriteState.DISPATCHED


@pytest.mark.parametrize("given", [{}, {"receipt": "R1"}, {"readback": "passed"}, {"evidence": (("readback", "passed"),)},
                                   {"readback": "passed", "evidence": (("reply", "abc"),)}])
def test_verified_needs_the_read_back_and_its_record(given):
    journal = MemoryJournal()
    entry = asked(journal, "r1")
    journal.dispatch(entry.action_id)
    journal.settle(entry.action_id, WriteState.ACKNOWLEDGED_UNVERIFIED)
    with pytest.raises(JournalError):
        journal.settle(entry.action_id, WriteState.VERIFIED, **given)
    assert journal.get(entry.action_id).current_state == WriteState.ACKNOWLEDGED_UNVERIFIED


# ------------------------------------------------------------------------------------------------ M1: one request
def of_request(journal, run, intent="same", request="rq"):
    return journal.request(intent_key=intent, run_id=run, principal_id="p", tool_name="put", operation="update", target="t",
                           request_key=request)


def test_the_idempotency_key_of_a_request_does_not_change_with_the_entry():
    journal = MemoryJournal()
    one, two = of_request(journal, "r1"), of_request(journal, "r2")
    other, none = of_request(journal, "r3", request="rq2"), of_request(journal, "r4", request="")
    assert one.idempotency_key == two.idempotency_key != one.action_id
    assert other.idempotency_key != one.idempotency_key and none.idempotency_key == none.action_id
    assert journal.request_entries("rq") == (one, two) and journal.request_entries("") == ()


@pytest.mark.parametrize("end,error", [(S.VERIFIED, DuplicateIntent), (S.FAILED, RequestSpent)])
def test_a_request_never_sends_one_intent_twice(end, error):
    journal = MemoryJournal()
    first = of_request(journal, "r1")
    journal.dispatch(first.action_id)
    if end == S.FAILED:
        journal.settle(first.action_id, S.FAILED)
    else:
        journal.settle(first.action_id, S.ACKNOWLEDGED_UNVERIFIED)
        journal.settle(first.action_id, S.VERIFIED, readback="passed", evidence=(("readback", "passed"),))
    with pytest.raises(error):
        journal.dispatch(of_request(journal, "r2").action_id)


def test_a_request_is_bound_to_what_its_first_run_asked_for():
    journal = MemoryJournal()
    journal.dispatch(of_request(journal, "r1", "a").action_id)
    journal.dispatch(of_request(journal, "r1", "b").action_id)            # one run may ask for several things
    with pytest.raises(RequestConflict):
        journal.dispatch(of_request(journal, "r2", "c").action_id)


def test_two_requests_that_overlap_are_two_requests():
    journal = MemoryJournal()
    journal.open_run("r1")
    journal.open_run("r2")
    one, two = of_request(journal, "r1", request="rq1"), of_request(journal, "r2", request="rq2")
    confirm(journal, one)
    assert journal.dispatch(two.action_id).current_state == S.DISPATCHED


def test_a_saved_entry_without_a_request_key_is_refused():
    journal = MemoryJournal()
    new(journal)
    saved = journal.snapshot()[0]
    del saved["request_key"]
    with pytest.raises(JournalError):
        MemoryJournal((saved,))


# ------------------------------------------------------------------------------------------------ Ctrl+C at a confirmation
def by_read_back(journal, entry):
    journal.settle(entry.action_id, S.VERIFIED, readback="passed", evidence=(("readback", "passed"),))


def by_a_person(journal, entry):
    journal.reconcile(entry.action_id, S.VERIFIED, by="operator")


def sent_and_waited_for(journal):
    """One intent, two runs that are both going: the first has sent it, the second has asked for it."""
    journal.open_run("r1")
    journal.open_run("r2")
    first, second = asked(journal, "r1"), asked(journal, "r2")
    journal.dispatch(first.action_id)
    journal.settle(first.action_id, S.ACKNOWLEDGED_UNVERIFIED)
    return first, second


@pytest.mark.parametrize("stored", [False, True], ids=["memory", "file"])
@pytest.mark.parametrize("confirm_it,inside", [
    (by_read_back, MemoryJournal.settle), (by_read_back, MemoryJournal._change), (by_read_back, MemoryJournal._put),
    (by_a_person, MemoryJournal.reconcile), (by_a_person, MemoryJournal._change), (by_a_person, MemoryJournal._put),
], ids=["settle", "settle-change", "settle-put", "reconcile", "reconcile-change", "reconcile-put"])
def test_an_interrupt_anywhere_in_a_confirmation_never_sends_the_intent_again(tmp_path, stored, confirm_it, inside):
    """A Ctrl+C after `verified` was saved and before the confirmation was noted let the run that was already going send the
    same intent again. It takes a second run (another thread, or code that catches the interrupt), and at least one of the two
    runs has no request id."""
    left = set()
    for stop in itertools.count(1):
        with FileJournal(tmp_path / f"{stop}.json") if stored else contextlib.nullcontext(MemoryJournal()) as journal:
            first, second = sent_and_waited_for(journal)
            if not interrupted_at(stop, inside.__code__, lambda: confirm_it(journal, first)):
                break
            verified = journal.get(first.action_id).current_state == S.VERIFIED
            left.add(verified)
            try:
                journal.dispatch(second.action_id)
                refused = None
            except JournalError as error:
                refused = type(error)
            assert refused is (DuplicateIntent if verified else JournalError), (stop, verified)
            if not verified:                        # nothing that counts was noted: shown to have failed, the other one goes
                journal.settle(first.action_id, S.FAILED)
                assert journal.dispatch(second.action_id).current_state == S.DISPATCHED, stop
    assert left == {False, True}                    # interrupted on both sides of the save


def test_a_confirmation_that_could_not_be_saved_does_not_count():
    fail = []

    def on_write(row):
        if fail:
            raise OSError("disk")

    journal = MemoryJournal(on_write=on_write)
    first, second = sent_and_waited_for(journal)
    fail.append(1)
    with pytest.raises(OSError):
        by_read_back(journal, first)
    fail.clear()
    journal.settle(first.action_id, S.FAILED)
    assert journal.dispatch(second.action_id).current_state == S.DISPATCHED


def failing_journal():
    """A journal, and a list: while the list holds something, every save of an entry fails."""
    fail = []

    def on_write(row):
        if fail:
            raise OSError("disk")

    return MemoryJournal(on_write=on_write), fail


def not_saved(fail, journal, entry):
    """`entry` is confirmed by read-back and the save of it fails."""
    fail.append(1)
    with pytest.raises(OSError):
        by_read_back(journal, entry)
    fail.clear()


def test_a_confirmation_made_after_one_that_was_not_saved_counts_from_when_it_was_made():
    journal, fail = failing_journal()
    first = asked(journal, "r1")
    journal.dispatch(first.action_id)
    journal.settle(first.action_id, S.ACKNOWLEDGED_UNVERIFIED)
    not_saved(fail, journal, first)
    meanwhile = asked(journal, "r2")                    # waiting when the confirmation below is made
    by_a_person(journal, first)
    with pytest.raises(DuplicateIntent):
        journal.dispatch(meanwhile.action_id)


def test_a_confirmation_that_was_not_saved_does_not_hide_an_earlier_one_of_the_intent():
    journal, fail = failing_journal()
    waiting, one = asked(journal, "r0"), asked(journal, "r1")
    confirm(journal, one)
    two = asked(journal, "r2")                          # asked after `one` was confirmed: meant again
    journal.dispatch(two.action_id)
    journal.settle(two.action_id, S.ACKNOWLEDGED_UNVERIFIED)
    not_saved(fail, journal, two)
    journal.settle(two.action_id, S.FAILED)
    with pytest.raises(DuplicateIntent):
        journal.dispatch(waiting.action_id)


def confirmed_again(journal, entry):
    with pytest.raises(JournalError):                   # `verified` is final, so this one is refused
        by_read_back(journal, entry)


def claimed(journal, entry):
    journal.claim(entry.action_id, "done")              # a later save of the verified entry


@pytest.mark.parametrize("afterwards", [confirmed_again, claimed])
def test_nothing_after_a_confirmation_moves_it_later(afterwards):
    journal = MemoryJournal()
    first = asked(journal, "r1")
    confirm(journal, first)
    anew = asked(journal, "r2")                         # asked after it: means the write again
    afterwards(journal, first)
    assert journal.dispatch(anew.action_id).current_state == S.DISPATCHED
