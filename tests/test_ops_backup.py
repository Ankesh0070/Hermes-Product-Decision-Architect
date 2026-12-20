"""Backup, verification and restore: they must be consistent, tamper-evident, and never destroy the data they protect."""
import hashlib
import json
import os
import sqlite3
import stat
import sys
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from app.db import SCHEMA_VERSION, connect, verify_chain
from app.operations import backup as bk
from app.operations.backup import BackupError, create_backup, list_backups, prune, restore_backup, verify_backup
from ops_support import make_database, tamper_with_history

T0 = datetime(2026, 12, 20, 10, 0, 0, tzinfo=timezone.utc)


@pytest.fixture
def db(tmp_path):
    return make_database(tmp_path / "src" / "x", versions=3)


def sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def snapshot(path) -> dict:
    """The decision data in a database, in a form two databases can be compared by."""
    conn = sqlite3.connect(f"file:{Path(path).resolve().as_posix()}?mode=ro", uri=True)
    try:
        return {t: conn.execute(f"SELECT * FROM {t} ORDER BY 1").fetchall() for t in
                ("products", "decision_versions", "decision_drafts", "draft_evidence", "audit_log", "audit_request")}
    finally:
        conn.close()


# ======================= creating a backup =======================
def test_a_backup_is_a_verified_copy_with_a_manifest(db, tmp_path):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    path = Path(result["path"])
    assert path.name == "hermes-20261220T100000Z.db" and path.is_file()
    assert result["verified"] is True and result["file_ok"] and result["chains_ok"] and result["findings"] == []
    assert result["counts"] == {"products": 1, "versions": 3, "audit_rows": 5}      # 1 product + 2 approvals x 2 events
    assert result["schema_version"] == SCHEMA_VERSION and result["sha256"] == sha(path) and result["size_bytes"] == path.stat().st_size
    assert snapshot(path) == snapshot(db)                                         # the same decisions, the same audit trail
    assert verify_chain(connect(str(path)), 1)["ok"] is True


def test_the_manifest_is_next_to_the_backup_and_never_discloses_the_source_path(db, tmp_path):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    manifest_text = (Path(result["path"]).with_name(Path(result["path"]).name + ".manifest.json")).read_text(encoding="utf-8")
    manifest = json.loads(manifest_text)
    assert manifest["source"] == "hermes.db" and manifest["db_file"] == "hermes-20261220T100000Z.db"
    assert str(tmp_path) not in manifest_text and "path" not in manifest and "verified" not in manifest
    assert manifest["created_at"] == "2026-12-20T10:00:00+00:00" and manifest["format"] == 1


def test_a_backup_never_overwrites_an_existing_one_made_in_the_same_second(db, tmp_path):
    first = create_backup(db, str(tmp_path / "out"), now=T0)
    second = create_backup(db, str(tmp_path / "out"), now=T0)
    assert first["path"] != second["path"] and Path(first["path"]).is_file() and Path(second["path"]).is_file()
    assert second["db_file"] == "hermes-20261220T100001Z.db"


def test_the_backup_is_owner_only_where_the_os_has_modes(db, tmp_path):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    if sys.platform == "win32":
        pytest.skip("POSIX permission bits do not exist on Windows")
    assert stat.S_IMODE(os.stat(result["path"]).st_mode) == 0o600


def test_a_backup_taken_while_a_writer_is_mid_transaction_is_consistent(db, tmp_path):
    writer = sqlite3.connect(db, timeout=0.1)
    writer.execute("BEGIN IMMEDIATE")
    writer.execute("INSERT INTO products(name, created_at) VALUES ('half-written', 'now')")   # never committed
    try:
        result = create_backup(db, str(tmp_path / "out"), now=T0)
    finally:
        writer.rollback()
        writer.close()
    assert result["verified"] and result["counts"]["products"] == 1
    assert "half-written" not in Path(result["path"]).read_bytes().decode("latin-1")


def test_a_backup_taken_while_the_service_keeps_writing_is_still_consistent(tmp_path):
    from ops_support import OpsEnv
    env = OpsEnv(tmp_path / "live")
    pid = env.make_product()
    stop = threading.Event()
    errors = []

    def keep_approving():
        try:
            while not stop.is_set():
                env.approve_next(pid)
        except Exception as exc:                                                   # noqa: BLE001
            errors.append(exc)

    worker = threading.Thread(target=keep_approving)
    worker.start()
    try:
        results = [create_backup(env.db_file, str(tmp_path / "out"), now=T0 + timedelta(seconds=i)) for i in range(3)]
    finally:
        stop.set()
        worker.join()
    assert not errors and all(r["verified"] for r in results)
    assert all(r["counts"]["versions"] >= 1 and r["counts"]["audit_rows"] >= 1 for r in results)


def test_the_checks_work_on_a_plain_read_only_connection_without_a_row_factory(db):
    """Regression: backup and start-up open the file read-only with the default row type; the chain check reads rows by
    name. It used to raise TypeError on any database that had data, and nothing noticed because empty ones passed."""
    from app.operations.database import readonly_uri
    from app.operations.integrity import check_database
    conn = sqlite3.connect(readonly_uri(db), uri=True)
    try:
        assert conn.row_factory is None
        report = check_database(conn, full=True)
        assert conn.row_factory is None                                           # and it leaves the connection as it found it
    finally:
        conn.close()
    assert report["file_ok"] and report["chains_ok"] and report["counts"]["versions"] == 3


@pytest.mark.parametrize("damage", ["truncate", "garbage_header", "zero_length"])
def test_a_damaged_file_is_reported_as_damaged_never_as_a_traceback(db, tmp_path, damage):
    """Regression: PRAGMA user_version used to raise on a truncated file, so verify/restore/start-up crashed instead of
    saying "this file is damaged"."""
    from app.operations.integrity import check_database
    broken = tmp_path / "broken.db"
    raw = Path(db).read_bytes()
    broken.write_bytes({"truncate": raw[: len(raw) // 2], "garbage_header": b"X" * 100 + raw[100:], "zero_length": b""}[damage])
    from app.operations.database import readonly_uri
    conn = sqlite3.connect(readonly_uri(str(broken)), uri=True)
    try:
        report = check_database(conn, full=True)
    finally:
        conn.close()
    if damage == "zero_length":                                                   # an empty file is a valid, empty database
        assert report["file_ok"] and report["counts"] == {"products": 0, "versions": 0, "audit_rows": 0}
    else:
        assert report["file_ok"] is False and report["chains_ok"] is False and report["file_problems"]


def test_it_refuses_an_in_memory_or_missing_database_and_a_silly_keep(db, tmp_path):
    with pytest.raises(BackupError, match="in-memory"):
        create_backup(":memory:", str(tmp_path / "out"))
    with pytest.raises(BackupError, match="does not exist"):
        create_backup(str(tmp_path / "nope.db"), str(tmp_path / "out"))
    with pytest.raises(BackupError, match="at least 1"):
        create_backup(db, str(tmp_path / "out"), keep=0)


def test_an_unusable_backup_directory_is_a_clear_error_not_a_traceback(db, tmp_path):
    blocker = tmp_path / "iamafile"
    blocker.write_text("x")
    with pytest.raises(BackupError, match="backup directory"):
        create_backup(db, str(blocker / "sub"))


def test_a_failed_backup_leaves_no_partial_files_behind(db, tmp_path, monkeypatch):
    def boom(*a, **k):
        raise OSError("disk full")
    monkeypatch.setattr(bk.os, "replace", boom)
    with pytest.raises(BackupError, match="could not write"):
        create_backup(db, str(tmp_path / "out"), now=T0)
    assert list((tmp_path / "out").iterdir()) == []


def test_a_backup_of_a_tampered_database_is_kept_as_evidence_but_marked_unverified(db, tmp_path):
    tamper_with_history(db)
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    assert Path(result["path"]).is_file() and result["verified"] is False and result["chains_ok"] is False
    assert any("hash chain broken: product 1 at version 1" in f for f in result["findings"])
    assert verify_backup(result["path"])["ok"] is False


def test_a_backup_of_a_corrupt_file_is_refused_not_pretended(tmp_path):
    bad = tmp_path / "corrupt.db"
    bad.write_bytes(b"this is not a sqlite database at all" * 100)
    with pytest.raises(BackupError):
        create_backup(str(bad), str(tmp_path / "out"))
    assert not list((tmp_path / "out").glob("*.db"))


# ======================= verifying =======================
def test_a_good_backup_verifies(db, tmp_path):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    report = verify_backup(result["path"])
    assert report["ok"] is True and report["problems"] == []


def test_a_single_flipped_byte_is_detected_by_the_checksum(db, tmp_path):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    raw = bytearray(Path(result["path"]).read_bytes())
    raw[-10] ^= 0xFF
    Path(result["path"]).write_bytes(bytes(raw))
    report = verify_backup(result["path"])
    assert report["ok"] is False and any("SHA-256" in p for p in report["problems"])


def test_a_truncated_backup_is_detected(db, tmp_path):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    p = Path(result["path"])
    p.write_bytes(p.read_bytes()[: p.stat().st_size // 2])
    report = verify_backup(str(p))
    assert report["ok"] is False and any("size" in x for x in report["problems"])


def test_a_backup_without_a_manifest_is_not_trusted(db, tmp_path):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    Path(result["path"] + ".manifest.json").unlink()
    with pytest.raises(BackupError, match="manifest"):
        verify_backup(result["path"])


@pytest.mark.parametrize("damage", ["{not json", "[]", '{"format": 1}', '{"format": 99, "sha256": "x", "size_bytes": 1, '
                                    '"schema_version": 2, "counts": {}, "file_ok": true, "chains_ok": true}'])
def test_a_malformed_or_unknown_manifest_is_refused(db, tmp_path, damage):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    Path(result["path"] + ".manifest.json").write_text(damage, encoding="utf-8")
    with pytest.raises(BackupError):
        verify_backup(result["path"])


def test_a_manifest_that_lies_about_the_contents_is_caught(db, tmp_path):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    mpath = Path(result["path"] + ".manifest.json")
    m = json.loads(mpath.read_text(encoding="utf-8"))
    m["counts"]["versions"] = 99
    mpath.write_text(json.dumps(m), encoding="utf-8")
    report = verify_backup(result["path"])
    assert report["ok"] is False and any("row counts" in p for p in report["problems"])


def test_a_backup_from_a_newer_schema_is_flagged(tmp_path):
    src = make_database(tmp_path / "s" / "x", versions=1)
    raw = sqlite3.connect(src)
    raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 5}")
    raw.commit(); raw.close()
    result = create_backup(src, str(tmp_path / "out"), now=T0)
    report = verify_backup(result["path"])
    assert report["ok"] is False and any("newer than this application supports" in p for p in report["problems"])


def test_verifying_a_missing_file_says_so(tmp_path):
    with pytest.raises(BackupError, match="does not exist"):
        verify_backup(str(tmp_path / "ghost.db"))


# ======================= retention =======================
def test_keep_prunes_only_old_verified_backups(db, tmp_path):
    out = str(tmp_path / "out")
    made = [create_backup(db, out, now=T0 + timedelta(minutes=i)) for i in range(5)]
    result = create_backup(db, out, now=T0 + timedelta(minutes=5), keep=2)
    assert len(result["pruned"]) == 4
    left = [Path(b["path"]).name for b in list_backups(out)]
    assert left == [Path(result["path"]).name, Path(made[4]["path"]).name]       # the newest two, newest first
    assert not [p for p in Path(out).iterdir() if p.name.startswith("hermes-20261220T10000") and p.name not in left
                and not p.name.endswith(".manifest.json") and p.suffix == ".db"]


def test_pruning_never_deletes_an_unverified_backup_or_a_file_it_did_not_make(db, tmp_path):
    out = Path(tmp_path / "out")
    good = [create_backup(db, str(out), now=T0 + timedelta(minutes=i)) for i in range(3)]
    tamper_with_history(db)
    bad = create_backup(db, str(out), now=T0 + timedelta(minutes=10))             # unverified, and the newest
    (out / "notes.txt").write_text("keep me")
    (out / "hermes-latest.db").write_text("not ours")
    (out / "hermes-20261220T100000Z.db.bak").write_text("not ours either")
    removed = prune(out, keep=1)
    assert len(removed) == 2                                                      # 3 verified -> keep 1
    assert Path(bad["path"]).is_file() and (out / "notes.txt").exists() and (out / "hermes-latest.db").exists()
    assert (out / "hermes-20261220T100000Z.db.bak").exists()
    assert Path(good[2]["path"]).is_file()                                        # the newest GOOD backup survived


def test_a_run_of_bad_backups_cannot_push_out_the_last_good_one(db, tmp_path):
    out = Path(tmp_path / "out")
    good = create_backup(db, str(out), now=T0)
    tamper_with_history(db)
    for i in range(1, 4):
        create_backup(db, str(out), now=T0 + timedelta(minutes=i), keep=1)
    assert Path(good["path"]).is_file() and verify_backup(good["path"])["ok"] is True


def test_list_backups_ignores_strangers_and_flags_unlabelled_ones(db, tmp_path):
    out = Path(tmp_path / "out")
    one = create_backup(db, str(out), now=T0)
    (out / "readme.md").write_text("x")
    two = create_backup(db, str(out), now=T0 + timedelta(minutes=1))
    Path(two["path"] + ".manifest.json").unlink()
    listed = list_backups(str(out))
    assert [(Path(b["path"]).name, b["verified"]) for b in listed] == [(Path(two["path"]).name, False), (Path(one["path"]).name, True)]
    assert list_backups(str(tmp_path / "nowhere")) == []


# ======================= restoring =======================
def test_restore_into_a_new_place_reproduces_the_database_exactly(db, tmp_path):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    target = tmp_path / "restored" / "hermes.db"
    target.parent.mkdir()
    done = restore_backup(result["path"], str(target))
    assert done["previous_database_saved_as"] is None and done["needs_migration"] is False
    assert done["counts"] == {"products": 1, "versions": 3, "audit_rows": 5}
    assert snapshot(target) == snapshot(db)
    assert verify_chain(connect(str(target)), 1)["ok"] is True


def test_restore_refuses_to_replace_an_existing_database_without_force(db, tmp_path):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    before = sha(db)
    with pytest.raises(BackupError, match="--force"):
        restore_backup(result["path"], db)
    assert sha(db) == before


def test_restore_with_force_keeps_the_old_database_byte_for_byte(db, tmp_path):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    c = sqlite3.connect(db)                                                       # the live database moves on after the backup
    c.execute("INSERT INTO products(name, created_at) VALUES ('later', 'now')")
    c.commit()
    c.close()                                                                     # (an open handle would, correctly, block the rename on Windows)
    before = sha(db)
    done = restore_backup(result["path"], db, force=True, now=T0)
    aside = Path(done["previous_database_saved_as"])
    assert aside.name == "hermes.pre-restore-20261220T100000Z.db" and sha(aside) == before     # nothing was destroyed
    assert snapshot(db) == snapshot(result["path"])                                            # and the backup is in place
    assert len(snapshot(db)["products"]) == 1 and len(snapshot(aside)["products"]) == 2


def test_stale_journal_files_next_to_the_old_database_are_moved_aside_too(db, tmp_path):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    for suffix in ("-wal", "-shm", "-journal"):
        Path(db + suffix).write_bytes(b"stale")
    done = restore_backup(result["path"], db, force=True, now=T0)
    aside = done["previous_database_saved_as"]
    for suffix in ("-wal", "-shm", "-journal"):
        assert not Path(db + suffix).exists() and Path(aside + suffix).read_bytes() == b"stale"
    assert snapshot(db) == snapshot(result["path"])                               # a stale journal cannot corrupt the restore


def test_restore_refuses_a_tampered_backup_and_changes_nothing(db, tmp_path):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    raw = bytearray(Path(result["path"]).read_bytes()); raw[-10] ^= 0xFF
    Path(result["path"]).write_bytes(bytes(raw))
    before = sha(db)
    with pytest.raises(BackupError, match="refusing to restore"):
        restore_backup(result["path"], db, force=True)
    assert sha(db) == before and not list(Path(db).parent.glob("*.pre-restore-*"))


def test_a_backup_with_a_forged_manifest_is_still_caught_by_the_hash_chain(db, tmp_path):
    """An attacker who rewrites a decision inside a backup AND fixes the manifest's checksum and size defeats the checksum.
    Only the independent hash-chain check can still catch it, so it must run on every verification."""
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    path = Path(result["path"])
    tamper_with_history(str(path))                                            # rewrite an approved decision inside the backup
    manifest_file = Path(str(path) + ".manifest.json")
    manifest = json.loads(manifest_file.read_text(encoding="utf-8"))
    manifest["sha256"], manifest["size_bytes"] = sha(path), path.stat().st_size      # ...and make the manifest agree with it
    manifest_file.write_text(json.dumps(manifest), encoding="utf-8")

    report = verify_backup(str(path))
    assert report["ok"] is False
    assert "a decision hash chain does not verify" in report["problems"]             # checksum and size now match: the chain still says no
    assert not any("SHA-256" in p or "size differs" in p for p in report["problems"])
    assert any(p.startswith("schema: the protection decision_versions_no_update is missing") for p in report["problems"])  # and so does the schema check
    target = tmp_path / "t" / "hermes.db"; target.parent.mkdir()
    with pytest.raises(BackupError, match="refusing to restore"):
        restore_backup(str(path), str(target))
    assert not target.exists()


def test_restore_refuses_a_backup_that_was_taken_from_a_broken_database(db, tmp_path):
    tamper_with_history(db)
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    target = tmp_path / "t" / "hermes.db"; target.parent.mkdir()
    with pytest.raises(BackupError, match="refusing to restore"):
        restore_backup(result["path"], str(target))
    assert not target.exists()


def test_restore_refuses_a_backup_from_a_newer_schema(tmp_path):
    src = make_database(tmp_path / "s" / "x", versions=1)
    raw = sqlite3.connect(src); raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}"); raw.commit(); raw.close()
    result = create_backup(src, str(tmp_path / "out"), now=T0)
    with pytest.raises(BackupError, match="newer than this application supports"):
        restore_backup(result["path"], str(tmp_path / "target.db"))
    assert not (tmp_path / "target.db").exists()


def test_restore_checks_the_target_directory_and_memory_targets(db, tmp_path):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    with pytest.raises(BackupError, match="directory"):
        restore_backup(result["path"], str(tmp_path / "no" / "such" / "dir" / "h.db"))
    with pytest.raises(BackupError, match="in-memory"):
        restore_backup(result["path"], ":memory:")


def test_if_the_final_move_fails_the_old_database_is_put_back(db, tmp_path, monkeypatch):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    before, real = sha(db), os.replace
    calls = []

    def flaky(src, dst):
        calls.append(str(dst))
        if str(src).endswith(f".restoring-{os.getpid()}"):                        # moving the staged copy into place fails
            raise OSError("simulated failure")
        return real(src, dst)
    monkeypatch.setattr(bk.os, "replace", flaky)
    with pytest.raises(BackupError, match="could not move"):
        restore_backup(result["path"], db, force=True, now=T0)
    monkeypatch.setattr(bk.os, "replace", real)
    assert Path(db).is_file() and sha(db) == before                               # exactly where it was
    assert not list(Path(db).parent.glob("*.pre-restore-*")) and not list(Path(db).parent.glob("*.restoring-*"))


@pytest.mark.skipif(sys.platform != "win32", reason="POSIX lets you rename an open file; Windows refuses, which is the guard")
def test_on_windows_restoring_over_a_database_that_is_open_is_refused_and_changes_nothing(db, tmp_path):
    result = create_backup(db, str(tmp_path / "out"), now=T0)
    in_use = connect(db)                                                          # the running service's connection
    try:
        before = sha(db)
        with pytest.raises(BackupError, match="in use"):
            restore_backup(result["path"], db, force=True)
        assert sha(db) == before
    finally:
        in_use.close()


def test_restoring_an_older_schema_reports_that_it_needs_migrating_and_start_up_does_it(tmp_path):
    from app.hardening.settings import Settings
    from app.operations.startup import run_startup_checks
    src = make_database(tmp_path / "s" / "x", versions=2)
    raw = sqlite3.connect(src); raw.execute("PRAGMA user_version = 1"); raw.commit(); raw.close()   # a database from before schema 2
    made = create_backup(src, str(tmp_path / "out"), now=T0)
    target = tmp_path / "t" / "hermes.db"; target.parent.mkdir()
    done = restore_backup(made["path"], str(target))
    assert done["schema_version"] == 1 and done["needs_migration"] is True
    report = run_startup_checks(Settings(db_path=str(target), backup_dir=str(tmp_path / "pre")))
    assert report["state"] == "migrated" and report["pre_migration_backup"]
    assert connect(str(target)).execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION


def test_the_application_works_on_a_restored_database(tmp_path):
    """The point of a backup: after a restore the API serves the same decisions and the audit check still passes."""
    from ops_support import OpsEnv
    live = OpsEnv(tmp_path / "live")
    pid = live.make_product()
    live.approve_next(pid)
    made = create_backup(live.db_file, str(tmp_path / "out"), now=T0)
    live.conn.close(); live.ops.close()
    fresh_dir = tmp_path / "fresh"; fresh_dir.mkdir()
    restore_backup(made["path"], str(fresh_dir / "hermes.db"))
    again = OpsEnv(fresh_dir)
    assert again.get(f"/products/{pid}/decision", "viewer").json()["version"] == 2
    assert again.get(f"/products/{pid}/audit-check", "auditor").json()["ok"] is True
    assert again.approve_next(pid) == 3                                           # and it can keep going
