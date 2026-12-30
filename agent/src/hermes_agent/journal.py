"""The action journal: the one place that says what became of each write. Standard library only, no I/O.

The model can not reach it: it is no tool, a handler is given only the ids of its own action, and only the loop and the
application call it. A change that can not be written does not happen: a journal that stores (hermes_store.FileJournal) writes in
`_commit`, and `on_write` is given each entry, both before the change counts.

Two levels, kept apart. An `ActionRecord` is one write and has a `WriteState`. A `RunRecord` is one run, or an orchestrated run
with its tasks under it; its `completion` is worked out here from the actions and is never given by a caller.

A request key is two hashes, `<request id>.<tenant>`: the id is held by the tenant that first wrote under it, and no other
tenant writes under that id until it is released.

A `ReleaseRecord` is one release of a request id. It is only ever added: the entries it names stay as they are and stop holding
the id. Nothing releases by itself.

A `RequestRecord` is the ordered list of a request's writes, in request mode (verify.RequestPolicy). It is on record, with an
entry for each write, before anything is sent, and it says from then on what the request is. It holds each write whole, its
arguments included, so that another process can carry the list out: a journal file in request mode holds what the writes say.

An entry holds ids, the tool's name, fixed words, hashes, and two short phrases that are cleaned and redacted before they arrive
here (`target` and the server's own sentence). No argument, result or model text in an entry.
"""
import contextlib
import contextvars
import dataclasses
import hashlib
import itertools
import json
import secrets
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Protocol

from .effects import (ALREADY_DONE, BLOCKING, IN_PLACE, NOT_REPEATED, OPEN, Completion, WriteState, allowed, completion, standing,
                      worst)
from .types import Stop

_CURRENT: contextvars.ContextVar = contextvars.ContextVar("hermes_current_action", default=None)


class JournalError(ValueError):
    """A change the journal does not allow."""


class DuplicateIntent(JournalError):
    """The same wish, already carried out: confirmed after this entry's run had started, or confirmed for the same request."""


class RequestConflict(JournalError):
    """The request id is in use for something else: its first run did not ask for this intent."""


class TenantConflict(JournalError):
    """The request id is held by another tenant. Nothing was written down."""


class RequestSpent(JournalError):
    """This request already sent this intent, and what came of it does not verify it. It is not sent a second time."""


class NotNow(JournalError):
    """Not sent now, and nothing is recorded as wrong with the write itself. `word` is one fixed word that says why."""

    def __init__(self, word: str):
        self.word = word
        super().__init__(f"the write is not sent now: {word}")


class ReleaseRefused(JournalError):
    """Nothing was released or changed. `why` is one fixed word."""

    def __init__(self, why: str):
        self.why = why
        super().__init__(f"the request id was not released: {why}")


RELEASE_EVENT = "reservation_released"
RELEASE_REASONS = ("user_cancelled", "approval_denied", "approval_expired", "not_sent_confirmed")
# a write never sent whose effect may be there all the same: it keeps its request id
_MAY_EXIST = (ALREADY_DONE, NOT_REPEATED, IN_PLACE, "reconciliation_required", "unknown_outcome")
NOT_DECLARED = "not_declared"          # a write noted down because its list could not be saved
MADE_SINCE = "made_since"              # evidence on an entry not sent: the open write it met is confirmed made
BESIDE = "beside"                      # evidence on an entry: another request's write of this was open when it was asked for
IN_HAND = "in_hand"                    # evidence on an entry: another request sent this while its run had it still to send


@dataclass(frozen=True)
class ActionRecord:
    action_id: str
    intent_key: str                        # the same caller asking for the same tool with the same arguments
    idempotency_key: str                   # what a handler may pass to its service
    tool_name: str
    operation: str
    target: str
    requested_at: float
    dispatched_at: Optional[float] = None
    completed_at: Optional[float] = None
    current_state: str = WriteState.REQUESTED
    approval_state: str = "not_required"   # not_required | pending_approval | approved | denied | stale | no_approver | not_asked
    receipt: str = ""
    readback: str = ""                     # "" | passed | failed | unclear
    evidence: tuple = ()                   # (source, hash or id) pairs
    error_class: str = ""
    retry_count: int = 0                   # earlier entries of the same intent; the loop itself never repeats a write
    reconciliation_required: bool = False  # sent, and not settled: the same intent is not sent again
    user_visible_claim: str = ""           # the server's sentence about this entry, when one was delivered
    run_id: str = ""
    principal_id: str = ""
    call_n: int = 0
    request_key: str = ""                  # "<request id hash>.<tenant hash>"; "" when the application gave no id
    payload_key: str = ""                  # hash of what is written, whoever asks: what one request's runs are compared by
    owner_key: str = ""                    # hash of the whole id of who asked (`principal_id` is cut at 64 characters)


def _sent(record: ActionRecord) -> bool:
    """Did it reach the tool, as far as is known? A call the runner turned down after dispatch did not."""
    return record.dispatched_at is not None and record.current_state != WriteState.REFUSED


def seen_in_place(record: ActionRecord) -> bool:
    """Not sent by this entry, and the request id it is under never sends that write: a read-back showed it made already, it
    was not to be made again, or the open write it met has since been confirmed."""
    return record.dispatched_at is None and (
        (record.current_state == WriteState.REFUSED and record.error_class in (IN_PLACE, NOT_REPEATED))
        or any(pair[0] == MADE_SINCE for pair in record.evidence))


def _speaks_of_it(record: ActionRecord) -> bool:
    """Does this entry say what became of an earlier send of its intent? A refusal of its own (an approval, a check, a
    limit) does not: it only says that this run sent nothing."""
    if record.current_state in (WriteState.REFUSED, WriteState.CANCELLED, WriteState.REQUESTED):
        return record.error_class in (ALREADY_DONE, NOT_REPEATED)
    return True


_TURNED_DOWN = ("denied", "stale", "no_approver")     # the answer is in, and it was not a yes


def _shadow(record: ActionRecord) -> bool:
    """An entry put to nobody because another run was on the same write: it sent nothing and is no write of its own."""
    return (record.dispatched_at is None and record.approval_state == "not_asked"
            and record.current_state in (WriteState.REQUESTED, WriteState.RECONCILIATION_REQUIRED))


def _keeps_the_id(record: ActionRecord) -> str:
    """Why this write keeps its request id for good, "" when it does not."""
    if record.dispatched_at is not None:
        return "dispatched"
    if _shadow(record):                                  # the write it stood beside says for itself what became of it
        return ""
    never_sent = record.current_state in (WriteState.REQUESTED, WriteState.REFUSED, WriteState.CANCELLED)
    met = {pair[0] for pair in record.evidence}
    if (not never_sent or record.error_class in _MAY_EXIST or seen_in_place(record) or BESIDE in met
            or (IN_HAND in met and record.current_state == WriteState.REQUESTED)):      # and nothing says what came of it
        return "effect_may_exist"
    return ""


def _found_not_sent(record: ActionRecord) -> bool:
    """A person has looked and says it was not sent."""
    return any(pair[0] == "person" for pair in record.evidence)


def owner_hash(principal: str) -> str:
    """Who asked, told from the whole of their id."""
    return _hashed("owner/1", principal)


def same_request_id(one: str, other: str) -> bool:
    """Are two request keys of the same request id, whoever's?"""
    return bool(one) and bool(other) and one.partition(".")[0] == other.partition(".")[0]


def list_not_saved(rows: tuple, payloads: Optional[set] = None) -> bool:
    """Is what a request id holds what a list that could not be saved left behind? Then nothing was sent under it, and a list
    that has each of the writes noted down (`payloads`) may still be declared."""
    return (bool(rows) and rows[0].error_class == NOT_DECLARED and all(r.dispatched_at is None for r in rows)
            and (payloads is None or all(r.payload_key in payloads for r in rows if r.error_class == NOT_DECLARED)))


def bound_elsewhere(rows: tuple, payload: str, run_id: str) -> bool:
    """`rows` are one request's entries, oldest first. Its first run says what the request is: a later run that asks for
    something else is using the id for another thing."""
    if not rows or rows[0].run_id == run_id:
        return False
    return not any(r.run_id == rows[0].run_id and r.payload_key == payload for r in rows)


@dataclass(frozen=True)
class RunRecord:
    run_id: str
    parent_run_id: str
    principal_id: str
    kind: str                              # run | orchestration | task
    started_at: float
    ended_at: Optional[float] = None
    status: str = "running"                # running | ended | interrupted
    stop: str = ""                         # why it ended
    completion: str = ""                   # what its writes added up to when it ended: derived, never passed in


@dataclass(frozen=True)
class ReleaseRecord:
    """One release of a request id, for the record. It is added and never changed or removed."""
    event: str                             # reservation_released
    request_key: str
    request_id: str                        # as the application gave it
    generation: int                        # 0 for the first release of this key, then 1, 2, ...
    intent_keys: tuple                     # what the id was held for
    entries: tuple                         # (action_id, state, approval_state) of each entry that no longer holds it
    reason: str                            # one of RELEASE_REASONS
    by: str
    released_at: float


@dataclass(frozen=True)
class DeclaredWrite:
    """One write of a declared request, whole: the list can be carried out from the journal alone."""
    seq: int                               # its place in the list, from 0
    child_key: str                         # a hash of `child_write_key`
    child_write_key: str                   # the key the application's write has in its request
    payload_key: str                       # the fingerprint: tool, operation, target and canonical arguments
    tool_name: str
    operation: str
    permission: str
    mode: str                              # the request's, on each of its writes
    target: tuple                          # what `resources` names for it, sorted
    arguments: str                         # what the tool is called with, as canonical JSON and as first asked
    after: tuple = ()                      # the places of the writes it waits for
    needs_step: bool = False               # it also waits for a step that is no write, which no write in `after` waits for
    waits_on: str = ""                     # a hash of what tells those steps from others, "" for none


@dataclass(frozen=True)
class RequestRecord:
    """A request's writes in their order. It is added and never changed; a release of the id ends it."""
    request_key: str
    generation: int                        # how often the id had been released when it was declared
    run_id: str                            # the run that declared it
    owner_key: str
    mode: str
    writes: tuple                          # DeclaredWrite
    digest: str                            # of all of it that an approval is bound to (write_plan_digest)
    declared_at: float


@dataclass(frozen=True)
class Reservation:
    """What one request id holds now."""
    generation: int                        # how often it has been released: a release names this number
    entries: tuple                         # the entries holding it, oldest first
    why: str                               # "" when it may be released, else the word a release would be refused with
    # these four only for a declared request; `status` also where its list could not be saved
    status: str = ""                       # in_progress | blocked | done | resumable | ended_incomplete | not_declared
    mode: str = ""
    digest: str = ""
    writes: tuple = ()                     # (seq, tool, verified | unverified | blocking | failed | not_sent) of each write

    @property
    def releasable(self) -> bool:
        return not self.why


class ActionJournal(Protocol):
    def open_run(self, run_id: str, *, kind: str = "run", parent_run_id: str = "", principal_id: str = "",
                 request_key: str = "", owner_key: str = "") -> RunRecord: ...

    def close_run(self, run_id: str, *, stop: str, steps_ok: bool = True, unrecorded: bool = False,
                  request_key: str = "") -> RunRecord: ...

    def request(self, *, intent_key: str, run_id: str, principal_id: str, tool_name: str, operation: str, target: str,
                call_n: int = 0, request_key: str = "", payload_key: str = "", owner_key: str = "",
                error_class: str = "") -> ActionRecord: ...       # given only as "not_declared", and only in request mode

    # A person is asked only where `reserve` answers `pending_approval`. `not_asked` is refused with its `error_class`, or
    # left to `dispatch` to refuse where that is "". A `not_asked` entry is never sent.
    def reserve(self, *, intent_key: str, run_id: str, principal_id: str, tool_name: str, operation: str, target: str,
                call_n: int = 0, request_key: str = "", payload_key: str = "", owner_key: str = "") -> ActionRecord: ...

    def held_by_another_tenant(self, request_key: str) -> bool: ...

    def answered(self, action_id: str, approval_state: str) -> ActionRecord: ...

    def request_entries(self, request_key: str) -> tuple: ...

    def carried(self, run_id: str, request_key: str) -> tuple: ...

    # the last three are given only for a write of a declared request
    def dispatch(self, action_id: str, *, approval_state: str = "not_required", child_write_key: str = "",
                 plan_digest: str = "", call_n: int = 0) -> ActionRecord: ...

    def settle(self, action_id: str, state: str, *, error_class: str = "", receipt: str = "", readback: str = "",
               evidence: tuple = (), approval_state: str = "", call_n: int = 0) -> ActionRecord: ...

    def claim(self, action_id: str, sentence: str) -> None: ...

    def open_actions(self, intent_key: str) -> tuple: ...

    def entries(self, run_id: str) -> tuple: ...

    # these four are asked of a journal only where a VerificationPolicy names a permission to release
    def reservation(self, request_key: str) -> Reservation: ...

    def release(self, request_key: str, *, request_id: str, generation: int, reason: str, by: str,
                holder: str = "") -> ReleaseRecord: ...

    def releases(self, request_key: str = "") -> tuple: ...

    def confirm_not_sent(self, action_id: str, *, request_key: str, by: str) -> ActionRecord: ...

    # these are asked of a journal only in request mode, which also needs `durable` to be True and `run_record`
    def lease(self, request_key: str, run_id: str, *, owner_key: str) -> str: ...

    def end_lease(self, run_id: str) -> None: ...

    def declare(self, *, run_id: str, request_key: str, principal_id: str, owner_key: str, mode: str, writes: tuple) -> tuple: ...

    def declared(self, request_key: str) -> Optional[RequestRecord]: ...


INTENT_VERSION = "intent/2"             # how an intent is keyed; a change here makes every key another one


def _hashed(*parts: Any) -> str:
    text = json.dumps(parts, sort_keys=True, separators=(",", ":"), allow_nan=False)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def intent_key(principal_id: str, tool: str, arguments: Mapping, *, action: str = "", target: tuple = (),
               roots: tuple = ()) -> str:
    """One caller (`principal_id`, with the tenant where there is one), one tool and action, one target, one set of
    arguments. `arguments` are the canonical ones (plan.intent_arguments), `roots` the directories its paths are under
    (plan.tool_roots), and the target is what the application's `resources` names for them."""
    return _hashed(INTENT_VERSION, principal_id, tool, action or tool, sorted(target), dict(arguments), sorted(roots))


def digest(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()


def child_hash(child_write_key: str) -> str:
    return _hashed("child/1", child_write_key)


def write_plan_digest(request_key: str, owner_key: str, mode: str, writes: tuple) -> str:
    """What an approval is bound to besides its own call: the whole ordered list, what waits for what, and the mode."""
    return _hashed("write-plan/1", request_key, owner_key, mode, [dataclasses.asdict(w) for w in writes])


def _identity(writes: tuple) -> tuple:
    """What tells one write list from another. Not the arguments as written: two spellings of one call are one write, and
    `payload_key` is what they share. `needs_step` and `waits_on` count: a step that is no write, added, dropped or
    replaced, makes another list."""
    return tuple(dataclasses.replace(w, arguments="") for w in writes)


def child_status(rows: tuple, payload_key: str) -> tuple:
    """(where one write of a request stands, its entries that were sent). `verified` and `unverified` were accepted, and are
    never sent again; `blocking` may or may not have happened; `failed` changed nothing and is closed under this id;
    `not_sent` may still be sent. `unverified` and `failed` with no sent entry: it is made already, or is not to be made
    again, and it is not sent under this id either; the latest such entry says which."""
    sent = tuple(r for r in rows if r.payload_key == payload_key and _sent(r))
    states = {r.current_state for r in sent}
    if WriteState.VERIFIED in states:
        return "verified", sent
    if states & BLOCKING:
        return "blocking", sent
    if WriteState.ACKNOWLEDGED_UNVERIFIED in states:
        return "unverified", sent
    if sent:
        return "failed", sent
    seen = [r for r in rows if r.payload_key == payload_key and seen_in_place(r)]
    if seen:
        return ("failed" if seen[-1].error_class == NOT_REPEATED else "unverified"), sent
    return "not_sent", sent


def current_action() -> Optional[tuple]:
    """Inside a handler: (action_id, idempotency_key) of the write being made, else None."""
    return _CURRENT.get()


@contextlib.contextmanager
def acting(record: Optional[ActionRecord]):
    token = _CURRENT.set(None if record is None else (record.action_id, record.idempotency_key))
    try:
        yield
    finally:
        _CURRENT.reset(token)


def _proven(readback: str, evidence: tuple) -> bool:
    """What `verified` stands on: a read-back that passed and is on record, or a person's finding."""
    sources = {pair[0] for pair in evidence}
    return "person" in sources or (readback == "passed" and "readback" in sources)


def _load(raw: Mapping) -> ActionRecord:
    names = {f.name for f in dataclasses.fields(ActionRecord)}
    if not isinstance(raw, Mapping) or set(raw) != names:
        raise JournalError("a saved entry does not have the fields of an ActionRecord")
    record = ActionRecord(**{**raw, "evidence": tuple(tuple(pair) for pair in raw["evidence"])})
    if record.current_state not in WriteState.ALL or not record.action_id:
        raise JournalError("a saved entry has no known state")
    if record.current_state == WriteState.VERIFIED and not _proven(record.readback, record.evidence):
        raise JournalError("a saved entry is verified with nothing that verifies it")
    return record


def _load_run(raw: Mapping) -> RunRecord:
    names = {f.name for f in dataclasses.fields(RunRecord)}
    if not isinstance(raw, Mapping) or set(raw) != names or not raw["run_id"]:
        raise JournalError("a saved run does not have the fields of a RunRecord")
    record = RunRecord(**raw)
    if record.status == "running":                  # the process ended before the run did
        record = dataclasses.replace(record, status="interrupted", completion=Completion.UNKNOWN)
    return record


def _load_release(raw: Mapping, rows: Mapping, before: tuple, released: frozenset) -> ReleaseRecord:
    """A saved release has to fit the entries it names: one that does not would free an id something still holds."""
    names = {f.name for f in dataclasses.fields(ReleaseRecord)}
    if not isinstance(raw, Mapping) or set(raw) != names:
        raise JournalError("a saved release does not have the fields of a ReleaseRecord")
    record = ReleaseRecord(**{**raw, "intent_keys": tuple(raw["intent_keys"]),
                              "entries": tuple(tuple(entry) for entry in raw["entries"])})
    if record.event != RELEASE_EVENT or record.reason not in RELEASE_REASONS or not record.request_key:
        raise JournalError("a saved release is of no known kind")
    if record.generation != sum(1 for r in before if r.request_key == record.request_key):
        raise JournalError("a saved release is out of order")
    named = [action_id for action_id, _state, _approval in record.entries]
    if not named or len(set(named)) != len(named) or released.intersection(named):
        raise JournalError("a saved release names no entry, or one twice")
    for action_id in named:
        row = rows.get(action_id)
        # a second run that was turned away leaves an unreconciled entry, which is released with the write it stood beside
        turned_away = row is not None and _shadow(row) and row.current_state == WriteState.RECONCILIATION_REQUIRED
        if (row is None or row.request_key != record.request_key or row.dispatched_at is not None
                or not (turned_away or row.current_state in (WriteState.REFUSED, WriteState.CANCELLED))):
            raise JournalError("a saved release does not fit its entries")
    if record.intent_keys != tuple(dict.fromkeys(rows[action_id].intent_key for action_id in named)):
        raise JournalError("a saved release does not fit its entries")
    return record


def _load_request(raw: Mapping, before: tuple) -> RequestRecord:
    """A saved write list has to fit itself and its digest: one that does not would hold a request to another list, or have
    another write sent from it."""
    names = {f.name for f in dataclasses.fields(RequestRecord)}
    parts = {f.name for f in dataclasses.fields(DeclaredWrite)}
    if not isinstance(raw, Mapping) or set(raw) != names or not all(
            isinstance(write, Mapping) and set(write) == parts for write in raw["writes"]):
        raise JournalError("a saved request does not have the fields of a RequestRecord")
    writes = tuple(DeclaredWrite(**{**write, "target": tuple(write["target"]), "after": tuple(write["after"])})
                   for write in raw["writes"])
    record = RequestRecord(**{**raw, "writes": writes})
    if (not record.request_key or any(write.seq != place for place, write in enumerate(writes))
            or record.digest != write_plan_digest(record.request_key, record.owner_key, record.mode, writes)):
        raise JournalError("a saved request does not fit its digest")
    if any(write.child_key != child_hash(write.child_write_key) or write.mode != record.mode
           or not isinstance(json.loads(write.arguments), dict) for write in writes):
        raise JournalError("a saved write list does not fit itself")
    if any(r.request_key == record.request_key and r.generation == record.generation for r in before):
        raise JournalError("a saved request is declared twice")
    return record


class MemoryJournal:
    """Safe to use from several threads. It remembers for as long as the process does: hermes_store.FileJournal keeps it."""

    durable = False           # does what it is told outlast the process? Request mode takes only a journal that says so

    def __init__(self, records: tuple = (), *, runs: tuple = (), releases: tuple = (), requests: tuple = (),
                 on_write: Optional[Callable] = None, now: Callable[[], float] = time.time):
        self._rows: dict = {}
        self._runs: dict = {}
        self._releases: tuple = ()
        self._released: frozenset = frozenset()       # action ids that no longer hold their request id
        self._requests: tuple = ()                    # RequestRecord, oldest first
        self._leases: dict = {}                       # request_key -> the run that works on it, while that one is running
        self._for: dict = {}                          # run_id -> request key, of the runs open in this process
        self._owners: dict = {}                       # run_id -> owner_key, of the runs of a request made in this process
        self._on_write, self._now = on_write, now
        self._lock = threading.RLock()
        # the order of things in this process: when each run started (a task counts from its parent) and each entry was asked
        # for, and when each confirmation was begun: read it with `_confirmed_since`
        self._order = itertools.count(1)
        self._started: dict = {}
        self._asked: dict = {}
        self._confirming: dict = {}                   # intent_key -> {action_id: mark}
        for raw in records:
            record = _load(raw)
            if record.current_state == WriteState.DISPATCHED:        # the process ended while the call was running
                record = dataclasses.replace(record, current_state=WriteState.UNKNOWN_WRITE, error_class="restart",
                                             reconciliation_required=True)
            self._rows[record.action_id] = record
        for raw in runs:
            run = _load_run(raw)
            self._runs[run.run_id] = run
        for raw in releases:
            release = _load_release(raw, self._rows, self._releases, self._released)
            self._releases += (release,)
            self._released |= {action_id for action_id, _state, _approval in release.entries}
        for raw in requests:
            self._requests += (_load_request(raw, self._requests),)

    # ------------------------------------------------------------------------------------------------ writing
    def _commit(self, rows: Mapping, runs: Mapping, releases: Optional[tuple] = None,
                requests: Optional[tuple] = None) -> None:
        """A journal that stores writes the whole of what is about to count. Raising keeps the change out. `releases` is given
        when a release is what changes, `requests` when a write list is declared."""

    def _put(self, record: ActionRecord, *beside: ActionRecord) -> ActionRecord:
        """`beside`: entries that change with it, in the same write: all of them count, or none."""
        changed = {each.action_id: each for each in (record, *beside)}
        if self._on_write is not None:
            for each in changed.values():
                self._on_write(dataclasses.asdict(each))
        self._commit({**self._rows, **changed}, self._runs)
        self._rows.update(changed)
        return record

    def _put_run(self, run: RunRecord) -> RunRecord:
        self._commit(self._rows, {**self._runs, run.run_id: run})
        self._runs[run.run_id] = run
        return run

    def open_run(self, run_id: str, *, kind: str = "run", parent_run_id: str = "", principal_id: str = "",
                 request_key: str = "", owner_key: str = "") -> RunRecord:
        """`request_key`: the request this run is of. While it is open, that request is not released."""
        with self._lock:
            if not run_id or run_id in self._runs:
                raise JournalError("a run has an id of its own")
            if parent_run_id and parent_run_id not in self._runs:
                raise JournalError("the parent run is not on record")
            run = self._put_run(RunRecord(run_id, parent_run_id, principal_id, kind, self._now()))
            mark = next(self._order)
            self._started[run_id] = self._started.get(parent_run_id, mark)
            if request_key:
                self._for[run_id] = request_key
            if owner_key:
                self._owners[run_id] = owner_key
            return run

    def close_run(self, run_id: str, *, stop: str, steps_ok: bool = True, unrecorded: bool = False,
                  request_key: str = "") -> RunRecord:
        """The caller says why the run ended and can only make the result worse. What the writes add up to is read from the
        actions, the runs under this one, and what the same request left unverified (`carried`)."""
        with self._lock:
            run = self._runs.get(run_id)
            if run is None or run.status != "running":
                raise JournalError("there is no open run of that id")
            done = stop == Stop.DONE
            counted = standing(self.entries(run_id)) + self.carried(run_id, request_key)
            own = completion([(e.current_state, e.error_class) for e in counted], run_done=done, steps_ok=steps_ok,
                             unrecorded=unrecorded)
            total = worst((own, *(child.completion if child.status == "ended" else Completion.UNKNOWN
                                  for child in self.child_runs(run_id))))
            if total == Completion.COMPLETED and not (done and steps_ok):
                total = Completion.STOPPED if not done else Completion.PARTIAL
            ended = self._put_run(dataclasses.replace(run, status="ended", ended_at=self._now(), stop=stop, completion=total))
            self._for.pop(run_id, None)
            return ended

    def request(self, *, intent_key: str, run_id: str, principal_id: str, tool_name: str, operation: str, target: str,
                call_n: int = 0, request_key: str = "", approval_state: str = "not_required",
                payload_key: str = "", owner_key: str = "", error_class: str = "") -> ActionRecord:
        with self._lock:                                 # looked and written under one lock: the first tenant holds the id
            if self._of_another_tenant(request_key):
                raise TenantConflict("this request id is held by another tenant")
            return self._put(self._new_record(
                intent_key=intent_key, run_id=run_id, principal_id=principal_id, tool_name=tool_name, operation=operation,
                target=target, call_n=call_n, request_key=request_key, approval_state=approval_state, payload_key=payload_key,
                owner_key=owner_key, error_class=error_class))

    def _new_record(self, *, intent_key: str, run_id: str, principal_id: str, tool_name: str, operation: str, target: str,
                    call_n: int, request_key: str, approval_state: str, payload_key: str, owner_key: str,
                    error_class: str = "") -> ActionRecord:
        """An entry that is not yet on record. Called under the lock."""
        action_id = secrets.token_hex(16)
        earlier = sum(1 for r in self._rows.values() if r.intent_key == intent_key)
        self._asked[action_id] = next(self._order)
        idempotency = _hashed("idem/1", request_key, intent_key) if request_key else action_id
        # asked while another request's write of it is open: on record from the first save, not from a later one that may fail
        beside = tuple((BESIDE, r.action_id) for r in self.open_actions(intent_key)
                       if request_key and r.request_key != request_key)
        return ActionRecord(action_id, intent_key, idempotency, tool_name, operation, target, self._now(), retry_count=earlier,
                            run_id=run_id, principal_id=principal_id, call_n=call_n, request_key=request_key,
                            approval_state=approval_state, payload_key=payload_key or intent_key,
                            owner_key=owner_key or owner_hash(principal_id), error_class=error_class, evidence=beside)

    def reserve(self, *, intent_key: str, run_id: str, principal_id: str, tool_name: str, operation: str, target: str,
                call_n: int = 0, request_key: str = "", payload_key: str = "", owner_key: str = "") -> ActionRecord:
        """The entry written before a person is asked: from here on the request id is held for it, however its run ends.

        `pending_approval`: ask. `not_asked`: nobody is asked, and `error_class` is the word the write is refused with, ""
        where the request already sent it and what became of that is the answer. Only the holder is asked, and only about a
        write that was never sent and that no other run is on. Decided and written under one lock."""
        with self._lock:
            payload_key = payload_key or intent_key
            rows = self.request_entries(request_key)
            answer, word = "not_asked", ""
            if self._bound_elsewhere(rows, request_key, payload_key, run_id):
                word = "request_conflict"
            elif any(r.payload_key == payload_key and (_sent(r) or seen_in_place(r)) for r in rows):
                pass
            elif any(r.payload_key == payload_key and r.run_id != run_id and self._on_its_way(r, rows) for r in rows):
                word = "reconciliation_required"
            elif rows and rows[0].owner_key != (owner_key or owner_hash(principal_id)):
                word = "request_conflict"
            elif self._beside_unsettled(rows, run_id, payload_key):
                word = "request_unsettled"
            else:
                answer = "pending_approval"
            return self.request(intent_key=intent_key, run_id=run_id, principal_id=principal_id, tool_name=tool_name,
                                operation=operation, target=target, call_n=call_n, request_key=request_key,
                                payload_key=payload_key, owner_key=owner_key, approval_state=answer, error_class=word)

    def _bound_elsewhere(self, rows: tuple, request_key: str, payload: str, run_id: str) -> bool:
        """As `bound_elsewhere`. With a write list on record it is the list that says what the request is, not its first run:
        that one may be a run that could not save the list, and noted down only some of its writes."""
        declared = self.declared(request_key) if request_key else None
        if declared is None:
            return bound_elsewhere(rows, payload, run_id)
        return all(w.payload_key != payload for w in declared.writes)

    def _on_its_way(self, record: ActionRecord, rows: tuple) -> bool:
        """Is a run that is still going about to send this entry, or asking a person whether it may? Only the holder of the
        request, the user of its first entry, can have one."""
        run = self._runs.get(record.run_id)
        return (record.current_state == WriteState.REQUESTED and record.approval_state not in _TURNED_DOWN + ("not_asked",)
                and record.owner_key == rows[0].owner_key and run is not None and run.status == "running"
                and not self._bound_elsewhere(rows, record.request_key, record.payload_key, record.run_id))

    def answered(self, action_id: str, approval_state: str) -> ActionRecord:
        """What came of asking. The write itself stays as it is: not sent."""
        with self._lock:
            record = self._rows[action_id]
            if record.current_state != WriteState.REQUESTED:
                raise JournalError("only a write that has not been sent awaits an answer")
            return self._put(dataclasses.replace(record, approval_state=approval_state))

    @staticmethod
    def _beside_unsettled(rows: tuple, run_id: str, payload: str) -> bool:
        """Has another run of the request sent another write that nothing says the end of? A write beside it could be the
        same one in other words."""
        return any(r.run_id != run_id and r.payload_key != payload and _sent(r) and r.current_state in BLOCKING for r in rows)

    def dispatch(self, action_id: str, *, approval_state: str = "not_required", child_write_key: str = "",
                 plan_digest: str = "", call_n: int = 0) -> ActionRecord:
        """Written before the tool is called: two runs that want the same thing send it once. Refused while another entry of
        the same intent is open, and, with DuplicateIntent, when one was confirmed after this run started. A run that starts
        after the confirmation means it anew, and it is sent, unless it is of the same request id: that sends an intent once.
        Under a request id only its holder sends, and no entry that was put to nobody is sent."""
        with self._lock:
            record = self._rows[action_id]
            if record.current_state != WriteState.REQUESTED:
                raise JournalError("only a requested action is sent")
            key = record.request_key
            asked = self.request_entries(key)
            if self._bound_elsewhere(asked, key, record.payload_key, record.run_id):
                raise RequestConflict("this request id was used for something else")
            before = [r for r in asked if r.payload_key == record.payload_key and r.action_id != action_id and _sent(r)]
            if any(other.action_id != action_id for other in self.open_actions(record.intent_key)) or any(
                    r.current_state in OPEN for r in before):          # another user's send of it, open under another key
                raise JournalError("the same intent is open")
            if any(r.current_state == WriteState.VERIFIED for r in before):
                raise DuplicateIntent("this request already carried this intent out")
            if before:
                raise RequestSpent("this request already sent this intent")
            if any(r.payload_key == record.payload_key and seen_in_place(r) for r in asked):     # this entry included
                raise RequestSpent("this request saw this write in place, and does not send it")
            if any(self._left_unsaid(r, record) for r in asked):
                raise RequestSpent("this request had this write in hand when it was sent, and nothing says why it did not")
            since = self._started.get(record.run_id, self._asked.get(action_id, 0))       # neither: an entry read from disk
            if any(not key or not other or other == key for other in self._confirmed_since(record.intent_key, since)):
                raise DuplicateIntent("the same intent was confirmed while this run was going on")
            if asked:
                holder = record.owner_key == asked[0].owner_key
                ahead = [r for r in asked if r.run_id != record.run_id and r.payload_key == record.payload_key
                         and self._on_its_way(r, asked)]
                # beside a write another run has put to a person, nothing goes: the answer may yet be no
                if ahead and (not holder or any(r.approval_state in ("pending_approval", "approved") for r in ahead)):
                    self._put(dataclasses.replace(record, approval_state="not_asked"))       # it stands beside that one
                    raise JournalError("another run of this request is on this write")
                if not holder:
                    raise RequestConflict("this request id is held by another user")
            if record.approval_state == "not_asked":
                raise JournalError("nobody was asked about this write")
            self._may_go(record, asked, child_write_key, plan_digest)
            going = dataclasses.replace(record, current_state=WriteState.DISPATCHED, dispatched_at=self._now(),
                                        approval_state=approval_state, reconciliation_required=True,
                                        call_n=call_n or record.call_n)
            return self._put(going, *self._asking_beside(going))

    def _asking_beside(self, going: ActionRecord) -> tuple:
        """What other requests' running runs have asked for and not sent, of the write that goes out now: noted on their
        entries in the same write, so that no later save has to succeed for it to be known."""
        return tuple(dataclasses.replace(r, evidence=tuple(r.evidence) + ((IN_HAND, going.action_id),))
                     for r in self._rows.values()
                     if r.intent_key == going.intent_key and r.request_key not in ("", going.request_key)
                     and r.current_state == WriteState.REQUESTED and self._running(r.run_id))

    def _left_unsaid(self, earlier: ActionRecord, record: ActionRecord) -> bool:
        """Is this an earlier run's entry of the same write, in hand when another request sent it and confirmed made since,
        that says nothing of why it was not sent: its refusal was not saved, or the process died?"""
        if (earlier.payload_key != record.payload_key or earlier.run_id == record.run_id or self._running(earlier.run_id)
                or earlier.current_state != WriteState.REQUESTED or earlier.approval_state in _TURNED_DOWN):
            return False
        made = (self._rows.get(value) for source, value in earlier.evidence if source == IN_HAND)
        return any(other is not None and other.current_state == WriteState.VERIFIED for other in made)

    def _may_go(self, record: ActionRecord, rows: tuple, child_write_key: str, plan_digest: str) -> None:
        """What else holds before a write of a request is sent. Another run's write that may or may not have happened stops
        every other write of the request. A declared request sends only what is on its list, under the key it has there,
        approved for that very list, by the run that holds the request, after what it waits for is verified."""
        if self._beside_unsettled(rows, record.run_id, record.payload_key):
            raise NotNow("request_unsettled")
        declared = self.declared(record.request_key) if record.request_key else None
        if declared is None:
            if child_write_key or plan_digest:
                raise NotNow("plan_changed")
            return
        if not child_write_key or plan_digest != declared.digest:
            raise NotNow("plan_changed")
        child = next((w for w in declared.writes if w.child_key == child_hash(child_write_key)), None)
        if child is None or child.payload_key != record.payload_key:
            raise RequestConflict("this write is not the one on record under its key")
        if self._leases.get(record.request_key) != record.run_id:
            raise NotNow("request_busy")
        if any(child_status(rows, declared.writes[seq].payload_key)[0] != "verified" for seq in child.after):
            raise NotNow("dependency_open")

    def _confirmed_since(self, intent_key: str, since: int) -> tuple:
        """The request keys of the entries of this intent confirmed after `since`. A mark is noted before `verified` is saved,
        so it counts only once the entry says `verified`: a save that did not happen confirmed nothing."""
        return tuple(self._rows[action_id].request_key for action_id, mark in self._confirming.get(intent_key, {}).items()
                     if mark > since and self._rows[action_id].current_state == WriteState.VERIFIED)

    def settle(self, action_id: str, state: str, *, error_class: str = "", receipt: str = "", readback: str = "",
               evidence: tuple = (), approval_state: str = "", call_n: int = 0) -> ActionRecord:
        with self._lock:
            if action_id in self._released:          # the release on record names the state it was in: it stays so
                raise JournalError("a released entry does not change")
            if any(pair[0] == "person" for pair in evidence):
                raise JournalError("a person's finding is recorded with reconcile")
            record = self._rows[action_id]
            if state == WriteState.VERIFIED and not _proven(readback or record.readback,
                                                            tuple(record.evidence) + tuple(evidence)):
                raise JournalError("nothing is verified without a read-back or a person's finding")
            # "plan_changed" stays: a listed write that reads differently today was not asked for as something else
            if (state in (WriteState.REFUSED, WriteState.CANCELLED) and record.dispatched_at is None
                    and error_class != "plan_changed"
                    and self._bound_elsewhere(self.request_entries(record.request_key), record.request_key,
                                              record.payload_key, record.run_id)):
                error_class = "request_conflict"    # whatever else turned it down, the id was used for something else
            # the open write it is refused beside may have been confirmed between the look and this line
            if (error_class == "reconciliation_required" and record.dispatched_at is None and record.request_key
                    and any(other != record.request_key
                            for other in self._confirmed_since(record.intent_key, self._asked.get(action_id, 0)))):
                evidence = tuple(evidence) + ((MADE_SINCE, ""),)
            if call_n and record.dispatched_at is None:     # on record before it was asked about: numbered by when given up
                self._put(dataclasses.replace(record, call_n=call_n))
            return self._change(action_id, state, error_class=error_class, receipt=receipt, readback=readback,
                                evidence=evidence, approval_state=approval_state)

    def _change(self, action_id: str, state: str, *, error_class: str = "", receipt: str = "", readback: str = "",
                evidence: tuple = (), approval_state: str = "") -> ActionRecord:
        with self._lock:
            record = self._rows[action_id]
            if state == WriteState.DISPATCHED or not allowed(record.current_state, state):
                raise JournalError(f"{record.current_state} does not become {state}")
            proof = tuple(record.evidence) + tuple(evidence)
            changed = dataclasses.replace(
                record, current_state=state, completed_at=self._now(), evidence=proof,
                error_class=error_class or record.error_class, receipt=receipt or record.receipt,
                readback=readback or record.readback, approval_state=approval_state or record.approval_state,
                reconciliation_required=state in OPEN and record.dispatched_at is not None)
            # before the save: noted after it, a Ctrl+C in between left the entry verified and a run already going sent again
            if state == WriteState.VERIFIED:
                self._confirming.setdefault(record.intent_key, {})[action_id] = next(self._order)
            return self._put(changed, *(self._refused_beside(changed) if state == WriteState.VERIFIED else ()))

    def _refused_beside(self, made: ActionRecord) -> tuple:
        """The entries of other requests that met this write open and did not send it. It is confirmed made now, so they are
        marked, in the same write: their request ids do not send it, however their own run ended. Confirmed not made, they are
        left as they are. Met it: asked for while it was open (`BESIDE`); refused because it was open; or in hand when it was
        sent (`IN_HAND`), unless the run that sent it got an answer and read it back itself: then nothing was ever in doubt.
        Both notes are made by an earlier save, so no save after it has to succeed. Called before the confirmation is put:
        `_rows` still has the state it comes from."""
        noted, sender = [(BESIDE, made.action_id)], self._rows[made.action_id]
        if not (sender.current_state == WriteState.ACKNOWLEDGED_UNVERIFIED and self._running(sender.run_id)):
            noted.append((IN_HAND, made.action_id))
        return tuple(dataclasses.replace(r, evidence=tuple(r.evidence) + ((MADE_SINCE, made.action_id),))
                     for r in self._rows.values()
                     if r.intent_key == made.intent_key and r.request_key not in ("", made.request_key)
                     and r.dispatched_at is None and not seen_in_place(r)
                     and (r.error_class == "reconciliation_required" or any(pair in r.evidence for pair in noted)))

    def claim(self, action_id: str, sentence: str) -> None:
        with self._lock:
            self._put(dataclasses.replace(self._rows[action_id], user_visible_claim=sentence))

    def reconcile(self, action_id: str, outcome: str, *, by: str) -> ActionRecord:
        """For the application, when a person has looked: the open action happened (`verified`) or did not (`failed`)."""
        if outcome not in (WriteState.VERIFIED, WriteState.FAILED):
            raise JournalError('a person records "verified" or "failed"')
        if not isinstance(by, str) or not by.strip():
            raise JournalError("a finding names who made it")
        with self._lock:
            record = self._rows[action_id]
            if record.dispatched_at is None or record.current_state not in OPEN:
                raise JournalError("there is nothing open to reconcile")
            if self._running(self._leases.get(record.request_key)):
                raise JournalError("a run is working on this request")
            if record.current_state != WriteState.RECONCILIATION_REQUIRED:
                self._change(action_id, WriteState.RECONCILIATION_REQUIRED)
            return self._change(action_id, outcome, evidence=(("person", by[:64]),))

    # ------------------------------------------------------------------------------------------------ a declared request
    def lease(self, request_key: str, run_id: str, *, owner_key: str) -> str:
        """One run at a time works on a request: "" when that is now this one, else why not. A user who does not hold the
        request is never given it. It lasts as long as the run does."""
        with self._lock:
            declared, rows = self.declared(request_key), self.request_entries(request_key)
            holder = declared.owner_key if declared else rows[0].owner_key if rows else ""
            if holder and holder != owner_key:
                return "request_conflict"
            other = self._leases.get(request_key)
            if other != run_id and self._running(other):
                return "request_busy"
            self._leases[request_key] = run_id
            return ""

    def end_lease(self, run_id: str) -> None:
        """For when a run is over however it ended: one that never closed is on record as interrupted. It is over even when
        that can not be saved (this raises then): its lease is let go and it counts as interrupted here, and the next save that
        works writes that down, as a restart reads it."""
        with self._lock:
            self._leases = {key: held for key, held in self._leases.items() if held != run_id}
            run = self._runs.get(run_id)
            if run is None or run.status != "running":
                return
            over = dataclasses.replace(run, status="interrupted", completion=Completion.UNKNOWN)
            self._runs[run_id] = over                   # before the save: one that fails does not keep the run going
            self._for.pop(run_id, None)
            self._put_run(over)

    def _running(self, run_id: Optional[str]) -> bool:
        run = self._runs.get(run_id or "")
        return run is not None and run.status == "running"

    def declare(self, *, run_id: str, request_key: str, principal_id: str, owner_key: str, mode: str, writes: tuple) -> tuple:
        """The request's whole write list, on record with an entry for each write that has not been sent, in one change:
        (the RequestRecord, {seq: entry}). A list that is not the one on record changes nothing and is refused:
        RequestConflict for a write that is another one (a changed tool, target or argument under a key, or a key the list
        does not have), NotNow("plan_changed") for the same writes in another shape or mode.

        `writes`: of each, a mapping of child_write_key, intent_key, payload_key, tool_name, operation, permission, target
        (what the entry calls it), resources, arguments (canonical JSON), after (places in this list), needs_step, call_n and
        approval_state. The list keeps the arguments: the journal's file holds what the writes say."""
        with self._lock:
            if self._of_another_tenant(request_key):
                raise TenantConflict("this request id is held by another tenant")
            rows, found = self.request_entries(request_key), self.declared(request_key)
            if (found.owner_key if found else rows[0].owner_key if rows else owner_key) != owner_key:
                raise RequestConflict("this request id is held by another user")
            if self._leases.get(request_key) != run_id or not self._running(run_id):
                raise NotNow("request_busy")
            listed = tuple(DeclaredWrite(
                seq=seq, child_key=child_hash(w["child_write_key"]), child_write_key=w["child_write_key"],
                payload_key=w["payload_key"], tool_name=w["tool_name"], operation=w["operation"], permission=w["permission"],
                mode=mode, target=tuple(w["resources"]), arguments=w["arguments"], after=tuple(w["after"]),
                needs_step=w["needs_step"], waits_on=w.get("waits_on", ""))
                for seq, w in enumerate(writes))
            if len({w.child_key for w in listed}) != len(listed) or len({w.payload_key for w in listed}) != len(listed):
                raise RequestConflict("a write is listed twice")
            if found is None and rows and not list_not_saved(rows, {w.payload_key for w in listed}):
                raise RequestConflict("this request id was used without a write list")
            plan = write_plan_digest(request_key, owner_key, mode, listed)
            if found is not None:
                known = {w.child_key: w.payload_key for w in found.writes}
                if any(known.get(w.child_key) != w.payload_key for w in listed):
                    raise RequestConflict("a write is not the one on record under its key")
                if _identity(listed) != _identity(found.writes):
                    raise NotNow("plan_changed")
            made = {w.seq: self._new_record(
                        intent_key=given["intent_key"], run_id=run_id, principal_id=principal_id, tool_name=w.tool_name,
                        operation=w.operation, target=given["target"], call_n=given["call_n"], request_key=request_key,
                        approval_state=given["approval_state"], payload_key=w.payload_key, owner_key=owner_key)
                    for w, given in zip(listed, writes) if child_status(rows, w.payload_key)[0] == "not_sent"}
            record = found or RequestRecord(request_key, len(self.releases(request_key)), run_id, owner_key, mode, listed, plan,
                                            self._now())
            requests = self._requests if found else self._requests + (record,)
            entries = {entry.action_id: entry for entry in made.values()}
            if self._on_write is not None:
                for entry in entries.values():
                    self._on_write(dataclasses.asdict(entry))
            self._commit({**self._rows, **entries}, self._runs, requests=requests)          # one write: all of it, or none
            self._rows.update(entries)
            self._requests = requests
            return record, made

    def declared(self, request_key: str) -> Optional[RequestRecord]:
        """The write list the request holds now: the one declared since its last release."""
        with self._lock:
            generation = len(self.releases(request_key))
            return next((r for r in self._requests if r.request_key == request_key and r.generation == generation), None)

    # ------------------------------------------------------------------------------------------------ reading
    def get(self, action_id: str) -> Optional[ActionRecord]:
        with self._lock:
            return self._rows.get(action_id)

    def open_actions(self, intent_key: str) -> tuple:
        """What was sent for this intent and is not settled."""
        with self._lock:
            return tuple(r for r in self._rows.values()
                         if r.intent_key == intent_key and r.dispatched_at is not None and r.current_state in OPEN)

    def request_entries(self, request_key: str) -> tuple:
        """The entries that hold one request, oldest first; nothing for "" (no request id was given). A released one is still
        on record and holds nothing."""
        with self._lock:
            return tuple(r for r in self._rows.values()
                         if request_key and r.request_key == request_key and r.action_id not in self._released)

    def _of_another_tenant(self, request_key: str) -> bool:
        with self._lock:
            return any(r.request_key != request_key and same_request_id(r.request_key, request_key)
                       and r.action_id not in self._released for r in self._rows.values())

    def held_by_another_tenant(self, request_key: str) -> bool:
        """Is this request id held, by an entry not released, under another tenant's key? Asked before a run begins; `request`
        looks again for itself, under the lock it writes under."""
        return self._of_another_tenant(request_key)

    # ------------------------------------------------------------------------------------------------ releasing a request id
    # For the application only, through Agent.release_request. Reserving, dispatching and releasing take the one lock, so each
    # sees the other whole or not at all.
    def _run_is_open(self, request_key: str) -> bool:
        of_it = {r.run_id for r in self.request_entries(request_key)}
        of_it.update(run_id for run_id, key in self._for.items() if key == request_key)
        return any(run_id in self._runs and self._runs[run_id].status == "running" for run_id in of_it)

    def _unproven(self, record: ActionRecord) -> bool:
        """Nothing on record shows that its run ended without sending it, and nobody has said so."""
        if record.current_state == WriteState.REQUESTED:      # a release only ever names a write that has been given up
            return True
        run = self._runs.get(record.run_id)
        return (run is None or run.status == "interrupted") and not _found_not_sent(record)

    def _held(self, request_key: str) -> tuple:
        """(entries, the word a release is refused with or "")."""
        entries = self.request_entries(request_key)
        kept = {_keeps_the_id(r) for r in entries}
        for word in ("dispatched", "effect_may_exist"):
            if word in kept:
                return entries, word
        if self._run_is_open(request_key):
            return entries, "run_still_running"
        if not entries:
            return entries, "nothing_held"
        if any(self._unproven(r) for r in entries):
            return entries, "reconciliation_required_first"
        # in hand when another request sent it, and nothing says yet what became of that send: a released id asks anew, and
        # would send it again should it turn out made. Not asked of a release on record, which stays readable.
        sent = (self._rows.get(value) for r in entries for source, value in r.evidence if source == IN_HAND)
        if any(other is not None and other.current_state in OPEN for other in sent):
            return entries, "other_write_open"
        return entries, ""

    def reservation(self, request_key: str) -> Reservation:
        with self._lock:
            entries, why = self._held(request_key)
            held = Reservation(len(self.releases(request_key)), entries, why)
            declared = self.declared(request_key)
            if declared is None:
                return dataclasses.replace(held, status=NOT_DECLARED) if list_not_saved(entries) else held
            found = [child_status(entries, w.payload_key)[0] for w in declared.writes]

            def can_still_go(seq: int) -> bool:          # not sent, and nothing it waits for is closed or unconfirmed
                return found[seq] == "not_sent" and all(
                    found[dep] == "verified" or can_still_go(dep) for dep in declared.writes[seq].after)

            if self._running(self._leases.get(request_key)):
                status = "in_progress"
            elif "blocking" in found:
                status = "blocked"
            elif all(state in ("verified", "unverified") for state in found):
                status = "done"
            else:
                status = "resumable" if any(map(can_still_go, range(len(found)))) else "ended_incomplete"
            return dataclasses.replace(held, status=status, mode=declared.mode, digest=declared.digest,
                                       writes=tuple((w.seq, w.tool_name, state) for w, state in zip(declared.writes, found)))

    def releases(self, request_key: str = "") -> tuple:
        """Every release, oldest first; of one request when its key is given."""
        with self._lock:
            return tuple(r for r in self._releases if not request_key or r.request_key == request_key)

    def release(self, request_key: str, *, request_id: str, generation: int, reason: str, by: str,
                holder: str = "") -> ReleaseRecord:
        """`holder`: an `owner_hash`, for a caller who may release only what is theirs; "" for an operator.

        Free the id for another intent, when no run of the request is open and nothing of it can have had an effect.
        `generation` is how often it had been released when the caller looked: asked again, the same release is given back and
        what was reserved since is left alone."""
        named = all(isinstance(value, str) and value.strip() for value in (request_key, request_id, by))
        if not named or reason not in RELEASE_REASONS or type(generation) is not int or generation < 0:
            raise ReleaseRefused("bad_request")
        with self._lock:
            done = self.releases(request_key)
            if generation < len(done):
                if holder and self._rows[done[generation].entries[0][0]].owner_key != holder:
                    raise ReleaseRefused("not_the_holder")
                return done[generation]
            if generation > len(done):
                raise ReleaseRefused("unknown_generation")
            entries, why = self._held(request_key)
            if holder and entries and entries[0].owner_key != holder:        # the first entry says whose request it is
                raise ReleaseRefused("not_the_holder")
            if why:
                raise ReleaseRefused(why)
            record = ReleaseRecord(RELEASE_EVENT, request_key, request_id, generation,
                                   tuple(dict.fromkeys(r.intent_key for r in entries)),
                                   tuple((r.action_id, r.current_state, r.approval_state) for r in entries),
                                   reason, by[:64], self._now())
            # nothing is written that the next open would refuse to read
            _load_release(dataclasses.asdict(record), self._rows, self._releases, self._released)
            releases, released = self._releases + (record,), self._released | {r.action_id for r in entries}
            self._commit(self._rows, self._runs, releases)          # one write: all of it counts, or none
            # One call into C, so an interrupt can not leave the record here and its entries still held: released again from
            # there, it would be written twice, and the next open would refuse the file.
            vars(self).update(_releases=releases, _released=released)
            return record

    def confirm_not_sent(self, action_id: str, *, request_key: str, by: str) -> ActionRecord:
        """For the application, when a person has looked: the write a run left behind was not sent. It releases nothing."""
        if not isinstance(by, str) or not by.strip():
            raise ReleaseRefused("bad_request")
        with self._lock:
            record = next((r for r in self.request_entries(request_key) if r.action_id == action_id), None)
            if record is None:
                raise ReleaseRefused("not_held")
            why = _keeps_the_id(record)
            if why:
                raise ReleaseRefused(why)
            run = self._runs.get(record.run_id)
            if run is not None and run.status == "running":
                raise ReleaseRefused("run_still_running")
            if _found_not_sent(record):
                return record
            finding = (("person", by[:64]),)
            if record.current_state == WriteState.REQUESTED:
                return self._change(action_id, WriteState.CANCELLED, error_class="interrupted", evidence=finding)
            return self._put(dataclasses.replace(record, evidence=tuple(record.evidence) + finding))

    def carried(self, run_id: str, request_key: str) -> tuple:
        """What other runs of the same request left behind, where no entry of this run speaks of it: a write sent and never
        verified is still unsettled, and a write asked for and never sent is still not carried out. A run that says nothing
        about either has not completed the request. The request's first run answers only for what it asked for itself; every
        other run takes in each write never sent under the id, one turned down as a conflict included.

        A run refused as a conflict says nothing of a write another run is still awaiting approval for, and beside a
        conflict an unsettled write is shown as `reconciliation_required`. A run by a user who does not hold the request is
        shown a write it did not ask for as one entry that names nothing (`_unnamed`). These are views: nothing on record
        changes."""
        with self._lock:
            rows = self.request_entries(request_key)
            if not rows:
                return ()
            first_run = rows[0].run_id == run_id
            spoken = {r.payload_key for r in rows if r.run_id == run_id and _speaks_of_it(r)}
            mine = {r.payload_key for r in rows if r.run_id == run_id}
            sent = {r.payload_key for r in rows if _sent(r)}
            done = {r.payload_key for r in rows if r.current_state == WriteState.VERIFIED}
            run = self._runs.get(run_id)
            who = self._owners.get(run_id) or ("" if run is None else owner_hash(run.principal_id))
            refused = any(r.run_id == run_id and r.error_class == "request_conflict" for r in rows)
            put = {r.payload_key for r in rows if r.approval_state != "not_asked"}
            declared = self.declared(request_key)
            listed = None if declared is None else {w.payload_key for w in declared.writes}
            left: dict = {}
            for r in rows:
                if r.run_id == run_id or r.payload_key in done or (_shadow(r) and r.payload_key in put):
                    continue
                if listed is not None and r.payload_key not in listed and not _sent(r):
                    continue                    # an attempt at something that is not on the list is no write of the request
                if r.owner_key != who and r.payload_key not in mine:
                    continue                    # another user's write is shown only to a run that asked for that very write
                if _sent(r):
                    if r.payload_key not in spoken:
                        left[r.payload_key] = r
                elif not first_run and r.payload_key not in sent | mine:
                    run = self._runs.get(r.run_id)
                    going = r.current_state == WriteState.REQUESTED and run is not None and run.status == "running"
                    if going and refused and r.approval_state == "pending_approval":
                        continue
                    if (going and r.approval_state not in _TURNED_DOWN
                            and not self._bound_elsewhere(rows, request_key, r.payload_key, r.run_id)):
                        # its run is still going and may yet send it: this is a view, nothing on record changes
                        r = dataclasses.replace(r, current_state=WriteState.RECONCILIATION_REQUIRED)
                    left[r.payload_key] = r
            conflicted = refused or any(r.error_class == "request_conflict" for r in left.values())
            if conflicted:
                left = {key: dataclasses.replace(r, current_state=WriteState.RECONCILIATION_REQUIRED)
                        if _sent(r) and r.current_state in OPEN else r for key, r in left.items()}
            if who == rows[0].owner_key:
                return tuple(left.values())
            return tuple(left.values()) + self._unnamed(rows, done | spoken | set(left), conflicted)

    def _unnamed(self, rows: tuple, told: set, conflicted: bool) -> tuple:
        """What a user who does not hold the request is told of the holder's writes not in `told`: that something is open,
        or that something was not done. Not what: no tool, target, entry or run of the holder's is in it."""
        theirs = [r for r in rows if r.owner_key == rows[0].owner_key and r.payload_key not in told and not _shadow(r)]
        if any(r.current_state in OPEN or self._on_its_way(r, rows) for r in theirs):
            state, word = WriteState.RECONCILIATION_REQUIRED, "reconciliation_required"
        elif theirs and not conflicted:
            state, word = WriteState.REFUSED, "request_conflict"
        else:
            return ()
        return (ActionRecord("", "", "", "", "", "", 0.0, current_state=state, approval_state="not_asked",
                             error_class=word),)

    def entries(self, run_id: str) -> tuple:
        """A run's actions in the order of their call numbers: one reserved and then given up counts from when it was given up."""
        with self._lock:
            return tuple(sorted((r for r in self._rows.values() if r.run_id == run_id), key=lambda r: r.call_n))

    def run_record(self, run_id: str) -> Optional[RunRecord]:
        with self._lock:
            return self._runs.get(run_id)

    def child_runs(self, run_id: str) -> tuple:
        with self._lock:
            return tuple(r for r in self._runs.values() if r.parent_run_id == run_id)

    def tree_entries(self, run_id: str) -> tuple:
        """The actions of a run and of every run under it."""
        with self._lock:
            under = tuple(e for child in self.child_runs(run_id) for e in self.tree_entries(child.run_id))
            return self.entries(run_id) + under

    def snapshot(self) -> list:
        with self._lock:
            return [dataclasses.asdict(r) for r in self._rows.values()]

    def run_snapshot(self) -> list:
        with self._lock:
            return [dataclasses.asdict(r) for r in self._runs.values()]


__all__ = ["ActionRecord", "RunRecord", "ActionJournal", "MemoryJournal", "JournalError", "DuplicateIntent", "current_action", "intent_key",
           "digest", "TenantConflict", "same_request_id", "owner_hash", "NotNow", "DeclaredWrite", "RequestRecord", "child_status",
           "child_hash", "write_plan_digest",
           "ReleaseRecord", "Reservation", "ReleaseRefused", "RELEASE_REASONS"]
