"""Operational store: security events (append-only) and idempotency keys.

It uses its OWN SQLite connection, never the one the decision engine uses. The middleware runs on the event loop
while endpoints run on worker threads; sharing one connection would let this layer commit a half-finished
transaction of another request. Two connections to the same file are safe in SQLite (they just take turns).
"""
import json
import logging
import sqlite3
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Callable, Optional

from . import redaction

log = logging.getLogger("hermes.security")

SCHEMA = """
CREATE TABLE IF NOT EXISTS security_events (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at   TEXT NOT NULL,
    request_id   TEXT NOT NULL,
    event_type   TEXT NOT NULL,       -- AUTH_FAILED | ACCESS_DENIED | RATE_LIMITED | INPUT_REJECTED | ...
    error_code   TEXT NOT NULL,       -- the stable API error code of the response
    status       INTEGER NOT NULL,
    method       TEXT NOT NULL,
    route        TEXT NOT NULL,       -- route template, or '(unmatched)'
    path         TEXT NOT NULL,       -- raw path, truncated
    principal_id TEXT,                -- key id when the caller was authenticated
    role         TEXT,
    client_ip    TEXT,
    detail_json  TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS idx_secev_type ON security_events(event_type, id);
CREATE INDEX IF NOT EXISTS idx_secev_request ON security_events(request_id);
CREATE TRIGGER IF NOT EXISTS security_events_no_update BEFORE UPDATE ON security_events
BEGIN SELECT RAISE(ABORT, 'security events are append-only'); END;
CREATE TRIGGER IF NOT EXISTS security_events_no_delete BEFORE DELETE ON security_events
BEGIN SELECT RAISE(ABORT, 'security events are append-only'); END;

CREATE TABLE IF NOT EXISTS idempotency_keys (
    principal_id  TEXT NOT NULL,      -- keys are scoped to the caller: one caller cannot replay or probe another's
    key           TEXT NOT NULL,
    fingerprint   TEXT NOT NULL,      -- sha256 of method + path + query + canonical body
    method        TEXT NOT NULL,
    path          TEXT NOT NULL,
    state         TEXT NOT NULL CHECK (state IN ('IN_PROGRESS', 'COMPLETED')),
    request_id    TEXT NOT NULL,      -- the request that owns / completed the key
    created_at    REAL NOT NULL,
    locked_until  REAL NOT NULL,      -- an unfinished request holds the key until then (crash recovery)
    expires_at    REAL NOT NULL,
    status_code   INTEGER,
    content_type  TEXT,
    response_body BLOB,
    PRIMARY KEY (principal_id, key)
);
CREATE INDEX IF NOT EXISTS idx_idem_expires ON idempotency_keys(expires_at);
"""


@dataclass(frozen=True)
class IdemOutcome:
    kind: str                           # claimed | replay | mismatch | in_progress
    record: Optional[dict] = None


class OpsStore:
    def __init__(self, path: str, clock: Callable[[], float] = time.time, timeout_seconds: float = 5.0):
        self.path = path
        self._clock = clock
        self._timeout = timeout_seconds
        self._lock = threading.RLock()
        self._conn: Optional[sqlite3.Connection] = None

    def _db(self) -> sqlite3.Connection:
        if self._conn is None:
            conn = sqlite3.connect(self.path, check_same_thread=False, timeout=self._timeout)
            conn.row_factory = sqlite3.Row
            conn.executescript(SCHEMA)
            self._conn = conn
        return self._conn

    def close(self) -> None:
        with self._lock:
            if self._conn is not None:
                self._conn.close()
                self._conn = None

    def ping(self) -> bool:
        """True if the operational store can be read (used by /health/ready). Raises sqlite3.Error if it cannot."""
        with self._lock:
            self._db().execute("SELECT 1 FROM security_events LIMIT 1").fetchall()
        return True

    # ---------- security events ----------
    def record_event(self, *, request_id: str, event_type: str, error_code: str, status: int, method: str,
                     route: str, path: str, principal_id: Optional[str], role: Optional[str],
                     client_ip: Optional[str], detail: Optional[dict] = None) -> None:
        """Best effort by design: the caller has already been refused, and a full disk must not turn a clean
        401 into a crash. A failure is logged loudly instead."""
        try:
            with self._lock, self._db() as conn:
                conn.execute(
                    """INSERT INTO security_events(created_at, request_id, event_type, error_code, status, method,
                       route, path, principal_id, role, client_ip, detail_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                    (datetime.now(timezone.utc).isoformat(timespec="seconds"), request_id, event_type, error_code,
                     status, method, route, redaction.redact_secrets(path[:200]), principal_id, role, client_ip,
                     json.dumps(redaction.redact_obj(detail or {}), sort_keys=True, default=str)))
        except sqlite3.Error:
            log.exception("could not record security event request_id=%s type=%s", request_id, event_type)

    def list_events(self, event_type: Optional[str] = None, limit: int = 100,
                    before_id: Optional[int] = None) -> list:
        q, args = "SELECT * FROM security_events WHERE 1=1", []
        if event_type:
            q, args = q + " AND event_type=?", args + [event_type]
        if before_id is not None:
            q, args = q + " AND id<?", args + [before_id]
        with self._lock:
            rows = self._db().execute(q + " ORDER BY id DESC LIMIT ?", args + [limit]).fetchall()
        out = []
        for r in rows:
            d = dict(r)
            d["detail"] = json.loads(d.pop("detail_json"))
            out.append(d)
        return out

    # ---------- idempotency ----------
    def idem_claim(self, principal_id: str, key: str, fingerprint: str, method: str, path: str, request_id: str,
                   ttl: float, lock_seconds: float) -> IdemOutcome:
        """Atomically either take the key, or say what already holds it. The INSERT against the primary key is the
        arbiter, so two requests (even in two processes) can never both get 'claimed'."""
        with self._lock:
            conn = self._db()
            for _ in range(3):
                now = self._clock()
                with conn:
                    conn.execute("DELETE FROM idempotency_keys WHERE expires_at <= ?", (now,))
                    try:
                        conn.execute(
                            """INSERT INTO idempotency_keys(principal_id, key, fingerprint, method, path, state,
                               request_id, created_at, locked_until, expires_at)
                               VALUES (?,?,?,?,?, 'IN_PROGRESS', ?,?,?,?)""",
                            (principal_id, key, fingerprint, method, path[:200], request_id, now,
                             now + lock_seconds, now + ttl))
                        return IdemOutcome("claimed")
                    except sqlite3.IntegrityError:
                        pass
                    row = conn.execute("SELECT * FROM idempotency_keys WHERE principal_id=? AND key=?",
                                       (principal_id, key)).fetchone()
                    if row is None:                        # expired and purged by another process in between: retry
                        continue
                    rec = dict(row)
                    if rec["fingerprint"] != fingerprint:
                        return IdemOutcome("mismatch", rec)
                    if rec["state"] == "COMPLETED":
                        return IdemOutcome("replay", rec)
                    if rec["locked_until"] > now:
                        return IdemOutcome("in_progress", rec)
                    taken = conn.execute(                  # the owner died without finishing: take over, atomically
                        """UPDATE idempotency_keys SET locked_until=?, request_id=?
                           WHERE principal_id=? AND key=? AND state='IN_PROGRESS' AND locked_until<=?""",
                        (now + lock_seconds, request_id, principal_id, key, now)).rowcount
                    if taken == 1:
                        return IdemOutcome("claimed")
            return IdemOutcome("in_progress")

    def idem_complete(self, principal_id: str, key: str, status_code: int, content_type: Optional[str],
                      body: bytes) -> None:
        with self._lock, self._db() as conn:
            conn.execute(
                """UPDATE idempotency_keys SET state='COMPLETED', status_code=?, content_type=?, response_body=?
                   WHERE principal_id=? AND key=? AND state='IN_PROGRESS'""",
                (status_code, content_type, body, principal_id, key))

    def idem_release(self, principal_id: str, key: str) -> None:
        """Forget an unfinished key (the request failed): the client may retry with the same key."""
        with self._lock, self._db() as conn:
            conn.execute("DELETE FROM idempotency_keys WHERE principal_id=? AND key=? AND state='IN_PROGRESS'",
                         (principal_id, key))

    def idem_get(self, principal_id: str, key: str) -> Optional[dict]:
        with self._lock:
            row = self._db().execute("SELECT * FROM idempotency_keys WHERE principal_id=? AND key=?",
                                     (principal_id, key)).fetchone()
        return dict(row) if row else None
