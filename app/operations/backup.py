"""Backup, verification and restore of the decision database.

Design rules (each has a test):
  * A backup is taken with SQLite's online backup API: a consistent snapshot while the service keeps running. Copying
    the .db file with `cp` is NOT safe on a live database and is not what this does.
  * A backup is never trusted because it exists. It is written next to a manifest (SHA-256, size, schema version,
    row counts, integrity and hash-chain results); restore re-verifies all of it first.
  * A backup of a damaged database is still kept (it is evidence) but is marked unverified, is never pruned, and
    can never be restored by this tool.
  * Restore never deletes anything: the database it replaces is renamed aside, byte for byte, together with its
    -wal / -shm / -journal files, so a restore can itself be undone.
  * Restore refuses to run over an existing database without --force, refuses a backup from a NEWER schema, and
    checks the restored file before reporting success.
  * Nothing here prints or stores an API key (keys live outside the database), and the manifest records only the
    source file's base name, never its path.
"""
import hashlib
import json
import os
import re
import sqlite3
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Optional

from ..db import SCHEMA_VERSION
from .database import is_memory, readonly_uri
from .integrity import check_database

MANIFEST_SUFFIX = ".manifest.json"
MANIFEST_FORMAT = 1
BACKUP_NAME = re.compile(r"^hermes-(\d{8}T\d{6}Z)\.db$")
SIDECARS = ("-wal", "-shm", "-journal")
APP_VERSION = "0.1.0"


class BackupError(Exception):
    """A backup or restore step failed, or a backup is not trustworthy. The message is safe to show an operator."""


def _stamp(moment: datetime) -> str:
    return moment.astimezone(timezone.utc).strftime("%Y%m%dT%H%M%SZ")


def _sha256(path: Path) -> str:
    digest = hashlib.sha256()
    with open(path, "rb") as fh:
        for block in iter(lambda: fh.read(1024 * 1024), b""):
            digest.update(block)
    return digest.hexdigest()


def _private(path: Path) -> None:
    try:
        os.chmod(path, 0o600)                         # a backup holds every decision: owner-only where the OS has modes
    except OSError:
        pass


def _manifest_path(backup: Path) -> Path:
    return backup.with_name(backup.name + MANIFEST_SUFFIX)


def _read_manifest(backup: Path) -> dict:
    manifest = _manifest_path(backup)
    if not manifest.is_file():
        raise BackupError("no manifest next to the backup: an unlabelled backup is not trusted")
    try:
        data = json.loads(manifest.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        raise BackupError("the manifest is unreadable") from None
    needed = {"format", "sha256", "size_bytes", "schema_version", "counts", "file_ok", "chains_ok"}
    if not isinstance(data, dict) or not needed <= set(data) or data.get("format") != MANIFEST_FORMAT:
        raise BackupError("the manifest is not in a format this version understands")
    return data


def _open_readonly(path: Path) -> sqlite3.Connection:
    return sqlite3.connect(readonly_uri(str(path)), uri=True, timeout=30)


def _snapshot(source_uri_or_path, destination: Path, *, uri: bool) -> None:
    src = sqlite3.connect(source_uri_or_path, uri=uri, timeout=30)
    try:
        dst = sqlite3.connect(str(destination))
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


# ---------------------------------------------------------------------------------------------------------------
def create_backup(db_path: str, out_dir: str, *, now: Optional[datetime] = None, keep: Optional[int] = None) -> dict:
    """Snapshot `db_path` into `out_dir` as hermes-<UTC timestamp>.db plus a manifest. Safe while the API is running.
    Returns the manifest (plus `path`). `verified` is False if the copy fails an integrity or hash-chain check."""
    if is_memory(db_path):
        raise BackupError("an in-memory database cannot be backed up")
    source = Path(db_path)
    if not source.is_file():
        raise BackupError("the database file does not exist")
    if keep is not None and keep < 1:
        raise BackupError("--keep must be at least 1")
    out = Path(out_dir)
    try:
        out.mkdir(parents=True, exist_ok=True)
    except OSError:
        raise BackupError("cannot create or use the backup directory") from None
    moment = now or datetime.now(timezone.utc)
    final = out / f"hermes-{_stamp(moment)}.db"
    while final.exists() or _manifest_path(final).exists():        # same second: step forward, never overwrite
        moment += timedelta(seconds=1)
        final = out / f"hermes-{_stamp(moment)}.db"
    partial = final.with_name(final.name + ".partial")
    tmp_manifest = _manifest_path(final).with_name(_manifest_path(final).name + ".partial")
    try:
        try:
            _snapshot(readonly_uri(str(source)), partial, uri=True)
        except sqlite3.Error as exc:
            if Path(str(source) + "-journal").is_file() and "readonly" in str(exc).lower():
                raise BackupError("the database has an unrecovered journal from a crash; start the service once so SQLite "
                                  "can recover it, then back up (a read-only backup cannot recover it)") from None
            raise BackupError(f"could not read the database: {type(exc).__name__}") from None
        check = _open_and_check(partial, full=True)
        manifest = {
            "format": MANIFEST_FORMAT,
            "created_at": moment.astimezone(timezone.utc).isoformat(timespec="seconds"),
            "app_version": APP_VERSION,
            "source": source.name,
            "db_file": final.name,
            "sha256": _sha256(partial),
            "size_bytes": partial.stat().st_size,
            "schema_version": check["schema_version"],
            "counts": check["counts"],
            "file_ok": check["file_ok"],
            "chains_ok": check["chains_ok"],
            "shape_ok": not check["shape_problems"],                  # absent in manifests written before this check existed
            "findings": check["file_problems"] + list(check["shape_problems"]) + [
                f"hash chain broken: product {b['product_id']} at version {b['broken_at_version']}" for b in check["broken_chains"]],
        }
        tmp_manifest.write_text(json.dumps(manifest, indent=2, sort_keys=True) + "\n", encoding="utf-8")
        os.replace(partial, final)
        os.replace(tmp_manifest, _manifest_path(final))
        _private(final)
        _private(_manifest_path(final))
    except BaseException as exc:
        for leftover in (partial, tmp_manifest):
            try:
                leftover.unlink()
            except OSError:
                pass
        if isinstance(exc, OSError):                                  # disk full, permissions: say so, in our own words
            raise BackupError(f"could not write the backup: {type(exc).__name__}") from None
        raise
    manifest["path"] = str(final)
    manifest["verified"] = manifest["file_ok"] and manifest["chains_ok"] and manifest["shape_ok"]
    manifest["pruned"] = prune(out, keep) if keep else []
    return manifest


def _open_and_check(path: Path, *, full: bool) -> dict:
    try:
        conn = _open_readonly(path)
    except sqlite3.Error:
        return {"file_ok": False, "file_problems": ["not a readable SQLite database"], "chains_ok": False,
                "broken_chains": [], "shape_problems": [], "schema_version": -1, "counts": {}, "mode": "full" if full else "quick"}
    try:
        return check_database(conn, full=full)
    finally:
        conn.close()


def list_backups(out_dir: str) -> list:
    """Backups in `out_dir`, newest first: [{path, verified, created_at}]. Unrecognised files are ignored."""
    out = Path(out_dir)
    found = []
    if not out.is_dir():
        return found
    for entry in sorted(out.iterdir(), reverse=True):
        if not BACKUP_NAME.match(entry.name):
            continue
        try:
            m = _read_manifest(entry)
            verified = bool(m["file_ok"] and m["chains_ok"] and m.get("shape_ok", True))
            created = m.get("created_at")
        except BackupError:
            verified, created = False, None
        found.append({"path": str(entry), "verified": verified, "created_at": created})
    return found


def backup_status(out_dir: str, limit: int = 20, now: Optional[datetime] = None) -> dict:
    """What an operator needs to see about backups, read-only: the newest `limit` backups with their verification
    result, and how old the newest VERIFIED one is. File names only: the directory path is never returned."""
    moment = now or datetime.now(timezone.utc)
    out = Path(out_dir)
    found = list_backups(out_dir) if out.is_dir() else []
    backups = []
    for entry in found[:max(1, limit)]:
        path = Path(entry["path"])
        item = {"name": path.name, "created_at": entry["created_at"], "verified": entry["verified"],
                "size_bytes": None, "schema_version": None, "counts": None}
        try:
            manifest = _read_manifest(path)
            item.update(size_bytes=manifest["size_bytes"], schema_version=manifest["schema_version"],
                        counts=manifest["counts"])
        except BackupError:
            pass                                     # listed as unverified, with no details we cannot vouch for
        backups.append(item)
    newest = next((b for b in found if b["verified"] and b["created_at"]), None)
    age = None
    if newest is not None:
        try:
            age = max(0, int((moment - datetime.fromisoformat(newest["created_at"])).total_seconds()))
        except (TypeError, ValueError):
            age = None
    return {"directory_exists": out.is_dir(), "count": len(found),
            "verified_count": sum(1 for b in found if b["verified"]),
            "newest_verified_at": newest["created_at"] if newest else None,
            "newest_verified_age_seconds": age, "backups": backups}


def prune(out_dir: Path, keep: int) -> list:
    """Delete the oldest VERIFIED backups beyond the newest `keep`. Unverified backups, files this tool did not name
    and anything else in the directory are never touched, so a run of bad backups cannot push out the last good one."""
    verified = [b for b in list_backups(str(out_dir)) if b["verified"]]
    removed = []
    for old in verified[keep:]:
        path = Path(old["path"])
        for target in (path, _manifest_path(path)):
            try:
                target.unlink()
            except OSError:
                pass
        removed.append(path.name)
    return removed


def verify_backup(backup_path: str) -> dict:
    """Re-check a backup against its manifest. Returns {ok, problems, manifest}; raises BackupError only when there
    is nothing to check (file or manifest missing)."""
    backup = Path(backup_path)
    if not backup.is_file():
        raise BackupError("the backup file does not exist")
    manifest = _read_manifest(backup)
    problems = []
    if backup.stat().st_size != manifest["size_bytes"]:
        problems.append("size differs from the manifest")
    if _sha256(backup) != manifest["sha256"]:
        problems.append("SHA-256 differs from the manifest: the file changed after it was written")
    if not manifest["file_ok"] or not manifest["chains_ok"] or not manifest.get("shape_ok", True):
        problems.append("the backup was taken from a database that failed its own checks (see the manifest findings)")
    check = _open_and_check(backup, full=True)
    if not check["file_ok"]:
        problems.extend(f"sqlite: {p}" for p in check["file_problems"])
    if not check["chains_ok"]:
        problems.append("a decision hash chain does not verify")
    problems.extend(f"schema: {p}" for p in check["shape_problems"])      # a copy without its append-only protections is not a safe copy
    if check["file_ok"] and check["counts"] != manifest["counts"]:
        problems.append("row counts differ from the manifest")
    if check["schema_version"] > SCHEMA_VERSION:
        problems.append(f"schema version {check['schema_version']} is newer than this application supports "
                        f"({SCHEMA_VERSION})")
    return {"ok": not problems, "problems": problems, "manifest": manifest, "check": check}


def restore_backup(backup_path: str, db_path: str, *, force: bool = False, now: Optional[datetime] = None) -> dict:
    """Put a verified backup in place as `db_path`. The service must be stopped first (see docs/RUNBOOK.md)."""
    if is_memory(db_path):
        raise BackupError("cannot restore into an in-memory database")
    report = verify_backup(backup_path)
    if not report["ok"]:
        raise BackupError("refusing to restore: " + "; ".join(report["problems"]))
    target = Path(db_path)
    if not target.parent.is_dir():
        raise BackupError("the directory of the target database does not exist")
    if target.exists() and not force:
        raise BackupError("the target database already exists; stop the service and pass --force to replace it "
                          "(the current file is kept next to it, not deleted)")
    moment = now or datetime.now(timezone.utc)
    staging = target.with_name(f"{target.name}.restoring-{os.getpid()}")
    aside = None
    moved: list = []
    try:
        try:
            _snapshot(readonly_uri(backup_path), staging, uri=True)
        except sqlite3.Error as exc:
            raise BackupError(f"could not copy the backup: {type(exc).__name__}") from None
        staged = _open_and_check(staging, full=True)
        if not staged["file_ok"] or not staged["chains_ok"] or staged["counts"] != report["manifest"]["counts"]:
            raise BackupError("the restored copy failed verification; nothing was changed")
        stem = f"{target.stem}.pre-restore-{_stamp(moment)}"
        for i in range(100):
            aside = target.with_name(f"{stem}{'' if i == 0 else f'-{i}'}.db")
            if not aside.exists():
                break
        else:
            raise BackupError("could not find a free name for the saved copy of the current database")
        try:
            for suffix in ("",) + SIDECARS:                       # the database and any leftover journal files
                src = target.with_name(target.name + suffix)
                if src.exists():
                    dest = aside.with_name(aside.name + suffix)
                    os.replace(src, dest)
                    moved.append((src, dest))
        except OSError:
            raise BackupError("the current database is in use: stop the service first. Nothing was changed.") from None
        try:
            os.replace(staging, target)
        except OSError:
            raise BackupError("could not move the restored file into place") from None
    except BaseException:
        for original, dest in reversed(moved):                    # undo: the old database goes back where it was
            try:
                os.replace(dest, original)
            except OSError:
                pass
        raise
    finally:
        try:
            staging.unlink()
        except OSError:
            pass
    _private(target)
    final = _open_and_check(target, full=True)
    if not final["file_ok"] or not final["chains_ok"]:
        raise BackupError("the restored database failed its final check; the previous database is saved as "
                          f"{aside.name if moved else '(none)'}")
    return {
        "restored": str(target),
        "from_backup": str(backup_path),
        "schema_version": final["schema_version"],
        "counts": final["counts"],
        "previous_database_saved_as": str(aside) if moved else None,
        "needs_migration": final["schema_version"] < SCHEMA_VERSION,
    }
