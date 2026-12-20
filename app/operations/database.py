"""The decision database handle: one lazily opened connection per application, a health ping, and a clean close.

Replaces the module-level global the API used before, so every app instance owns (and closes) its own connection.
"""
import logging
import sqlite3
import threading
from pathlib import Path
from typing import Optional, Tuple

from ..db import SCHEMA_VERSION, connect

log = logging.getLogger("hermes.database")


def is_memory(path: str) -> bool:
    return path in ("", ":memory:") or path.startswith("file::memory:")


def readonly_uri(path: str) -> str:
    return Path(path).resolve().as_uri() + "?mode=ro"


class Database:
    def __init__(self, path: str):
        self.path = path
        self._lock = threading.Lock()
        self._conn: Optional[sqlite3.Connection] = None

    @property
    def is_memory(self) -> bool:
        return is_memory(self.path)

    def connection(self) -> sqlite3.Connection:
        """The shared connection the endpoints use (opened on first use; connect() creates or upgrades the schema)."""
        with self._lock:
            if self._conn is None:
                self._conn = connect(self.path)
            return self._conn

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
                conn = self.connection()
                conn.execute("SELECT 1").fetchone()
                version = conn.execute("PRAGMA user_version").fetchone()[0]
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
