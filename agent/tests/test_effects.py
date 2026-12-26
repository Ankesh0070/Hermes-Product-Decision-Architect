"""Step 1A (docs/STEP1_WRITE_TRUTH_DESIGN.md): which write states may follow which, and what a run's writes add up to."""
import itertools

import pytest

from hermes_agent import Completion, WriteState
from hermes_agent.effects import ALREADY_DONE, OPEN, TRANSITIONS, allowed, completion

S = WriteState


def test_every_state_has_a_row_and_only_known_states_follow():
    assert set(TRANSITIONS) == set(S.ALL) and len(S.ALL) == 10
    assert all(after <= set(S.ALL) for after in TRANSITIONS.values())


@pytest.mark.parametrize("end", [S.VERIFIED, S.FAILED, S.REFUSED, S.CANCELLED])
def test_an_end_state_is_not_left(end):
    assert TRANSITIONS[end] == frozenset()


def test_verified_is_reached_only_from_a_write_that_was_sent():
    before = {old for old in S.ALL if allowed(old, S.VERIFIED)}
    assert before == {S.ACKNOWLEDGED_UNVERIFIED, S.UNKNOWN_WRITE, S.RECONCILIATION_REQUIRED}
    assert not allowed(S.DISPATCHED, S.VERIFIED) and not allowed(S.REQUESTED, S.VERIFIED)


def test_a_write_that_was_sent_can_not_be_settled_as_cancelled():
    assert {old for old in S.ALL if allowed(old, S.CANCELLED)} == {S.REQUESTED}


def test_what_is_open():
    assert OPEN == {S.DISPATCHED, S.ACKNOWLEDGED_UNVERIFIED, S.PARTIALLY_COMPLETED, S.UNKNOWN_WRITE,
                    S.RECONCILIATION_REQUIRED}


def of(*states, **kw):
    kw.setdefault("run_done", True)
    return completion([(state, "") for state in states], **kw)


def test_completion_of_a_run():
    assert of() == Completion.NO_WRITE
    assert of(S.VERIFIED) == Completion.COMPLETED
    assert of(S.VERIFIED, run_done=False) == Completion.STOPPED
    assert of(S.VERIFIED, steps_ok=False) == Completion.PARTIAL
    assert of(S.ACKNOWLEDGED_UNVERIFIED) == Completion.UNCONFIRMED
    for state in (S.FAILED, S.REFUSED, S.CANCELLED, S.REQUESTED):
        assert of(S.VERIFIED, state) == Completion.FAILED
    assert of(S.PARTIALLY_COMPLETED, S.FAILED) == Completion.PARTIAL
    for state in (S.UNKNOWN_WRITE, S.RECONCILIATION_REQUIRED, S.DISPATCHED):
        assert of(S.VERIFIED, S.PARTIALLY_COMPLETED, state) == Completion.UNKNOWN
    assert of(unrecorded=True) == Completion.FAILED
    assert completion([(S.REFUSED, ALREADY_DONE)], run_done=True) == Completion.COMPLETED


def test_only_verified_writes_or_none_count_as_success():
    for size in (1, 2):
        for states in itertools.combinations_with_replacement(S.ALL, size):
            assert (of(*states) in Completion.GOOD) == (set(states) == {S.VERIFIED}), states
    assert of("something_new") not in Completion.GOOD
