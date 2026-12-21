"""The decision database handle: one lazily opened connection per application, a health ping, and a clean close.

Replaces the module-level global the API used before, so every app instance owns (and closes) its own connection.
"""
import asyncio
import logging
import sqlite3
import threading
import time
from pathlib import Path
from typing import Optional, Tuple

from ..db import DEFAULT_BUSY_TIMEOUT_MS, SCHEMA_VERSION, connect

log = logging.getLogger("hermes.database")


def is_memory(path: str) -> bool:
    return path in ("", ":memory:") or path.startswith("file::memory:")


def readonly_uri(path: str) -> str:
    return Path(path).resolve().as_uri() + "?mode=ro"


class DatabaseBusy(sqlite3.OperationalError):
    """The shared connection stayed in use by other requests for longer than HERMES_DB_BUSY_TIMEOUT_MS. It IS a
    sqlite3.OperationalError("database is locked") on purpose: the last-resort handler already answers that as a clean,
    retryable 503, and `Retry-After` tells the caller when to come back."""

    def __init__(self, waited_ms: int):
        super().__init__(f"database is locked: waited {waited_ms} ms for other requests to finish")


class DbLease:
    """One request's hold on the shared connection. It can hand the connection back while the request waits for
    something slow that does not need the database (the AI call) and take it again afterwards."""

    def __init__(self, lock: threading.Lock, timeout_ms: int):
        self._lock, self._timeout_ms, self.held = lock, timeout_ms, False

    async def acquire_async(self) -> "DbLease":
        """Wait for the lock WITHOUT blocking a thread: with every pool thread parked on the lock, the request that holds
        it could never get a thread to finish on. Polling on the event loop cannot starve anything."""
        deadline = time.monotonic() + self._timeout_ms / 1000.0
        delay = 0.001
        while not self._lock.acquire(blocking=False):
            if time.monotonic() >= deadline:
                raise DatabaseBusy(self._timeout_ms)
            await asyncio.sleep(delay)
            delay = min(delay * 2, 0.02)
        self.held = True
        return self

    def reacquire(self) -> None:
        """Blocking take, for the worker thread that gave the lease up. Bounded like every other wait."""
        if not self._lock.acquire(timeout=self._timeout_ms / 1000.0):
            raise DatabaseBusy(self._timeout_ms)
        self.held = True

    def release(self) -> None:
        if self.held:
            self.held = False
            self._lock.release()


class Database:
    def __init__(self, path: str, busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS):
        self.path = path
        self.busy_timeout_ms = busy_timeout_ms
        self._lock = threading.Lock()              # guards opening/closing the connection
        # One connection is shared by every request, and a SQLite connection carries transaction state: two requests
        # interleaving on it can commit each other's half-finished work or be told "ok" for work that was rolled back.
        # So a request owns the connection, exclusively, from its first database use until it is finished.
        self.lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None

    @property
    def is_memory(self) -> bool:
        return is_memory(self.path)

    def connection(self) -> sqlite3.Connection:
        """The shared connection the endpoints use (opened on first use; connect() creates or upgrades the schema)."""
        with self._lock:
            if self._conn is None:
                self._conn = connect(self.path, self.busy_timeout_ms)
            return self._conn

    async def lease(self) -> DbLease:
        """Exclusive use of the shared connection for one request; release it when the request is done."""
        return await DbLease(self.lock, self.busy_timeout_ms).acquire_async()

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except sqlite3.Error:
                    log.exception("closing the decision database failed")
                self._conn = None

    def ping(self, timeout: float = 1.0) -> Tuple[bool, str]:
        """Can the database be read right now, and is it the schema this code expects? Never raises; the reason is a
        short code, never an exception message (it goes into a public health response)."""
        try:
            if self.is_memory:
                if not self.lock.acquire(timeout=timeout):
                    return True, "ok"                    # a request is using the in-memory database right now: it is alive
                try:
                    conn = self.connection()
                    conn.execute("SELECT 1").fetchone()
                    version = conn.execute("PRAGMA user_version").fetchone()[0]
                finally:
                    self.lock.release()
            else:
                # A separate read-only connection: it proves the FILE is reachable (not just that a handle is open)
                # and never takes part in a transaction the endpoints have open on the shared connection.
                probe = sqlite3.connect(readonly_uri(self.path), uri=True, timeout=timeout)
                try:
                    probe.execute("SELECT 1").fetchone()
                    version = probe.execute("PRAGMA user_version").fetchone()[0]
                finally:
                    probe.close()
        except sqlite3.OperationalError as exc:
            return False, "busy" if "locked" in str(exc).lower() else "unavailable"
        except (sqlite3.Error, OSError):
            return False, "unavailable"
        return (True, "ok") if version == SCHEMA_VERSION else (False, "schema_mismatch")
