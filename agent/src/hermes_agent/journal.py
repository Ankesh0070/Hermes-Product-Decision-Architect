"""The action journal: the one place that says what became of each write. Standard library only, no I/O.

The model can not reach it: it is no tool, a handler is given only the ids of its own action, and only the loop and the
application call it. A change that can not be written does not happen: a journal that stores (hermes_store.FileJournal) writes in
`_commit`, and `on_write` is given each entry, both before the change counts.

Two levels, kept apart. An `ActionRecord` is one write and has a `WriteState`. A `RunRecord` is one run, or an orchestrated run
with its tasks under it; its `completion` is worked out here from the actions and is never given by a caller.

An entry holds ids, the tool's name, fixed words, hashes, and two short phrases that are cleaned and redacted before they arrive
here (`target` and the server's own sentence). No argument, result or model text.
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

from .effects import ALREADY_DONE, NOT_REPEATED, OPEN, Completion, WriteState, allowed, completion, standing, worst
from .types import Stop

_CURRENT: contextvars.ContextVar = contextvars.ContextVar("hermes_current_action", default=None)


class JournalError(ValueError):
    """A change the journal does not allow."""


class DuplicateIntent(JournalError):
    """The same wish, already carried out: confirmed after this entry's run had started, or confirmed for the same request."""


class RequestConflict(JournalError):
    """The request id is in use for something else: its first run did not ask for this intent."""


class RequestSpent(JournalError):
    """This request already sent this intent, and what came of it does not verify it. It is not sent a second time."""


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
    approval_state: str = "not_required"   # not_required | approved | denied | stale | no_approver | not_asked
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
    request_key: str = ""                  # hash of the caller and the application's request id; "" when it gave none


def _sent(record: ActionRecord) -> bool:
    """Did it reach the tool, as far as is known? A call the runner turned down after dispatch did not."""
    return record.dispatched_at is not None and record.current_state != WriteState.REFUSED


def _speaks_of_it(record: ActionRecord) -> bool:
    """Does this entry say what became of an earlier send of its intent? A refusal of its own (an approval, a check, a
    limit) does not: it only says that this run sent nothing."""
    if record.current_state in (WriteState.REFUSED, WriteState.CANCELLED, WriteState.REQUESTED):
        return record.error_class in (ALREADY_DONE, NOT_REPEATED)
    return True


def bound_elsewhere(rows: tuple, intent: str, run_id: str) -> bool:
    """`rows` are one request's entries, oldest first. Its first run says what the request is: a later run that asks for
    something else is using the id for another thing."""
    if not rows or rows[0].run_id == run_id:
        return False
    return not any(r.run_id == rows[0].run_id and r.intent_key == intent for r in rows)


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


class ActionJournal(Protocol):
    def open_run(self, run_id: str, *, kind: str = "run", parent_run_id: str = "", principal_id: str = "") -> RunRecord: ...

    def close_run(self, run_id: str, *, stop: str, steps_ok: bool = True, unrecorded: bool = False,
                  request_key: str = "") -> RunRecord: ...

    def request(self, *, intent_key: str, run_id: str, principal_id: str, tool_name: str, operation: str, target: str,
                call_n: int = 0, request_key: str = "") -> ActionRecord: ...

    def request_entries(self, request_key: str) -> tuple: ...

    def carried(self, run_id: str, request_key: str) -> tuple: ...

    def dispatch(self, action_id: str, *, approval_state: str = "not_required") -> ActionRecord: ...

    def settle(self, action_id: str, state: str, *, error_class: str = "", receipt: str = "", readback: str = "",
               evidence: tuple = (), approval_state: str = "") -> ActionRecord: ...

    def claim(self, action_id: str, sentence: str) -> None: ...

    def open_actions(self, intent_key: str) -> tuple: ...

    def entries(self, run_id: str) -> tuple: ...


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


class MemoryJournal:
    """Safe to use from several threads. It remembers for as long as the process does: hermes_store.FileJournal keeps it."""

    def __init__(self, records: tuple = (), *, runs: tuple = (), on_write: Optional[Callable] = None,
                 now: Callable[[], float] = time.time):
        self._rows: dict = {}
        self._runs: dict = {}
        self._on_write, self._now = on_write, now
        self._lock = threading.RLock()
        # the order of things in this process: when each run started (a task counts from its parent) and each entry was asked
        # for, and when each intent was last confirmed
        self._order = itertools.count(1)
        self._started: dict = {}
        self._asked: dict = {}
        self._confirmed: dict = {}
        for raw in records:
            record = _load(raw)
            if record.current_state == WriteState.DISPATCHED:        # the process ended while the call was running
                record = dataclasses.replace(record, current_state=WriteState.UNKNOWN_WRITE, error_class="restart",
                                             reconciliation_required=True)
            self._rows[record.action_id] = record
        for raw in runs:
            run = _load_run(raw)
            self._runs[run.run_id] = run

    # ------------------------------------------------------------------------------------------------ writing
    def _commit(self, rows: Mapping, runs: Mapping) -> None:
        """A journal that stores writes the whole of what is about to count. Raising keeps the change out."""

    def _put(self, record: ActionRecord) -> ActionRecord:
        if self._on_write is not None:
            self._on_write(dataclasses.asdict(record))
        self._commit({**self._rows, record.action_id: record}, self._runs)
        self._rows[record.action_id] = record
        return record

    def _put_run(self, run: RunRecord) -> RunRecord:
        self._commit(self._rows, {**self._runs, run.run_id: run})
        self._runs[run.run_id] = run
        return run

    def open_run(self, run_id: str, *, kind: str = "run", parent_run_id: str = "", principal_id: str = "") -> RunRecord:
        with self._lock:
            if not run_id or run_id in self._runs:
                raise JournalError("a run has an id of its own")
            if parent_run_id and parent_run_id not in self._runs:
                raise JournalError("the parent run is not on record")
            run = self._put_run(RunRecord(run_id, parent_run_id, principal_id, kind, self._now()))
            mark = next(self._order)
            self._started[run_id] = self._started.get(parent_run_id, mark)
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
            return self._put_run(dataclasses.replace(run, status="ended", ended_at=self._now(), stop=stop, completion=total))

    def request(self, *, intent_key: str, run_id: str, principal_id: str, tool_name: str, operation: str, target: str,
                call_n: int = 0, request_key: str = "") -> ActionRecord:
        with self._lock:
            action_id = secrets.token_hex(16)
            earlier = sum(1 for r in self._rows.values() if r.intent_key == intent_key)
            self._asked[action_id] = next(self._order)
            idempotency = _hashed("idem/1", request_key, intent_key) if request_key else action_id
            return self._put(ActionRecord(action_id, intent_key, idempotency, tool_name, operation, target, self._now(),
                                          retry_count=earlier, run_id=run_id, principal_id=principal_id, call_n=call_n,
                                          request_key=request_key))

    def dispatch(self, action_id: str, *, approval_state: str = "not_required") -> ActionRecord:
        """Written before the tool is called: two runs that want the same thing send it once. Refused while another entry of
        the same intent is open, and, with DuplicateIntent, when one was confirmed after this run started. A run that starts
        after the confirmation means it anew, and it is sent, unless it is of the same request id: that sends an intent once."""
        with self._lock:
            record = self._rows[action_id]
            if record.current_state != WriteState.REQUESTED:
                raise JournalError("only a requested action is sent")
            key = record.request_key
            asked = self.request_entries(key)
            if bound_elsewhere(asked, record.intent_key, record.run_id):
                raise RequestConflict("this request id was used for something else")
            if any(other.action_id != action_id for other in self.open_actions(record.intent_key)):
                raise JournalError("the same intent is open")
            before = [r for r in asked if r.intent_key == record.intent_key and r.action_id != action_id and _sent(r)]
            if any(r.current_state == WriteState.VERIFIED for r in before):
                raise DuplicateIntent("this request already carried this intent out")
            if before:
                raise RequestSpent("this request already sent this intent")
            since = self._started.get(record.run_id, self._asked.get(action_id, 0))       # neither: an entry read from disk
            if any(mark > since and (not key or not other or other == key)
                   for other, mark in self._confirmed.get(record.intent_key, {}).items()):
                raise DuplicateIntent("the same intent was confirmed while this run was going on")
            return self._put(dataclasses.replace(record, current_state=WriteState.DISPATCHED, dispatched_at=self._now(),
                                                 approval_state=approval_state, reconciliation_required=True))

    def settle(self, action_id: str, state: str, *, error_class: str = "", receipt: str = "", readback: str = "",
               evidence: tuple = (), approval_state: str = "") -> ActionRecord:
        with self._lock:
            if any(pair[0] == "person" for pair in evidence):
                raise JournalError("a person's finding is recorded with reconcile")
            record = self._rows[action_id]
            if state == WriteState.VERIFIED and not _proven(readback or record.readback,
                                                            tuple(record.evidence) + tuple(evidence)):
                raise JournalError("nothing is verified without a read-back or a person's finding")
            return self._change(action_id, state, error_class=error_class, receipt=receipt, readback=readback,
                                evidence=evidence, approval_state=approval_state)

    def _change(self, action_id: str, state: str, *, error_class: str = "", receipt: str = "", readback: str = "",
                evidence: tuple = (), approval_state: str = "") -> ActionRecord:
        with self._lock:
            record = self._rows[action_id]
            if state == WriteState.DISPATCHED or not allowed(record.current_state, state):
                raise JournalError(f"{record.current_state} does not become {state}")
            proof = tuple(record.evidence) + tuple(evidence)
            changed = self._put(dataclasses.replace(
                record, current_state=state, completed_at=self._now(), evidence=proof,
                error_class=error_class or record.error_class, receipt=receipt or record.receipt,
                readback=readback or record.readback, approval_state=approval_state or record.approval_state,
                reconciliation_required=state in OPEN and record.dispatched_at is not None))
            if state == WriteState.VERIFIED:
                self._confirmed.setdefault(record.intent_key, {})[record.request_key] = next(self._order)
            return changed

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
        """Every entry of one request, oldest first; nothing for "" (no request id was given)."""
        with self._lock:
            return tuple(r for r in self._rows.values() if request_key and r.request_key == request_key)

    def carried(self, run_id: str, request_key: str) -> tuple:
        """What earlier runs of the same request left behind, where no entry of this run speaks of it: a write sent and never
        verified is still unsettled, and a write the request is made of that was never sent is still not carried out. A run
        that says nothing about either has not completed the request. A request is made of what its first run asked for."""
        with self._lock:
            rows = self.request_entries(request_key)
            if not rows:
                return ()
            asked_for = {r.intent_key for r in rows if r.run_id == rows[0].run_id}
            spoken = {r.intent_key for r in rows if r.run_id == run_id and _speaks_of_it(r)}
            mine = {r.intent_key for r in rows if r.run_id == run_id}
            sent = {r.intent_key for r in rows if _sent(r)}
            done = {r.intent_key for r in rows if r.current_state == WriteState.VERIFIED}
            left: dict = {}
            for r in rows:
                if r.run_id == run_id or r.intent_key in done:
                    continue
                if _sent(r):
                    if r.intent_key not in spoken:
                        left[r.intent_key] = r
                elif r.intent_key in asked_for and r.intent_key not in sent | mine:
                    run = self._runs.get(r.run_id)
                    if r.current_state == WriteState.REQUESTED and run is not None and run.status == "running":
                        # its run is still going and may yet send it: this is a view, nothing on record changes
                        r = dataclasses.replace(r, current_state=WriteState.RECONCILIATION_REQUIRED)
                    left[r.intent_key] = r
            return tuple(left.values())

    def entries(self, run_id: str) -> tuple:
        with self._lock:
            return tuple(r for r in self._rows.values() if r.run_id == run_id)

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
           "digest"]
