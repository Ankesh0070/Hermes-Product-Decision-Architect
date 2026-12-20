"""Operator commands:  python -m app.operations <command>

    backup          snapshot the database (safe while the API runs) into a verified, checksummed backup
    list-backups    show the backups in a directory, newest first
    verify-backup   re-check a backup against its manifest (checksum, integrity, hash chains)
    restore         put a verified backup in place (STOP THE SERVICE FIRST; the old file is kept, not deleted)
    check           read-only health check of a database file: schema version, integrity, hash chains
    migrate         bring an older database up to this version (a verified backup is taken first)
    restore-drill   prove the newest backup restores AND starts: restore it to a scratch place, run the start-up checks, discard
    check-config    judge the configuration as a production deployment (errors stop `serve`); never prints a secret
    serve           run the API with production defaults (JSON logs, graceful shutdown, no duplicate access log)

Every command prints ONE JSON document on stdout. Exit codes: 0 = ok, 1 = the operation failed, 2 = bad usage,
3 = the command ran but found a problem (a failed integrity check, an unverified backup). Nothing here prints an API key.

backup, restore, migrate and restore-drill also append two lines (started, finished) to `operator-audit.jsonl` in the
backup directory: who ran what, when, on which file, and how it ended. See docs/OPERATIONS.md, "Operator audit trail".
"""
import argparse
import json
import os
import socket
import sqlite3
import sys
from datetime import datetime, timezone
from pathlib import Path

from .. import config
from ..db import SCHEMA_VERSION
from ..hardening import production
from ..hardening.settings import ConfigError, Settings
from .backup import BackupError, _private, create_backup, list_backups, restore_backup, verify_backup
from .database import is_memory, readonly_uri
from .integrity import check_database
from .startup import INTERRUPTED_TABLES, StartupError, inspect_database, run_startup_checks

EXIT_OK, EXIT_FAILED, EXIT_PROBLEM = 0, 1, 3

AUDIT_FILE = "operator-audit.jsonl"
AUDITED = ("backup", "restore", "migrate", "restore-drill")       # the commands that copy, replace or expose the whole database
_FACT_KEYS = ("verified", "ok", "schema_version", "found_version", "state", "needs_migration", "scratch_removed")
_PATH_FACTS = ("path", "restored", "from_backup", "previous_database_saved_as", "pre_migration_backup", "backup")
_last_document: dict = {}


def _emit(document: dict, stream=None) -> None:
    if stream is None:
        _last_document.clear()
        _last_document.update(document)
    (stream or sys.stdout).write(json.dumps(document, indent=2, sort_keys=True, default=str) + "\n")


def _os_user() -> str:
    try:
        import getpass
        return getpass.getuser()[:64]
    except Exception:                                              # no passwd entry, no USER: still record the action
        return "unknown"


def _audit_directory(args) -> str:
    """Beside the backups the command works on, so the record survives a restore (which replaces the database)."""
    if args.command == "restore" or (args.command == "restore-drill" and args.backup):
        return str(Path(args.backup).resolve().parent)
    return args.out


def _audit(directory: str, args, phase: str, **more):
    """Append one JSON line: True written, False could not be written, None there is no directory to attach it to (the
    command failed before creating one; a typo must not create folders). Best effort by design: the operator is already
    doing the thing, so a full disk must not turn a finished restore into a failure; the caller says so on stderr instead.
    No secret, no full path, no data."""
    record = {"record": "operator_action", "at": datetime.now(timezone.utc).isoformat(timespec="seconds"),
              "command": args.command, "phase": phase, "user": _os_user(), "host": socket.gethostname()[:64], "pid": os.getpid()}
    for key, source in (("database", "db"), ("backup", "backup")):
        value = getattr(args, source, None)
        if value:
            record[key] = Path(value).name
    if getattr(args, "force", False):
        record["force"] = True
    record.update(more)
    try:
        folder = Path(directory)
        if not folder.is_dir():
            return None
        target = folder / AUDIT_FILE
        with open(target, "a", encoding="utf-8") as handle:
            handle.write(json.dumps(record, sort_keys=True, default=str) + "\n")
        _private(target)
        return True
    except OSError:
        return False


def _facts(document: dict) -> dict:
    facts = {key: document[key] for key in _FACT_KEYS if isinstance(document.get(key), (bool, int, str))}
    facts.update({key: Path(str(document[key])).name for key in _PATH_FACTS if document.get(key)})
    if isinstance(document.get("problems"), list):
        facts["problems"] = len(document["problems"])
    return facts


def _default_db() -> str:
    return config.DB_PATH


def _default_backups() -> str:
    return (os.getenv("HERMES_BACKUP_DIR") or "").strip() or "backups"


def cmd_backup(args) -> int:
    result = create_backup(args.db, args.out, keep=args.keep)
    _emit({"ok": result["verified"], **result})
    return EXIT_OK if result["verified"] else EXIT_PROBLEM


def cmd_list(args) -> int:
    _emit({"ok": True, "directory": args.out, "backups": list_backups(args.out)})
    return EXIT_OK


def cmd_verify(args) -> int:
    report = verify_backup(args.backup)
    _emit({"ok": report["ok"], "problems": report["problems"], "backup": args.backup,
           "schema_version": report["manifest"]["schema_version"], "counts": report["manifest"]["counts"],
           "created_at": report["manifest"].get("created_at")})
    return EXIT_OK if report["ok"] else EXIT_PROBLEM


def cmd_restore(args) -> int:
    _emit({"ok": True, **restore_backup(args.backup, args.db, force=args.force)})
    return EXIT_OK


def cmd_restore_drill(args) -> int:
    """Everything a real recovery does, on a scratch copy, so the first time a restore is tried is not during an incident.
    The live database and the backups are only read."""
    import shutil
    import tempfile
    from datetime import datetime, timezone

    if args.backup:
        chosen = {"path": args.backup, "created_at": None}
    else:
        usable = [b for b in list_backups(args.out) if b["verified"]]
        if not usable:
            raise BackupError(f"there is no verified backup in {args.out}; the drill has nothing to restore. "
                              "Take one with `python -m app.operations backup`")
        chosen = usable[0]
    scratch = Path(tempfile.mkdtemp(prefix="hermes-restore-drill-"))
    problems: list = []
    document: dict = {"backup": chosen["path"], "created_at": chosen["created_at"]}
    try:
        target = scratch / "hermes.db"
        restored = restore_backup(chosen["path"], str(target))
        document.update(schema_version=restored["schema_version"], counts=restored["counts"],
                        needs_migration=restored["needs_migration"])
        started = run_startup_checks(Settings(db_path=str(target), ops_db_path=str(target), backup_dir=str(scratch / "backups"),
                                              startup_checks="enforce", auto_migrate=True))
        document["startup"] = {"state": started["state"], "integrity": started["integrity"],
                               "schema_version": started["schema_version"]}
        conn = sqlite3.connect(readonly_uri(str(target)), uri=True, timeout=10)
        try:
            full = check_database(conn, full=True)
        finally:
            conn.close()
        problems += list(full["file_problems"]) + list(full["shape_problems"]) + [
            f"hash chain broken: product {b['product_id']} at version {b['broken_at_version']}" for b in full["broken_chains"]]
        created = chosen["created_at"] or _read_created_at(chosen["path"])
        document["created_at"] = created
        if created and args.max_age_hours:
            age = (datetime.now(timezone.utc) - datetime.fromisoformat(created.replace("Z", "+00:00"))).total_seconds() / 3600
            document["age_hours"] = round(age, 1)
            if age > args.max_age_hours:
                problems.append(f"the newest verified backup is {age:.1f} hours old, older than the {args.max_age_hours} "
                                "hours you allow: a restore would lose that much work")
    except (BackupError, StartupError) as exc:
        problems.append(str(exc))
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    document.update(ok=not problems, problems=problems, scratch_removed=not scratch.exists())
    _emit(document)
    return EXIT_OK if not problems else EXIT_PROBLEM


def _read_created_at(backup_path: str):
    from .backup import _read_manifest
    try:
        return _read_manifest(Path(backup_path)).get("created_at")
    except BackupError:
        return None


def cmd_check(args) -> int:
    """Read-only. Never creates, migrates or repairs anything."""
    if is_memory(args.db) or not Path(args.db).is_file():
        raise StartupError("the database file does not exist")
    info = inspect_database(args.db)
    conn = sqlite3.connect(readonly_uri(args.db), uri=True, timeout=10)
    try:
        report = check_database(conn, full=args.full)
    finally:
        conn.close()
    interrupted = sorted(INTERRUPTED_TABLES & info["tables"])
    problems = list(report["file_problems"]) + list(report["shape_problems"]) + [
        f"hash chain broken: product {b['product_id']} at version {b['broken_at_version']}" for b in report["broken_chains"]]
    if interrupted:
        problems.append(f"interrupted migration: table {interrupted[0]} is still present")
    if info["user_version"] > SCHEMA_VERSION:
        problems.append("the schema is newer than this application supports")
    ok = not problems
    _emit({"ok": ok, "problems": problems, "database": Path(args.db).name, "schema_version_found": info["user_version"],
           "schema_version_expected": SCHEMA_VERSION, "needs_migration": 0 < info["user_version"] < SCHEMA_VERSION
           or (info["user_version"] == 0 and "products" in info["tables"]),
           "counts": report["counts"], "check": report["mode"]})
    return EXIT_OK if ok else EXIT_PROBLEM


def cmd_migrate(args) -> int:
    if is_memory(args.db) or not Path(args.db).is_file():
        raise StartupError("the database file does not exist; there is nothing to migrate")
    settings = Settings(db_path=args.db, backup_dir=args.out, auto_migrate=True, startup_checks="enforce")
    report = run_startup_checks(settings)
    _emit({"ok": True, **report})
    return EXIT_OK


def _read_env_file(path: str) -> dict:
    """KEY=VALUE lines of a deployment's environment file, parsed (never executed, never `${}`-expanded)."""
    from dotenv import dotenv_values
    if not Path(path).is_file():
        raise ConfigError("the environment file does not exist")
    return {k: v for k, v in dotenv_values(path, interpolate=False).items() if v is not None}


def cmd_check_config(args) -> int:
    environ = _read_env_file(args.env_file) if args.env_file else dict(os.environ)
    try:
        settings = Settings.from_env(environ).validate()
    except ConfigError as exc:
        _emit({"ok": False, "profile": None, "errors": [{"severity": production.ERROR, "variable": None, "message": str(exc)}],
               "warnings": [], "keys": None, "config": None})
        return EXIT_PROBLEM
    document = production.report(settings, environ, filesystem=not args.no_filesystem)
    _emit(document)
    return EXIT_OK if document["ok"] else EXIT_PROBLEM


def cmd_serve(args) -> int:
    import uvicorn

    from .logs import configure_logging
    settings = Settings.from_env().validate()
    production.enforce(settings)                  # production only: every ERROR of `check-config` stops the start here
    configure_logging(settings.log_level, settings.log_format, loggers=("hermes", "uvicorn", "uvicorn.error"))
    uvicorn.run("app.api:app", host=args.host, port=args.port, log_config=None, access_log=False,   # our access log replaces uvicorn's
                lifespan="on", server_header=False, timeout_graceful_shutdown=max(1, settings.shutdown_grace_seconds))
    return EXIT_OK


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="python -m app.operations", description=__doc__.split("\n\n")[0])
    sub = parser.add_subparsers(dest="command", required=True)

    def with_db(p):
        p.add_argument("--db", default=_default_db(), help="database file (default: HERMES_DB_PATH)")

    def with_out(p):
        p.add_argument("--out", default=_default_backups(), help="backup directory (default: HERMES_BACKUP_DIR or ./backups)")

    p = sub.add_parser("backup", help="snapshot the database")
    with_db(p), with_out(p)
    p.add_argument("--keep", type=int, default=None, help="afterwards keep only the newest N verified backups")
    p.set_defaults(fn=cmd_backup)

    p = sub.add_parser("list-backups", help="list backups, newest first")
    with_out(p)
    p.set_defaults(fn=cmd_list)

    p = sub.add_parser("verify-backup", help="re-check a backup against its manifest")
    p.add_argument("backup")
    p.set_defaults(fn=cmd_verify)

    p = sub.add_parser("restore", help="restore a verified backup (stop the service first)")
    p.add_argument("backup")
    with_db(p)
    p.add_argument("--force", action="store_true", help="replace an existing database (it is kept next to it, not deleted)")
    p.set_defaults(fn=cmd_restore)

    p = sub.add_parser("check", help="read-only health check of a database file")
    with_db(p)
    p.add_argument("--full", action="store_true", help="full integrity_check (reads every page; slower)")
    p.set_defaults(fn=cmd_check)

    p = sub.add_parser("migrate", help="migrate an older database (backs it up first)")
    with_db(p), with_out(p)
    p.set_defaults(fn=cmd_migrate)

    p = sub.add_parser("restore-drill", help="restore the newest verified backup to a scratch place and start-check it")
    p.add_argument("--backup", help="drill this backup instead of the newest verified one in --out")
    p.add_argument("--out", default=_default_backups(), help="backup directory (default: HERMES_BACKUP_DIR or ./backups)")
    p.add_argument("--max-age-hours", type=float, default=26.0,
                   help="a backup older than this is a problem (default 26: a daily backup plus slack; 0 = do not check)")
    p.set_defaults(fn=cmd_restore_drill)

    p = sub.add_parser("check-config", help="judge the configuration as a production deployment (exit 3 on any error)")
    p.add_argument("--env-file", help="judge this KEY=VALUE file instead of the process environment")
    p.add_argument("--no-filesystem", action="store_true",
                   help="skip checks that need this machine's disk (validate a file from another machine, e.g. in CI)")
    p.set_defaults(fn=cmd_check_config)

    p = sub.add_parser("serve", help="run the API with production defaults")
    p.add_argument("--host", default="127.0.0.1", help="interface to listen on (default 127.0.0.1; use 0.0.0.0 deliberately)")
    p.add_argument("--port", type=int, default=8000)
    p.set_defaults(fn=cmd_serve)
    return parser


def main(argv=None) -> int:
    args = build_parser().parse_args(argv)
    audited, written = args.command in AUDITED, True              # written: False only if a write was attempted and failed
    directory = _audit_directory(args) if audited else ""
    if audited:
        written = _audit(directory, args, "started") is not False
        _last_document.clear()
    error = None
    try:
        code = args.fn(args)
    except (BackupError, StartupError, ConfigError) as exc:
        error, code = str(exc), EXIT_FAILED
        _emit({"ok": False, "error": error}, sys.stderr)
    except sqlite3.Error as exc:
        error, code = f"database error: {type(exc).__name__}", EXIT_FAILED
        _emit({"ok": False, "error": error}, sys.stderr)
    if audited:
        outcome = {EXIT_OK: "ok", EXIT_PROBLEM: "problem"}.get(code, "failed")
        extra = {"error": error[:300]} if error else _facts(_last_document)
        written = (_audit(directory, args, "finished", outcome=outcome, exit_code=code, **extra) is not False) and written
        if not written:
            sys.stderr.write(json.dumps({"warning": "the operator audit record could not be written to the backup directory"}) + "\n")
    return code


if __name__ == "__main__":                       # pragma: no cover
    sys.exit(main())
