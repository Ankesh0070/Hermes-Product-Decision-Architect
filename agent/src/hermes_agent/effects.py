"""The states of a write, which change from one to another is allowed, and what a run's writes add up to. Plain data and fixed
rules: standard library only, no I/O. docs/STEP1_WRITE_TRUTH_DESIGN.md is the design."""


class WriteState:
    REQUESTED = "requested"                              # asked for; nothing has been sent
    DISPATCHED = "dispatched"                            # sent to the tool; what came of it is not recorded yet
    ACKNOWLEDGED_UNVERIFIED = "acknowledged_unverified"  # accepted by the tool; the effect has not been read back
    VERIFIED = "verified"                                # read back, or recorded by a person who checked
    PARTIALLY_COMPLETED = "partially_completed"
    FAILED = "failed"                                    # shown that nothing changed
    UNKNOWN_WRITE = "unknown_write"                      # it may or may not have happened
    RECONCILIATION_REQUIRED = "reconciliation_required"  # it may have happened and has to be checked before any repeat
    REFUSED = "refused"                                  # never sent: a check or an approval said no
    CANCELLED = "cancelled"                              # never sent: the caller cancelled first
    ALL = (REQUESTED, DISPATCHED, ACKNOWLEDGED_UNVERIFIED, VERIFIED, PARTIALLY_COMPLETED, FAILED, UNKNOWN_WRITE,
           RECONCILIATION_REQUIRED, REFUSED, CANCELLED)


# A write that was sent and ends in one of these may have changed something: the same intent is not sent again.
OPEN = frozenset({WriteState.DISPATCHED, WriteState.ACKNOWLEDGED_UNVERIFIED, WriteState.PARTIALLY_COMPLETED,
                  WriteState.UNKNOWN_WRITE, WriteState.RECONCILIATION_REQUIRED})
# Of those, the ones that nothing says how they ended: no other write of the same request goes out beside one.
BLOCKING = OPEN - {WriteState.ACKNOWLEDGED_UNVERIFIED}

_S = WriteState
TRANSITIONS = {
    _S.REQUESTED: frozenset({_S.DISPATCHED, _S.REFUSED, _S.CANCELLED, _S.RECONCILIATION_REQUIRED}),
    # `refused` after dispatch: the runner turned the call down before the handler was reached. `reconciliation_required`: a
    # person settles a call whose outcome was never recorded
    _S.DISPATCHED: frozenset({_S.ACKNOWLEDGED_UNVERIFIED, _S.PARTIALLY_COMPLETED, _S.FAILED, _S.UNKNOWN_WRITE, _S.REFUSED,
                              _S.RECONCILIATION_REQUIRED}),
    _S.ACKNOWLEDGED_UNVERIFIED: frozenset({_S.VERIFIED, _S.FAILED, _S.RECONCILIATION_REQUIRED}),
    _S.UNKNOWN_WRITE: frozenset({_S.VERIFIED, _S.FAILED, _S.RECONCILIATION_REQUIRED}),
    _S.PARTIALLY_COMPLETED: frozenset({_S.RECONCILIATION_REQUIRED}),
    _S.RECONCILIATION_REQUIRED: frozenset({_S.VERIFIED, _S.FAILED}),
    _S.VERIFIED: frozenset(), _S.FAILED: frozenset(), _S.REFUSED: frozenset(), _S.CANCELLED: frozenset(),
}

ALREADY_DONE = "already_done"          # this run sent it, and reading it back again just now found it
NOT_REPEATED = "not_repeated"          # not sent again, and it could not be read back as being in place
IN_PLACE = "in_place"                  # read back just now as being in place, but this run did not send it


class Completion:
    """What the writes of one run add up to. Only `completed` and `no_write` count as success."""
    COMPLETED = "completed"
    NO_WRITE = "no_write"
    UNCONFIRMED = "unconfirmed"
    STOPPED = "stopped"                  # the writes are verified, but the run did not finish
    FAILED = "failed"
    PARTIAL = "partial"
    UNKNOWN = "unknown"
    GOOD = frozenset({COMPLETED, NO_WRITE})


def allowed(old: str, new: str) -> bool:
    return new in TRANSITIONS.get(old, frozenset())


def completion(rows, *, run_done: bool, steps_ok: bool = True, unrecorded: bool = False) -> str:
    """`rows` is (state, reason) of each journal entry of the run; `unrecorded` that a write was asked for and could not be
    written down, so it was not sent. The worst of them decides."""
    counts_as = {ALREADY_DONE: _S.VERIFIED, IN_PLACE: _S.ACKNOWLEDGED_UNVERIFIED}      # any other refusal is one
    states = {counts_as.get(why, state) if state == _S.REFUSED else state for state, why in rows}
    if states & {_S.DISPATCHED, _S.UNKNOWN_WRITE, _S.RECONCILIATION_REQUIRED}:
        return Completion.UNKNOWN
    if _S.PARTIALLY_COMPLETED in states:
        return Completion.PARTIAL
    if unrecorded or states & {_S.REQUESTED, _S.FAILED, _S.REFUSED, _S.CANCELLED}:
        return Completion.FAILED
    if _S.ACKNOWLEDGED_UNVERIFIED in states:
        return Completion.UNCONFIRMED
    if states - {_S.VERIFIED}:                           # a state this does not know is never a success
        return Completion.UNKNOWN
    if not states:
        return Completion.NO_WRITE
    if not run_done:
        return Completion.STOPPED
    return Completion.COMPLETED if steps_ok else Completion.PARTIAL


_SEVERITY = (Completion.UNKNOWN, Completion.PARTIAL, Completion.FAILED, Completion.UNCONFIRMED, Completion.STOPPED,
             Completion.COMPLETED, Completion.NO_WRITE)


def worst(values) -> str:
    """Of several completions, the one furthest from success. A word this does not know counts as `unknown`."""
    ranked = [_SEVERITY.index(v) if v in _SEVERITY else 0 for v in values]
    return _SEVERITY[min(ranked)] if ranked else Completion.NO_WRITE


def standing(entries: tuple) -> tuple:
    """Without the attempts that were never sent and whose intent was verified **afterwards**: a check that refused a write
    until something had been read is no failure of the write. A refusal that comes after the verified write stays: it was
    asked for again and not carried out. `entries` are in the order they were asked for."""
    later: set = set()
    kept = []
    for e in reversed(entries):
        if e.current_state == _S.VERIFIED:
            later.add(e.intent_key)
        if not (e.current_state == _S.REFUSED and e.dispatched_at is None and e.error_class != ALREADY_DONE
                and e.intent_key in later):
            kept.append(e)
    return tuple(reversed(kept))


__all__ = ["WriteState", "Completion", "OPEN", "BLOCKING", "TRANSITIONS", "ALREADY_DONE", "NOT_REPEATED", "IN_PLACE", "allowed",
           "completion", "worst", "standing"]
