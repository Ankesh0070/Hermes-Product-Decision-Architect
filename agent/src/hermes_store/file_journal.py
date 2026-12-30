"""The action journal on the local disk. Standard library only.

One file holds the whole journal. Every change is written to a temporary file in the same folder, flushed, fsynced and renamed
over the old one, before the change counts: a crash leaves the old snapshot or the new one, never a part. One process holds a
journal at a time, by an operating system lock that goes away with the process.

The format is version 3, 4 once the file holds a release, and 5 once it holds a request's write list: a reader that knows
nothing of releases or lists refuses it, rather than open it and drop them at its next write. Versions 1 and 2 held a request
id under a user rather than a tenant. They are refused: read on, their request ids would match nothing and a retry could be
sent again.

A snapshot that can not be read is left exactly as it is and the journal does not open, so nothing can be written through it.
Starting with an empty journal instead would forget which writes are open and let them be sent again, so that is a person's
decision: move the file away by hand.
"""
import contextlib
import dataclasses
import functools
import hashlib
import inspect
import json
import os
import tempfile
import threading
import time
from typing import Callable, Mapping, Optional

from hermes_agent.journal import JournalError, MemoryJournal

FORMAT, VERSION = "hermes-action-journal", 3     # 1 and 2 held a request id under a user: refused
RELEASES_VERSION = 4                        # written once there is a release, and from then on
REQUESTS_VERSION = 5                        # written once there is a write list, and from then on
_REPLACE_TRIES = 5                          # Windows: a scanner may hold the old file for a moment


class JournalCorrupt(JournalError):
    """The file is there and is not a journal that can be trusted. It has not been changed."""

    def __init__(self, path: str, why: str):
        self.path = path
        super().__init__(f"the journal file can not be read ({why}); it was left as it is: {path}")


class JournalBusy(JournalError):
    """Another journal object, here or in another process, holds the file."""


def _canonical(body: dict) -> bytes:
    return json.dumps(body, sort_keys=True, separators=(",", ":"), allow_nan=False).encode("ascii")


def _lock(path: str):
    handle = open(path, "a+b")
    try:
        handle.seek(0)
        if os.name == "nt":
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
        else:
            import fcntl
            fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        handle.close()
        raise JournalBusy(f"the journal is in use: {path}") from None
    return handle


def _read(path: str) -> tuple:
    """(actions, runs, releases, requests) of the snapshot; all empty when there is no file yet."""
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except FileNotFoundError:
        return (), (), (), ()
    try:
        document = json.loads(data.decode("utf-8"))
        if document["format"] != FORMAT or document["version"] not in (VERSION, RELEASES_VERSION, REQUESTS_VERSION):
            raise ValueError("not this format or version")
        body = document["body"]
        if hashlib.sha256(_canonical(body)).hexdigest() != document["sha256"]:
            raise ValueError("the checksum does not match")
        actions, runs = body["actions"], body["runs"]
        releases, requests = body.get("releases", []), body.get("requests", [])
        fits = REQUESTS_VERSION if "requests" in body else RELEASES_VERSION if "releases" in body else VERSION
        if document["version"] != fits:
            raise ValueError("the version does not fit what the file holds")
        for rows, key in ((actions, "action_id"), (runs, "run_id")):
            if len({row[key] for row in rows}) != len(rows):
                raise ValueError("an id appears twice")
    except (ValueError, KeyError, TypeError, UnicodeError) as error:
        raise JournalCorrupt(path, type(error).__name__ if isinstance(error, KeyError) else str(error)[:80]) from None
    return tuple(actions), tuple(runs), tuple(releases), tuple(requests)


def _turn(operation):
    """`operation` as one turn at the journal's lock, which once it has the lock notes whether close() had been called by then:
    one that has it when close() is called saves all it means to, and one that gets it later saves nothing. An operation that
    calls another is still in the first one's turn.

    This is the only place a `FileJournal` takes its thread lock, so that a Ctrl+C can not leave it held. `map` and `extend`
    run in C: Python raises nothing between the lock being had and `had` saying so, which a call of `acquire` followed by `try`
    does not promise. Neither does a `with`: CPython 3.14 can skip its exit when a signal comes as the enter returns
    (python/cpython#148874), and 3.10 can when an error leaves the body. The latter is also why each cleanup here opens a
    `try` of its own: 3.10 handles a waiting signal before the first instruction of a `finally` that an error has reached,
    unless that instruction is a `try`, and the rest of the block would be skipped."""
    @functools.wraps(operation)
    def turn(self, *args, **kwargs):
        had = []
        try:
            had.extend(map(self._turn_lock.acquire, (True,)))        # one line on purpose: see above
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
                if had:
                    self._turn_lock.release()
            finally:
                pass
    return turn


def _in_turns(cls):
    """Makes a turn of every public operation `cls` has from `MemoryJournal`, ones added there later included."""
    for name in vars(MemoryJournal):
        if not name.startswith("_") and inspect.isfunction(getattr(cls, name)):
            setattr(cls, name, _turn(getattr(cls, name)))
    return cls


@_in_turns
class FileJournal(MemoryJournal):
    """`MemoryJournal` that survives the process. Close it, or use it in a `with`, to let another open the same file."""

    durable = True                                  # a change is flushed and fsynced before it counts

    def __init__(self, path, *, now: Callable[[], float] = time.time):
        self._turn_lock = threading.RLock()                  # the journal's lock: `_turn` takes it, and nothing else does
        self.path = os.path.abspath(os.fspath(path))
        self._handle = _lock(self.path + ".lock")
        try:
            actions, runs, releases, requests = _read(self.path)
            try:
                super().__init__(actions, runs=runs, releases=releases, requests=requests, now=now)
            except (ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
                raise JournalCorrupt(self.path, str(error)[:80]) from None
        except BaseException:
            self.close()
            raise
        self._lock = contextlib.nullcontext()      # MemoryJournal's operations take this; here each one is a turn already

    def _commit(self, rows: Mapping, runs: Mapping, releases: Optional[tuple] = None,
                requests: Optional[tuple] = None) -> None:
        if self._handle is None:
            raise JournalError("the journal is closed")
        if self._closing or self._turn_late:       # or close() had been called when this turn got the lock
            raise JournalError("the journal is closed")
        body = {"actions": [dataclasses.asdict(r) for r in rows.values()], "runs": [dataclasses.asdict(r) for r in runs.values()]}
        version = VERSION
        releases = self._releases if releases is None else releases
        if releases:
            body["releases"], version = [dataclasses.asdict(r) for r in releases], RELEASES_VERSION
        requests = self._requests if requests is None else requests
        if requests:
            body["requests"], version = [dataclasses.asdict(r) for r in requests], REQUESTS_VERSION
        document = {"format": FORMAT, "version": version, "sha256": hashlib.sha256(_canonical(body)).hexdigest(), "body": body}
        folder, name = os.path.split(self.path)
        number, temporary = tempfile.mkstemp(prefix=name + ".", suffix=".tmp", dir=folder)
        try:
            with os.fdopen(number, "wb") as handle:
                handle.write(_canonical(document))
                handle.flush()
                os.fsync(handle.fileno())
            self._replace(temporary, self.path)
        finally:
            if os.path.exists(temporary):
                os.unlink(temporary)
        if os.name != "nt":                                  # the rename itself; Windows offers no handle for a folder
            number = os.open(folder, os.O_RDONLY)
            try:
                os.fsync(number)
            finally:
                os.close(number)

    @staticmethod
    def _replace(source: str, target: str) -> None:
        for attempt in range(1, _REPLACE_TRIES + 1):
            try:
                os.replace(source, target)
                return
            except PermissionError:
                if attempt == _REPLACE_TRIES:
                    raise
                time.sleep(0.02 * attempt)

    _closing = False                           # set by close() once it has the journal's lock: no save after that
    _close_called = False                      # close() has been called
    _turn_late: Optional[bool] = None          # during a turn: whether it had been, when the turn got the lock

    def close(self) -> None:
        """Waits for another thread that has the journal's lock, which saves all it means to: with the file lock given up half
        way through, another journal would read the old file, and what each of them saved after that would undo the other's.
        Whoever takes the lock after this is called saves nothing, so threads that go on saving can not keep this waiting. Not
        guarded: the saving thread itself calling this from inside its own save, as a signal handler could."""
        self._close_called = True                           # noted before waiting for the lock
        self._give_up_the_file()

    @_turn
    def _give_up_the_file(self) -> None:
        self._closing = True
        handle, self._handle = getattr(self, "_handle", None), None
        if handle is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                handle.seek(0)
                msvcrt.locking(handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            handle.close()

    def __enter__(self) -> "FileJournal":
        return self

    def __exit__(self, *exc) -> None:
        self.close()


__all__ = ["FileJournal", "JournalBusy", "JournalCorrupt", "FORMAT", "VERSION", "RELEASES_VERSION", "REQUESTS_VERSION"]
