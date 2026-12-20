"""Read-only integrity checks, shared by start-up, backups and the `check` command.

Two independent questions:
  * is the SQLite file itself sound? (PRAGMA quick_check / integrity_check)
  * do the decision hash chains still verify? Every approved version links to the one before by hash; an edit made
    outside the application (for example with the immutability triggers dropped) breaks the chain.
"""
import sqlite3
from typing import Optional

from ..db import verify_chain


def table_names(conn: sqlite3.Connection) -> set:
    return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}


def file_problems(conn: sqlite3.Connection, *, full: bool) -> list:
    """Problems SQLite reports about the file, or [] when it is sound. `full` reads every page (use it on a copy or
    offline); the default quick check skips the index/table cross-check and is cheap enough for every start-up."""
    pragma = "integrity_check" if full else "quick_check"
    try:
        rows = [r[0] for r in conn.execute(f"PRAGMA {pragma}").fetchall()]
    except sqlite3.DatabaseError as exc:
        return [f"{pragma} could not run: {type(exc).__name__}"]
    return [] if rows == ["ok"] else [str(r)[:200] for r in rows[:20]]


def broken_chains(conn: sqlite3.Connection) -> Optional[list]:
    """[(product_id, first broken version), ...] for every product whose chain no longer verifies; [] when all do;
    None when there are no decision tables to check yet."""
    if "decision_versions" not in table_names(conn) or "products" not in table_names(conn):
        return None
    broken = []
    previous = conn.row_factory
    conn.row_factory = sqlite3.Row               # verify_chain reads rows by name; a plain read-only connection has no factory
    try:
        for (product_id,) in conn.execute("SELECT id FROM products ORDER BY id").fetchall():
            result = verify_chain(conn, product_id)
            if not result["ok"]:
                broken.append({"product_id": product_id, "broken_at_version": result["broken_at_version"]})
    finally:
        conn.row_factory = previous
    return broken


def counts(conn: sqlite3.Connection) -> dict:
    tables = table_names(conn)
    return {key: (conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0] if table in tables else 0)
            for key, table in (("products", "products"), ("versions", "decision_versions"), ("audit_rows", "audit_log"))}


def schema_version(conn: sqlite3.Connection) -> int:
    """The stamped schema version, or -1 when SQLite cannot even read the header (a truncated or damaged file)."""
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    except sqlite3.DatabaseError:
        return -1


def check_database(conn: sqlite3.Connection, *, full: bool = False) -> dict:
    """Everything the operations tooling asks about a database, as plain data. Never raises on a damaged file: damage
    is the answer, reported as `file_ok: False` (and chains_ok False, because nothing was verified)."""
    problems = file_problems(conn, full=full)
    chains = None
    if not problems:                                           # do not trust row reads on a file SQLite calls corrupt
        try:
            chains = broken_chains(conn)
            table_counts = counts(conn)
        except sqlite3.DatabaseError as exc:                   # damage that the pragma did not report (rare, but possible)
            problems = [f"could not read the data: {type(exc).__name__}"]
            chains, table_counts = None, {}
    else:
        table_counts = {}
    return {
        "file_ok": not problems,
        "file_problems": problems,
        "chains_ok": (chains == [] or chains is None) and not problems,
        "broken_chains": chains or [],
        "schema_version": schema_version(conn),
        "counts": table_counts,
        "mode": "full" if full else "quick",
    }
