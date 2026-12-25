"""Step 1A: the action journal on its own. Offline."""
import dataclasses
import json

import pytest

from hermes_agent import ActionRecord, JournalError, MemoryJournal, WriteState, current_action
from hermes_agent.journal import DuplicateIntent, acting, intent_key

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
