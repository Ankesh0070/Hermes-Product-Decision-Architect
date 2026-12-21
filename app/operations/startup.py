"""Start-up checks: refuse to serve from a database that is wrong, instead of finding out on the first request.

Fail closed. Each of these stops the server from starting (uvicorn exits non-zero, nothing is served):

  * the database file is not a SQLite database, or its directory is missing / not writable;
  * its schema is NEWER than this build understands (an old build must never write into a schema it does not know);
  * a previous migration was interrupted (the leftover audit_log_old / audit_log_new table is still there);
  * it needs migrating but HERMES_AUTO_MIGRATE=false (migrate deliberately: `python -m app.operations migrate`);
  * it needs migrating and the safety backup taken first could not be written (never migrate without a way back);
  * the migration itself failed, or did not leave the schema at the expected version;
  * with HERMES_STARTUP_CHECKS=enforce (the default): SQLite reports file corruption, or a decision hash chain no
    longer verifies. `warn` logs it loudly and carries on; `off` skips these two checks only.

Two properties worth knowing (each has a test):

  * A refusal never modifies the database. The integrity check reads the file READ-ONLY, before db.connect() (which
    would re-create a dropped trigger and so change the very file an investigator needs untouched).
  * A restart after a crash works. A crash mid-write leaves <db>-journal behind; SQLite undoes the half-written
    transaction the next time the file is opened read-write, but a read-only open cannot and fails. So start-up first
    keeps a copy of the crash image, then lets SQLite recover. Without this the service would refuse to restart after a
    power cut, with advice ("restore a backup") that throws away committed data.

Migration is deliberately conservative: db.connect() already applies idempotent, additive upgrades, so this module's
job is the surrounding safety (detect, back up first, verify afterwards), not a second migration engine.
"""
import logging
import os
import shutil
import sqlite3
from datetime import datetime, timezone
from pathlib import Path

from typing import Optional

from ..db import SCHEMA_VERSION, SchemaTooNew, connect
from .backup import BackupError, create_backup
from .database import is_memory, readonly_uri
from .integrity import check_database, table_names

log = logging.getLogger("hermes.startup")

DOMAIN_TABLES = {"products", "decision_versions"}
INTERRUPTED_TABLES = {"audit_log_old", "audit_log_new"}


class StartupError(Exception):
    """The application must not start. The message tells the operator what to do next."""


def has_journal(path: str) -> bool:
    """True when a non-empty rollback journal sits next to the database: the service stopped in the middle of a write."""
    journal = Path(path + "-journal")
    try:
        return journal.is_file() and journal.stat().st_size > 0
    except OSError:
        return False


def recover_journal(path: str, backup_dir: str, *, now: Optional[datetime] = None) -> Optional[dict]:
    """After a crash, keep a copy of the crash image, then let SQLite roll the half-written transaction back (opening
    the file read-write does that). Returns None when there is nothing to recover, else {"crash_image": path-or-None}.
    A failed copy is logged and does not stop the recovery: SQLite's rollback only discards work that never committed."""
    if is_memory(path) or not Path(path).is_file() or not has_journal(path):
        return None
    image = None
    try:
        stamp = (now or datetime.now(timezone.utc)).strftime("%Y%m%dT%H%M%SZ")
        folder = Path(backup_dir) / f"crash-image-{stamp}"
        folder.mkdir(parents=True, exist_ok=True)
        shutil.copy2(path, folder / Path(path).name)
        shutil.copy2(path + "-journal", folder / (Path(path).name + "-journal"))
        image = str(folder)
    except OSError as exc:
        log.warning("could not keep a copy of the crash image before recovery (%s); recovering anyway", type(exc).__name__,
                    extra={"event": "crash_image_not_saved", "fields": {"error": type(exc).__name__}})
    try:
        conn = sqlite3.connect(path, timeout=10)
        try:
            conn.execute("SELECT COUNT(*) FROM sqlite_master").fetchone()        # opening a hot journal rolls it back here
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise StartupError(f"The database has an unrecovered journal from a crash and SQLite could not recover it "
                           f"({type(exc).__name__}). Do not start the service: restore the latest verified backup "
                           "(docs/RUNBOOK.md, section 'Restore'); the crash image was kept "
                           f"{'in ' + image if image else 'nowhere (copying failed)'}.") from None
    log.warning("recovered the database after an unclean stop; the crash image was kept", extra={
        "event": "journal_recovered", "fields": {"crash_image": image}})
    return {"crash_image": image}


def inspect_database(path: str) -> dict:
    """What is in the file, read-only. {exists, tables, user_version}."""
    if is_memory(path) or not Path(path).exists():
        return {"exists": False, "tables": set(), "user_version": 0}
    try:
        conn = sqlite3.connect(readonly_uri(path), uri=True, timeout=5)
        try:
            return {"exists": True, "tables": table_names(conn),
                    "user_version": conn.execute("PRAGMA user_version").fetchone()[0]}
        finally:
            conn.close()
    except sqlite3.DatabaseError as exc:
        if has_journal(path) and "readonly" in str(exc).lower():
            raise StartupError("The database has an unrecovered journal from a crash, and a read-only check cannot "
                               "recover it. Start the service (it recovers the file and keeps a copy of the crash "
                               "image), then run this again.") from None
        raise StartupError(f"The database file cannot be read as SQLite ({type(exc).__name__}). Do not start the "
                           "service on it: restore the latest verified backup (docs/RUNBOOK.md, section "
                           "'Restore').") from None


def run_startup_checks(settings) -> dict:
    """Verify (and if allowed, migrate) the decision database. Returns a report; raises StartupError to refuse."""
    path = settings.db_path
    report = {"database": "memory" if is_memory(path) else "file", "schema_version": SCHEMA_VERSION,
              "found_version": 0, "state": "fresh", "pre_migration_backup": None, "integrity": "skipped",
              "problems": [], "counts": {}, "mode": settings.startup_checks, "recovery": None}

    if not is_memory(path):
        parent = Path(path).resolve().parent
        if not parent.is_dir():
            raise StartupError("The directory that should hold the database does not exist. Create it and make it "
                               "writable by the service account.")
        target_for_access = Path(path) if Path(path).exists() else parent
        if not os.access(target_for_access, os.W_OK):
            raise StartupError("The database (or its directory) is not writable by the service account.")

    report["recovery"] = recover_journal(path, settings.backup_dir)
    info = inspect_database(path)
    report["found_version"] = info["user_version"]
    left = sorted(INTERRUPTED_TABLES & info["tables"])
    if left:
        raise StartupError(f"A previous migration was interrupted (table {left[0]} is still in the file). The data "
                           "may be split across two tables. Do not start the service: restore the latest verified "
                           "backup (docs/RUNBOOK.md, section 'Restore').")
    if info["user_version"] > SCHEMA_VERSION:
        raise StartupError(f"The database schema is version {info['user_version']} but this build supports up to "
                           f"{SCHEMA_VERSION}. Upgrade the application, or restore a backup made by this version.")

    has_data = bool(DOMAIN_TABLES & info["tables"])
    needs_migration = has_data and info["user_version"] < SCHEMA_VERSION
    if needs_migration:
        report["state"] = "migrated"
        if not settings.auto_migrate:
            raise StartupError(f"The database is at schema version {info['user_version']} and needs version "
                               f"{SCHEMA_VERSION}. HERMES_AUTO_MIGRATE is false, so migrate deliberately first: "
                               "python -m app.operations migrate")
        try:
            made = create_backup(path, settings.backup_dir)
        except BackupError as exc:
            raise StartupError(f"Refusing to migrate without a safety backup, and the backup failed: {exc}") from None
        report["pre_migration_backup"] = made["path"]
        log.info("pre-migration backup written", extra={"event": "pre_migration_backup", "fields": {
            "backup": made["path"], "from_version": info["user_version"], "to_version": SCHEMA_VERSION}})
    elif has_data:
        report["state"] = "current"

    if info["exists"] and settings.startup_checks != "off":
        # Judge the file as it is, read-only, BEFORE anything (migration, trigger re-creation) can change it.
        _judge(settings, report, _readonly_check(path))
    try:
        conn = connect(path)
    except SchemaTooNew as exc:
        raise StartupError(str(exc)) from None
    except sqlite3.Error as exc:
        hint = (f" The pre-migration backup is {report['pre_migration_backup']}." if report["pre_migration_backup"] else "")
        raise StartupError(f"Opening or migrating the database failed ({type(exc).__name__}).{hint} "
                           "Do not start the service; see docs/RUNBOOK.md, section 'Restore'.") from None
    try:
        if conn.execute("PRAGMA user_version").fetchone()[0] != SCHEMA_VERSION:
            raise StartupError("The database was not left at the expected schema version after opening it.")
        if not info["exists"] and settings.startup_checks != "off":
            _judge(settings, report, check_database(conn, full=False))        # a file we just created: nothing to preserve
    finally:
        conn.close()
    return report


def _readonly_check(path: str) -> dict:
    conn = sqlite3.connect(readonly_uri(path), uri=True, timeout=10)
    try:
        return check_database(conn, full=False)
    finally:
        conn.close()


def _judge(settings, report: dict, check: dict) -> None:
    """Turn a check result into the start-up decision: refuse (enforce), carry on loudly (warn), or note it (ok)."""
    report["counts"] = check["counts"]
    report["problems"] = list(check["file_problems"]) + list(check.get("shape_problems", ())) + [
        f"hash chain broken: product {b['product_id']} at version {b['broken_at_version']}"
        for b in check["broken_chains"]]
    if not report["problems"]:
        report["integrity"] = "ok"
        return
    if settings.startup_checks == "enforce":
        raise StartupError("The database failed its integrity checks: " + "; ".join(report["problems"][:5])
                           + ". Do not serve decisions from it. Preserve the file as evidence and restore "
                             "the latest verified backup (docs/INCIDENT_RESPONSE.md). To start anyway "
                             "(not recommended) set HERMES_STARTUP_CHECKS=warn.")
    report["integrity"] = "degraded"
    log.error("database failed its integrity checks; continuing because HERMES_STARTUP_CHECKS=warn",
              extra={"event": "startup_integrity_degraded", "fields": {"problems": report["problems"][:10]}})
