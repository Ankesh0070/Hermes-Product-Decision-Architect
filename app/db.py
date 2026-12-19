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
OPTIONAL_HASH_FIELDS = ["draft_evidence_ids_json", "change_summary"]


def now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def connect(path: str) -> sqlite3.Connection:
    conn = sqlite3.connect(path, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.executescript(SCHEMA)
    _migrate(conn)
    return conn


def _migrate(conn: sqlite3.Connection) -> None:
    """Databases created before the approval workflow lack two decision_versions columns."""
    cols = {r[1] for r in conn.execute("PRAGMA table_info(decision_versions)")}
    for name, ddl in (
        ("draft_evidence_ids_json", "TEXT NOT NULL DEFAULT '[]'"),
        ("change_summary", "TEXT NOT NULL DEFAULT ''"),
    ):
        if name not in cols:
            conn.execute(f"ALTER TABLE decision_versions ADD COLUMN {name} {ddl}")
    conn.commit()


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
