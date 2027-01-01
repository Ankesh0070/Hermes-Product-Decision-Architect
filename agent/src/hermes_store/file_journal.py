"""The action journal on the local disk. Standard library only.

One file holds the whole journal. Every change is written to a temporary file in the same folder, flushed, fsynced and renamed
over the old one, before the change counts: a crash leaves the old snapshot or the new one, never a part. One process holds a
journal at a time, by an operating system lock that goes away with the process.

The format is version 3, and 4 once the file holds a release: a reader that knows nothing of releases refuses it, rather than
open it and drop them at its next write. Versions 1 and 2 held a request id under a user rather than a tenant. They are refused:
read on, their request ids would match nothing and a retry could be sent again.

A snapshot that can not be read is left exactly as it is and the journal does not open, so nothing can be written through it.
Starting with an empty journal instead would forget which writes are open and let them be sent again, so that is a person's
decision: move the file away by hand.
"""
import dataclasses
import functools
import hashlib
import json
import os
import tempfile
import threading
import time
from typing import Callable, Mapping, Optional

from hermes_agent.journal import JournalBusy, JournalError, MemoryJournal, _turn

FORMAT, VERSION = "hermes-action-journal", 3     # 1 and 2 held a request id under a user: refused
RELEASES_VERSION = 4                        # written once there is a release, and from then on
_REPLACE_TRIES = 5                          # Windows: a scanner may hold the old file for a moment


class JournalCorrupt(JournalError):
    """The file is there and is not a journal that can be trusted. It has not been changed."""

    def __init__(self, path: str, why: str):
        self.path = path
        super().__init__(f"the journal file can not be read ({why}); it was left as it is: {path}")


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
    """(actions, runs, releases) of the snapshot; all empty when there is no file yet."""
    try:
        with open(path, "rb") as handle:
            data = handle.read()
    except FileNotFoundError:
        return (), (), ()
    try:
        document = json.loads(data.decode("utf-8"))
        if document["format"] != FORMAT or document["version"] not in (VERSION, RELEASES_VERSION):
            raise ValueError("not this format or version")
        body = document["body"]
        if hashlib.sha256(_canonical(body)).hexdigest() != document["sha256"]:
            raise ValueError("the checksum does not match")
        actions, runs = body["actions"], body["runs"]
        if ("releases" in body) != (document["version"] == RELEASES_VERSION):
            raise ValueError("the version does not fit what the file holds")
        releases = body.get("releases", [])
        for rows, key in ((actions, "action_id"), (runs, "run_id")):
            if len({row[key] for row in rows}) != len(rows):
                raise ValueError("an id appears twice")
    except (ValueError, KeyError, TypeError, UnicodeError) as error:
        raise JournalCorrupt(path, type(error).__name__ if isinstance(error, KeyError) else str(error)[:80]) from None
    return tuple(actions), tuple(runs), tuple(releases)


class FileJournal(MemoryJournal):
    """`MemoryJournal` that survives the process. Close it, or use it in a `with`, to let another open the same file."""

    def __init__(self, path, *, now: Callable[[], float] = time.time):
        self._turn_lock = threading.RLock()                  # the journal's lock: `_turn` waits for it, nothing else does
        self._close_callers: set = set()                     # the threads that have called close()
        self._sends = set()                                  # here too: close() needs it when opening fails
        self.path = os.path.abspath(os.fspath(path))
        self._handle = _lock(self.path + ".lock")
        try:
            actions, runs, releases = _read(self.path)
            try:
                super().__init__(actions, runs=runs, releases=releases, now=now)
            except (ValueError, KeyError, TypeError, IndexError, AttributeError) as error:
                raise JournalCorrupt(self.path, str(error)[:80]) from None
        except BaseException:
            self.close()
            raise

    def _commit(self, rows: Mapping, runs: Mapping, releases: Optional[tuple] = None) -> None:
        if self._handle is None:
            raise JournalError("the journal is closed")
        if self._closing or self._turn_late:       # or close() had been called when this turn got the lock
            raise JournalError("the journal is closed")
        body = {"actions": [dataclasses.asdict(r) for r in rows.values()], "runs": [dataclasses.asdict(r) for r in runs.values()]}
        version = VERSION
        releases = self._releases if releases is None else releases
        if releases:
            body["releases"], version = [dataclasses.asdict(r) for r in releases], RELEASES_VERSION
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

    # close() is MemoryJournal's, with the turns it is built on. Here it ends by giving the file up: with the file lock given
    # up half way through a save, another journal would read the old file, and what each of them saved after that would undo
    # the other's. `timeout` is for the writes on their way; on JournalBusy the file is kept.
    def _finish_close(self, timeout: Optional[float]) -> None:
        by = None if timeout is None else time.monotonic() + timeout
        super()._finish_close(timeout)
        self._give_up_the_file(by)

    @functools.partial(_turn, by_deadline=True)
    def _give_up_the_file(self, by: Optional[float]) -> None:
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


__all__ = ["FileJournal", "JournalBusy", "JournalCorrupt", "FORMAT", "VERSION", "RELEASES_VERSION"]
