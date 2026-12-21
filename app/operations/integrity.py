"""Read-only integrity checks, shared by start-up, backups and the `check` command.

Three independent questions:
  * is the SQLite file itself sound? (PRAGMA quick_check / integrity_check)
  * do the decision hash chains still verify? Every approved version links to the one before by hash; an edit made
    outside the application (for example with the immutability triggers dropped) breaks the chain.
  * is the SCHEMA the one this build expects? The hash chain only notices an edit AFTER it was made; the triggers that
    make history append-only are what stops it, so a file whose triggers were dropped or neutralised is refused
    before it can be written to, whether or not anyone has used the gap yet.
"""
import sqlite3
from typing import Optional

from ..db import SCHEMA_VERSION, connect, verify_chain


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


_REFERENCE: dict = {}


def _reference() -> dict:
    """The tables (with their columns) and triggers a database of THIS build has: whatever connect() builds from nothing."""
    if not _REFERENCE:
        conn = connect(":memory:")
        try:
            tables = {name: {r[1] for r in conn.execute(f'PRAGMA table_info("{name}")')} for name in table_names(conn)}
            triggers = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
        finally:
            conn.close()
        _REFERENCE.update(tables=tables, triggers=triggers)
    return _REFERENCE


def shape_problems(conn: sqlite3.Connection) -> list:
    """What is missing from, or neutralised in, a database stamped with THIS build's schema version: tables, columns, and
    above all the append-only triggers. Extra objects are ignored (the operational tables share the file by default),
    and a trigger is judged by its name and by still containing a RAISE, not by its exact text, so a file written by an
    earlier build of the same schema version is never refused for a cosmetic difference. [] when the shape is right.
    Older files are not judged here: opening them migrates them (and a migration is exactly what adds what they lack)."""
    if schema_version(conn) != SCHEMA_VERSION:
        return []
    reference, problems = _reference(), []
    try:
        tables = table_names(conn)
        triggers = {r[0]: (r[1] or "") for r in conn.execute("SELECT name, sql FROM sqlite_master WHERE type='trigger'")}
        for table in sorted(reference["tables"]):
            if table not in tables:
                problems.append(f"table {table} is missing")
                continue
            have = {r[1] for r in conn.execute(f'PRAGMA table_info("{table}")')}
            lacking = sorted(reference["tables"][table] - have)
            if lacking:
                problems.append(f"table {table} lacks column(s) {', '.join(lacking)}")
        for name in sorted(reference["triggers"]):
            if name not in triggers:
                problems.append(f"the protection {name} is missing, so history could be edited without trace")
            elif "RAISE" not in triggers[name].upper():
                problems.append(f"the protection {name} no longer refuses changes")
    except sqlite3.DatabaseError as exc:
        problems.append(f"could not read the schema: {type(exc).__name__}")
    return problems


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
    shape: list = []
    if not problems:                                           # do not trust row reads on a file SQLite calls corrupt
        try:
            chains = broken_chains(conn)
            table_counts = counts(conn)
            shape = shape_problems(conn)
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
        "shape_problems": shape,
        "schema_version": schema_version(conn),
        "counts": table_counts,
        "mode": "full" if full else "quick",
    }
