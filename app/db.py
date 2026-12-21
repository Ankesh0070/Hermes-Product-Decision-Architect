import hashlib
import json
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = (Path(__file__).parent / "schema.sql").read_text(encoding="utf-8")

# Fields that make up a decision's content hash (order-independent via canonical JSON).
HASH_FIELDS = [
    "product_id", "version", "verdict", "decision_text", "metric_name", "definition",
    "numerator_def", "denominator_def", "cohort", "window_start", "window_end",
    "baseline_numerator", "baseline_denominator", "criteria_json", "evidence_ids_json",
    "analysis_id", "proposal_id", "approved_by", "approved_at", "prev_hash",
]


# Added later. Left out of the hash payload while empty, so versions written before these fields
# existed keep the exact hash they were stored with.
OPTIONAL_HASH_FIELDS = ["draft_evidence_ids_json", "change_summary", "review_id"]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


# The schema generation this code reads and writes, stored in the database file itself (PRAGMA user_version).
#   0 = never stamped (a fresh file, or a database written before versions existed)
#   1 = every schema up to and including the production-hardening milestone
#   2 = adds the audit query indexes (operations milestone)
# Bump it whenever schema.sql or _migrate() changes. connect() refuses a database stamped NEWER than this: an old
# build must never write into a schema it does not understand (fail closed; see docs/OPERATIONS.md).
SCHEMA_VERSION = 2


class SchemaTooNew(Exception):
    """The database file was written by a newer version of the application."""

    def __init__(self, found: int, supported: int = SCHEMA_VERSION):
        super().__init__(f"database schema version {found} is newer than this application supports "
                         f"({supported}); upgrade the application or restore a compatible backup")
        self.found, self.supported = found, supported


DEFAULT_BUSY_TIMEOUT_MS = 5000


def connect(path: str, busy_timeout_ms: int = DEFAULT_BUSY_TIMEOUT_MS) -> sqlite3.Connection:
    """Open (and create or upgrade) the decision database. One connection is shared by the whole application, so
    callers serialise their use of it (app/operations/database.py `Database.lock`).

    busy_timeout_ms bounds how long SQLite waits for a lock another process holds (a backup, an operator) before the
    statement fails with "database is locked", which the API answers as 503. synchronous=FULL (SQLite's default, set
    explicitly so a packaging change cannot weaken it) means an approval is on disk before it is acknowledged."""
    conn = sqlite3.connect(path, check_same_thread=False, timeout=busy_timeout_ms / 1000.0)
    conn.row_factory = sqlite3.Row
    try:
        found = conn.execute("PRAGMA user_version").fetchone()[0]
        if found > SCHEMA_VERSION:
            raise SchemaTooNew(found)
        conn.execute("PRAGMA foreign_keys = ON")
        conn.execute("PRAGMA synchronous = FULL")
        conn.executescript(SCHEMA)
        _migrate(conn)
        if found < SCHEMA_VERSION:
            conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")     # an int constant: PRAGMA takes no bind parameter
            conn.commit()
    except BaseException:
        conn.close()
        raise
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Bring databases written by older versions of the schema up to date."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(decision_versions)")}
    for name, ddl in (
        ("draft_evidence_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("change_summary", "TEXT NOT NULL DEFAULT ''"),
        ("review_id", "INTEGER"),
    ):
        if name not in cols:
            conn.execute(f"ALTER TABLE decision_versions ADD COLUMN {name} {ddl}")
    conn.commit()
    # audit_log used to carry a CHECK on event_type, which would reject the review events.
    # SQLite cannot drop a CHECK in place: rebuild the table from schema.sql and copy the rows.
    row = conn.execute("SELECT sql FROM sqlite_master WHERE type='table' AND name='audit_log'").fetchone()
    if row and "CHECK" in row[0]:
        conn.executescript("""
            DROP TRIGGER IF EXISTS audit_log_no_update;
            DROP TRIGGER IF EXISTS audit_log_no_delete;
            DROP INDEX IF EXISTS idx_audit_product;
            DROP INDEX IF EXISTS idx_audit_event;
            DROP INDEX IF EXISTS idx_audit_actor;
            DROP INDEX IF EXISTS idx_audit_entity;
            ALTER TABLE audit_log RENAME TO audit_log_old;
        """)
        conn.executescript(SCHEMA)
        conn.executescript("""
            INSERT INTO audit_log(id, created_at, event_type, product_id, actor, entity_type, entity_id, version, detail_json)
              SELECT id, created_at, event_type, product_id, actor, entity_type, entity_id, version, detail_json
              FROM audit_log_old;
            DROP TABLE audit_log_old;
        """)


def compute_hash(record: dict) -> str:
    fields = {k: record.get(k) for k in HASH_FIELDS}
    fields.update({k: record[k] for k in OPTIONAL_HASH_FIELDS if record.get(k) not in (None, "", "[]")})
    payload = json.dumps(fields, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def latest_version(conn: sqlite3.Connection, product_id: int):
    return conn.execute(
        "SELECT * FROM decision_versions WHERE product_id=? ORDER BY version DESC LIMIT 1", (product_id,)
    ).fetchone()


def verify_chain(conn: sqlite3.Connection, product_id: int) -> dict:
    """Recompute every hash and link. Detects edits made outside the app (e.g. dropped triggers)."""
    rows = conn.execute(
        "SELECT * FROM decision_versions WHERE product_id=? ORDER BY version", (product_id,)
    ).fetchall()
    prev = ""
    for r in rows:
        d = dict(r)
        if d["prev_hash"] != prev or compute_hash(d) != d["content_hash"]:
            return {"ok": False, "broken_at_version": d["version"], "versions": len(rows)}
        prev = d["content_hash"]
    return {"ok": True, "broken_at_version": None, "versions": len(rows)}
