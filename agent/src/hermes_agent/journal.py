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

An entry holds ids, the tool's name, fixed words, hashes, and two short phrases that are cleaned and redacted before they arrive
here (`target` and the server's own sentence). No argument, result or model text.
"""
import contextlib
import contextvars
import dataclasses
import functools
import hashlib
import inspect
import itertools
import json
import math
import secrets
import sys
import threading
import time
from dataclasses import dataclass
from typing import Any, Callable, Mapping, Optional, Protocol

from .effects import ALREADY_DONE, IN_PLACE, NOT_REPEATED, OPEN, Completion, WriteState, allowed, completion, standing, worst
from .types import Stop

_CURRENT: contextvars.ContextVar = contextvars.ContextVar("hermes_current_action", default=None)
_LOOK_AGAIN = 0.01                         # seconds between two looks at the writes close() waits for


class JournalError(ValueError):
    """A change the journal does not allow."""


class JournalBusy(JournalError):
    """close() gave up waiting for a write under way, or another journal object, here or elsewhere, holds the file."""


class DuplicateIntent(JournalError):
    """The same wish, already carried out: confirmed after this entry's run had started, or confirmed for the same request."""


class RequestConflict(JournalError):
    """The request id is in use for something else: its first run did not ask for this intent."""


class TenantConflict(JournalError):
    """The request id is held by another tenant. Nothing was written down."""


class RequestSpent(JournalError):
    """This request already sent this intent, and what came of it does not verify it. It is not sent a second time."""


class ReleaseRefused(JournalError):
    """Nothing was released or changed. `why` is one fixed word."""

    def __init__(self, why: str):
        self.why = why
        super().__init__(f"the request id was not released: {why}")


RELEASE_EVENT = "reservation_released"
RELEASE_REASONS = ("user_cancelled", "approval_denied", "approval_expired", "not_sent_confirmed")
# a write never sent whose effect may be there all the same: it keeps its request id
_MAY_EXIST = (ALREADY_DONE, NOT_REPEATED, IN_PLACE, "reconciliation_required", "unknown_outcome")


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
    if not never_sent or record.error_class in _MAY_EXIST:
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
class Reservation:
    """What one request id holds now."""
    generation: int                        # how often it has been released: a release names this number
    entries: tuple                         # the entries holding it, oldest first
    why: str                               # "" when it may be released, else the word a release would be refused with

    @property
    def releasable(self) -> bool:
        return not self.why


class Send:
    """One write on its way: from just before `dispatch` until its result is on record, or it is given up. The loop makes one
    for each call of a writing tool. Setting `over` is what ends it: one store, so that a Ctrl+C can not leave behind a send
    that nothing ends, with a `close()` waiting for it."""
    __slots__ = ("action_id", "thread", "reached", "over")

    def __init__(self):
        self.action_id, self.thread = "", 0
        self.reached = False                               # the loop is about to call the tool, or has
        self.over = False


# A journal may also have `begin_send`, `end_send` and `may_call` (see MemoryJournal). The loop uses them where they are; a
# journal without them holds nothing back while a write is on its way.
class ActionJournal(Protocol):
    def open_run(self, run_id: str, *, kind: str = "run", parent_run_id: str = "", principal_id: str = "",
                 request_key: str = "", owner_key: str = "") -> RunRecord: ...

    def close_run(self, run_id: str, *, stop: str, steps_ok: bool = True, unrecorded: bool = False,
                  request_key: str = "") -> RunRecord: ...

    def request(self, *, intent_key: str, run_id: str, principal_id: str, tool_name: str, operation: str, target: str,
                call_n: int = 0, request_key: str = "", payload_key: str = "", owner_key: str = "") -> ActionRecord: ...

    # A person is asked only where `reserve` answers `pending_approval`. `not_asked` is refused with its `error_class`, or
    # left to `dispatch` to refuse where that is "". A `not_asked` entry is never sent.
    def reserve(self, *, intent_key: str, run_id: str, principal_id: str, tool_name: str, operation: str, target: str,
                call_n: int = 0, request_key: str = "", payload_key: str = "", owner_key: str = "") -> ActionRecord: ...

    def held_by_another_tenant(self, request_key: str) -> bool: ...

    def answered(self, action_id: str, approval_state: str) -> ActionRecord: ...

    def request_entries(self, request_key: str) -> tuple: ...

    def carried(self, run_id: str, request_key: str) -> tuple: ...

    def dispatch(self, action_id: str, *, approval_state: str = "not_required") -> ActionRecord: ...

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


def _turn(operation, by_deadline=False):
    """`operation` as one turn at the journal's lock, which once it has the lock notes whether close() had been called by then:
    one that has it when close() is called saves all it means to, and one that gets it later saves nothing. An operation that
    calls another is still in the first one's turn. `by_deadline`: the operation's first argument says until when the lock is
    waited for (on `time.monotonic`, None for as long as it takes), and JournalBusy after that.

    A journal waits for its thread lock here, so that a Ctrl+C can not leave it held. `map` and `extend`
    run in C: Python raises nothing between the lock being had and `had` saying so, which a call of `acquire` followed by `try`
    does not promise. Neither does a `with`: CPython 3.14 can skip its exit when a signal comes as the enter returns
    (python/cpython#148874), and 3.10 can when an error leaves the body. The latter is also why each cleanup here opens a
    `try` of its own: 3.10 handles a waiting signal before the first instruction of a `finally` that an error has reached,
    unless that instruction is a `try`, and the rest of the block would be skipped."""
    @functools.wraps(operation)
    def turn(self, *args, **kwargs):
        had = []
        try:
            wait = args[0] - time.monotonic() if by_deadline and args[0] is not None else None
            limit = () if wait is None else ((min(max(0.0, wait), threading.TIMEOUT_MAX),),)
            had.extend(map(self._turn_lock.acquire, (True,), *limit))        # one line on purpose: see above
            if had != [True]:
                raise JournalBusy("another operation is still under way; the journal takes nothing more, and close() has not "
                                  "finished")
            noted = self._turn_late
            try:
                if noted is None:
                    self._turn_late = self._close_called
                return operation(self, *args, **kwargs)
            finally:
                try:                                                # not to be taken out: see above
                    self._turn_late = noted
                finally:
                    pass
        finally:
            try:                                                    # not to be taken out either
                if had == [True]:
                    self._turn_lock.release()
            finally:
                # close() was called from inside this operation, which could not wait there. The outermost one this thread is in
                # finishes it now, also when the wait for the lock was cut short and the operation never began
                if (self._release_due is not None and self._release_due == threading.get_ident()
                        and self._frame_in(_TURN_CODE, sys._getframe().f_back) is None):
                    self._release_due = None
                    if self._frame_in(_CLOSING_CODE, sys._getframe().f_back) is None:     # else: a step of a close() under way
                        self._run_close(None)
    return turn


def _in_turns(cls):
    """Makes a turn of every public operation of `cls`, ones added there later included. Not of close(): it waits for the
    sends, and they need the lock to end."""
    for name, value in list(vars(cls).items()):
        if not name.startswith("_") and name != "close" and inspect.isfunction(value):
            setattr(cls, name, _turn(value))
    return cls


@_in_turns
class MemoryJournal:
    """Safe to use from several threads. It remembers for as long as the process does: hermes_store.FileJournal keeps it.

    After `close()` nothing more is sent or written, and what is on record can still be read."""

    _closing = False                           # set by close() once the operation under way is done: nothing is written after
    _close_called = False                      # close() has been called
    _turn_late: Optional[bool] = None          # during a turn: whether close() had been called, when the turn got the lock
    _release_due: Optional[int] = None         # the thread that called close() from inside one of its own operations

    def __init__(self, records: tuple = (), *, runs: tuple = (), releases: tuple = (), on_write: Optional[Callable] = None,
                 now: Callable[[], float] = time.time):
        self._rows: dict = {}
        self._runs: dict = {}
        self._releases: tuple = ()
        self._released: frozenset = frozenset()       # action ids that no longer hold their request id
        self._for: dict = {}                          # run_id -> request key, of the runs open in this process
        self._owners: dict = {}                       # run_id -> owner_key, of the runs of a request made in this process
        self._on_write, self._now = on_write, now
        self._turn_lock = threading.RLock()           # the journal's lock: `_turn` waits for it, nothing else does
        # what the operations take inside their turn: nothing. Taking the real lock there a second time, with a `with`, could
        # leave it held after a Ctrl+C (see `_turn`), and a close() on another thread would then never get it
        self._lock = contextlib.nullcontext()
        self._sends: set = set()                      # the writes this process has on their way (Send); not stored
        self._close_callers: set = set()              # the threads that have called close()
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

    # ------------------------------------------------------------------------------------------------ writing
    def _commit(self, rows: Mapping, runs: Mapping, releases: Optional[tuple] = None) -> None:
        """A journal that stores writes the whole of what is about to count. Raising keeps the change out. `releases` is given
        when a release is what changes."""

    def _refuse_if_closed(self) -> None:
        if self._closing or self._turn_late:        # or close() had been called when this turn got the lock
            raise JournalError("the journal is closed")

    def _put(self, record: ActionRecord) -> ActionRecord:
        self._refuse_if_closed()
        if self._on_write is not None:
            self._on_write(dataclasses.asdict(record))
        self._commit({**self._rows, record.action_id: record}, self._runs)
        self._rows[record.action_id] = record
        return record

    def _put_run(self, run: RunRecord) -> RunRecord:
        self._refuse_if_closed()
        self._commit(self._rows, {**self._runs, run.run_id: run})
        self._runs[run.run_id] = run
        return run

    # ------------------------------------------------------------------------------------- writes on their way, and closing
    def begin_send(self, send: Send, action_id: str) -> None:
        """Before `dispatch`. Until `end_send`, the write is under way: no person settles it, and `close()` on another thread
        waits for it. One that begins once close() is called is not noted: `dispatch` refuses it."""
        with self._lock:
            send.action_id, send.thread, send.reached, send.over = action_id, threading.get_ident(), False, False
            if self._admits_sends():
                self._sends.add(send)

    def end_send(self, send: Send) -> None:
        with self._lock:
            send.over = True
            self._sends.discard(send)

    def may_call(self, send: Send) -> bool:
        """Asked just before the tool. False when the sending thread itself has closed the journal since the send began."""
        with self._lock:
            return not self._closed_by_this_thread()

    def close(self, timeout: Optional[float] = None) -> None:
        """No send is admitted once this is called, and it returns once no other thread has a write on its way. After that
        nothing is written. docs/JOURNAL_CLOSE_CONTRACT.md says what this means, from inside a write's handler too.

        `timeout` seconds at most, when given: JournalBusy after that. Infinity is no timeout, and NaN is a ValueError that
        closes nothing. Called from inside this thread's own journal operation,
        as a signal handler could, it can not wait there: it returns at once, and that operation does the waiting as it ends.
        Called while this thread is closing already, it returns at once: the close() under way does it, in its own time."""
        if timeout is not None:
            if math.isnan(timeout):                         # no wait would end at it, and no caller would be told
                raise ValueError("timeout must be a number of seconds, or None for no limit")
            if timeout == math.inf:
                timeout = None                              # no limit, and known as that everywhere below
        self._close_called = True                           # noted before waiting for anything
        self._close_callers.add(threading.get_ident())
        if self._frame_in(_CLOSING_CODE, sys._getframe()) is not None:
            return                                          # a signal handler, on a thread that is closing already
        if self._inside_own_operation():
            self._close_from_inside()
            return
        self._run_close(timeout)

    def _run_close(self, timeout: Optional[float]) -> None:
        """close() where it can wait. It is on this thread's stack for as long as the thread is closing: read off there."""
        self._finish_close(timeout)

    def __enter__(self):
        return self

    def __exit__(self, *exc) -> None:
        self.close()

    def _inside_own_operation(self) -> bool:
        """Is this thread in a turn of this journal, or waiting for one? Read off its stack: there is no note to go stale."""
        return self._frame_in(_TURN_CODE, sys._getframe()) is not None

    def _close_from_inside(self) -> None:
        """It can not wait there: the operation this thread is in does the waiting, and the rest of close(), as it ends."""
        self._release_due = threading.get_ident()
        self._stop_saving_unless_another_thread_is_in()

    def _stop_saving_unless_another_thread_is_in(self) -> None:
        """For close() called from inside this thread's own operation: a save that operation has not begun is not made. Another
        thread's operation, which this one may only be waiting for, saves all it means to. Never waits for the lock."""
        had = []
        try:
            had.extend(map(self._turn_lock.acquire, (False,)))
            if had == [True]:
                self._closing = True
        finally:
            try:
                if had == [True]:
                    self._turn_lock.release()
            finally:
                pass

    @functools.partial(_turn, by_deadline=True)
    def _stop_saving(self, by: Optional[float]) -> None:
        self._closing = True

    def _finish_close(self, timeout: Optional[float]) -> None:
        by = None if timeout is None else time.monotonic() + timeout
        self._stop_saving(by)
        self._wait_for_sends(timeout, by)           # holds no lock: what is waited for has to get in to end

    def _wait_for_sends(self, timeout: Optional[float], by: Optional[float]) -> None:
        """Until no other thread has a write on its way, and no later than `by` when that is given.

        One exception, or two handlers that close at once would wait for each other for good: a thread that is itself sending,
        and gave no timeout, does not wait for one that is waiting here with no timeout either."""
        me = threading.get_ident()
        step_round = timeout is None and any(send.thread == me for send in self._under_way())
        while any(send.thread != me and not (step_round and self._waits_for_good(send.thread)) for send in self._under_way()):
            if by is not None and time.monotonic() >= by:
                raise JournalBusy("a write is still under way; the journal takes nothing more, and close() has not finished")
            time.sleep(_LOOK_AGAIN)

    def _waits_for_good(self, thread: int) -> bool:
        """Is that thread stopped in this journal's close(), with no timeout? Read off its stack, not from a note that it
        called close(): one whose close() has returned or raised is making its call again."""
        frame = self._frame_in(_WAIT_CODE, sys._current_frames().get(thread))
        return frame is not None and frame.f_locals["timeout"] is None

    def _frame_in(self, code, frame):
        """The frame, from `frame` down its stack, in which this journal is running `code`; None when there is none."""
        while frame is not None and not (frame.f_code is code and frame.f_locals.get("self") is self):
            frame = frame.f_back
        return frame

    def _admits_sends(self) -> bool:
        return not self._close_called

    def _closed_by_this_thread(self) -> bool:
        return threading.get_ident() in self._close_callers

    def _under_way(self) -> list:
        return [send for send in list(self._sends) if not send.over]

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
            action_id = secrets.token_hex(16)
            earlier = sum(1 for r in self._rows.values() if r.intent_key == intent_key)
            self._asked[action_id] = next(self._order)
            idempotency = _hashed("idem/1", request_key, intent_key) if request_key else action_id
            return self._put(ActionRecord(action_id, intent_key, idempotency, tool_name, operation, target, self._now(),
                                          retry_count=earlier, run_id=run_id, principal_id=principal_id, call_n=call_n,
                                          request_key=request_key, approval_state=approval_state,
                                          payload_key=payload_key or intent_key,
                                          owner_key=owner_key or owner_hash(principal_id), error_class=error_class))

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
            if bound_elsewhere(rows, payload_key, run_id):
                word = "request_conflict"
            elif any(r.payload_key == payload_key and _sent(r) for r in rows):
                pass
            elif any(r.payload_key == payload_key and r.run_id != run_id and self._on_its_way(r, rows) for r in rows):
                word = "reconciliation_required"
            elif rows and rows[0].owner_key != (owner_key or owner_hash(principal_id)):
                word = "request_conflict"
            else:
                answer = "pending_approval"
            return self.request(intent_key=intent_key, run_id=run_id, principal_id=principal_id, tool_name=tool_name,
                                operation=operation, target=target, call_n=call_n, request_key=request_key,
                                payload_key=payload_key, owner_key=owner_key, approval_state=answer, error_class=word)

    def _on_its_way(self, record: ActionRecord, rows: tuple) -> bool:
        """Is a run that is still going about to send this entry, or asking a person whether it may? Only the holder of the
        request, the user of its first entry, can have one."""
        run = self._runs.get(record.run_id)
        return (record.current_state == WriteState.REQUESTED and record.approval_state not in _TURNED_DOWN + ("not_asked",)
                and record.owner_key == rows[0].owner_key and run is not None and run.status == "running"
                and not bound_elsewhere(rows, record.payload_key, record.run_id))

    def answered(self, action_id: str, approval_state: str) -> ActionRecord:
        """What came of asking. The write itself stays as it is: not sent."""
        with self._lock:
            record = self._rows[action_id]
            if record.current_state != WriteState.REQUESTED:
                raise JournalError("only a write that has not been sent awaits an answer")
            return self._put(dataclasses.replace(record, approval_state=approval_state))

    def dispatch(self, action_id: str, *, approval_state: str = "not_required") -> ActionRecord:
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
            if bound_elsewhere(asked, record.payload_key, record.run_id):
                raise RequestConflict("this request id was used for something else")
            before = [r for r in asked if r.payload_key == record.payload_key and r.action_id != action_id and _sent(r)]
            if any(other.action_id != action_id for other in self.open_actions(record.intent_key)) or any(
                    r.current_state in OPEN for r in before):          # another user's send of it, open under another key
                raise JournalError("the same intent is open")
            if any(r.current_state == WriteState.VERIFIED for r in before):
                raise DuplicateIntent("this request already carried this intent out")
            if before:
                raise RequestSpent("this request already sent this intent")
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
            return self._put(dataclasses.replace(record, current_state=WriteState.DISPATCHED, dispatched_at=self._now(),
                                                 approval_state=approval_state, reconciliation_required=True))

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
            if state in (WriteState.REFUSED, WriteState.CANCELLED) and record.dispatched_at is None and bound_elsewhere(
                    self.request_entries(record.request_key), record.payload_key, record.run_id):
                error_class = "request_conflict"    # whatever else turned it down, the id was used for something else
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
            # before the save: noted after it, a Ctrl+C in between left the entry verified and a run already going sent again
            if state == WriteState.VERIFIED:
                self._confirming.setdefault(record.intent_key, {})[action_id] = next(self._order)
            return self._put(dataclasses.replace(
                record, current_state=state, completed_at=self._now(), evidence=proof,
                error_class=error_class or record.error_class, receipt=receipt or record.receipt,
                readback=readback or record.readback, approval_state=approval_state or record.approval_state,
                reconciliation_required=state in OPEN and record.dispatched_at is not None))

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
            if any(send.action_id == action_id for send in self._under_way()):
                raise JournalError("this write is still under way: its call has not come to an end")
            if record.current_state != WriteState.RECONCILIATION_REQUIRED:
                self._change(action_id, WriteState.RECONCILIATION_REQUIRED)
            return self._change(action_id, outcome, evidence=(("person", by[:64]),))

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
        return entries, ""

    def reservation(self, request_key: str) -> Reservation:
        with self._lock:
            entries, why = self._held(request_key)
            return Reservation(len(self.releases(request_key)), entries, why)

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
            self._refuse_if_closed()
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
            left: dict = {}
            for r in rows:
                if r.run_id == run_id or r.payload_key in done or (_shadow(r) and r.payload_key in put):
                    continue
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
                    if going and r.approval_state not in _TURNED_DOWN and not bound_elsewhere(rows, r.payload_key, r.run_id):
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


_TURN_CODE = MemoryJournal.get.__code__          # every turn runs this one code object
_CLOSING_CODE = MemoryJournal._run_close.__code__
_WAIT_CODE = MemoryJournal._wait_for_sends.__code__


__all__ = ["ActionRecord", "RunRecord", "ActionJournal", "MemoryJournal", "JournalError", "JournalBusy", "DuplicateIntent",
           "current_action", "intent_key",
           "digest", "TenantConflict", "same_request_id", "owner_hash",
           "ReleaseRecord", "Reservation", "ReleaseRefused", "RELEASE_REASONS", "Send"]
