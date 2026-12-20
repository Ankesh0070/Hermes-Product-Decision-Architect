"""Database readiness: a database whose protections are gone is refused before anything can be written to it, a bad
backup is found by a drill and not by an incident, and the file is never touched while it is being judged."""
import hashlib
import json
import shutil
import sqlite3
from pathlib import Path

import pytest

from app.db import SCHEMA_VERSION, connect
from app.hardening.settings import Settings
from app.operations import cli
from app.operations.backup import create_backup, list_backups
from app.operations.integrity import check_database, shape_problems
from app.operations.startup import StartupError, run_startup_checks
from ops_support import LogCapture, make_database


def sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def settings_for(db, tmp_path, **kw) -> Settings:
    return Settings(env="test", db_path=str(db), ops_db_path=str(db), backup_dir=str(tmp_path / "backups"), **kw)


@pytest.fixture
def db(tmp_path):
    return make_database(tmp_path / "live" / "x", versions=3)


def edit(path, *statements):
    raw = sqlite3.connect(str(path))
    try:
        for statement in statements:
            raw.execute(statement)
        raw.commit()
    finally:
        raw.close()


def run_cli(capsys, *argv):
    code = cli.main(list(argv))
    out = capsys.readouterr()
    return code, json.loads(out.out or out.err)


# =================================================================================================== the schema shape
def test_a_healthy_database_has_no_shape_problems(db):
    conn = connect(db)
    try:
        assert shape_problems(conn) == []
    finally:
        conn.close()


ALL_PROTECTIONS = ["decision_versions_no_update", "decision_versions_no_delete", "evidence_no_update", "evidence_no_delete",
                   "analyses_no_update", "analyses_no_delete", "proposals_guard_update", "proposals_no_delete",
                   "decision_drafts_guard_update", "decision_drafts_no_delete", "draft_evidence_no_update",
                   "draft_evidence_no_delete", "audit_request_no_update", "audit_request_no_delete", "audit_log_no_update",
                   "audit_log_no_delete", "decision_reviews_guard_update", "decision_reviews_no_delete"]


@pytest.mark.parametrize("trigger", ALL_PROTECTIONS)
def test_every_single_dropped_protection_is_found_before_anything_is_written(db, tmp_path, trigger):
    edit(db, f"DROP TRIGGER {trigger}")
    before = sha(db)
    with pytest.raises(StartupError) as refused:
        run_startup_checks(settings_for(db, tmp_path))
    assert trigger in str(refused.value) and "integrity checks" in str(refused.value)
    assert sha(db) == before, "judging the file must not change it (opening it normally would silently re-create the trigger)"


def test_the_list_above_is_every_protection_the_schema_creates(db):
    """The explicit list is an independent record of what must exist. If the schema gains a protection this fails, so the
    new one is added to the list on purpose (and so is judged by every start-up) rather than by accident."""
    conn = connect(db)
    try:
        names = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'")}
    finally:
        conn.close()
    assert names == set(ALL_PROTECTIONS)


def test_a_protection_that_still_exists_but_no_longer_refuses_is_found(db, tmp_path):
    edit(db, "DROP TRIGGER decision_versions_no_update",
         "CREATE TRIGGER decision_versions_no_update BEFORE UPDATE ON decision_versions BEGIN SELECT 1; END")
    with pytest.raises(StartupError, match="no longer refuses changes"):
        run_startup_checks(settings_for(db, tmp_path))


@pytest.mark.parametrize("table", ["audit_log", "decision_drafts", "proposals"])
def test_a_missing_table_is_found(db, tmp_path, table):
    edit(db, "PRAGMA foreign_keys=OFF", f"DROP TABLE {table}")
    conn = sqlite3.connect(db)
    try:
        assert any(f"table {table} is missing" in p for p in shape_problems(conn))
    finally:
        conn.close()
    with pytest.raises(StartupError, match=f"table {table} is missing"):
        run_startup_checks(settings_for(db, tmp_path))


def test_a_missing_column_is_found(db):
    edit(db, "ALTER TABLE decision_versions DROP COLUMN change_summary")
    conn = sqlite3.connect(db)
    try:
        assert any("lacks column(s) change_summary" in p for p in shape_problems(conn))
    finally:
        conn.close()


def test_extra_objects_are_not_a_problem(db, tmp_path):
    edit(db, "CREATE TABLE operator_notes (id INTEGER PRIMARY KEY, note TEXT)",
         "CREATE TRIGGER operator_notes_log AFTER INSERT ON operator_notes BEGIN SELECT 1; END")
    assert run_startup_checks(settings_for(db, tmp_path))["integrity"] == "ok"


def test_an_older_database_is_not_judged_by_the_new_shape_it_migrates_to_it(db, tmp_path):
    edit(db, "DROP TRIGGER decision_reviews_guard_update", "DROP TABLE IF EXISTS security_events", "PRAGMA user_version = 1")
    report = run_startup_checks(settings_for(db, tmp_path))
    assert report["state"] == "migrated" and report["integrity"] == "ok"
    conn = connect(db)
    try:
        assert shape_problems(conn) == []                          # opening re-created what the old file lacked
    finally:
        conn.close()


def test_warn_mode_carries_on_but_names_the_missing_protection(db, tmp_path):
    edit(db, "DROP TRIGGER audit_log_no_delete")
    with LogCapture() as logs:
        report = run_startup_checks(settings_for(db, tmp_path, startup_checks="warn"))
    assert report["integrity"] == "degraded" and any("audit_log_no_delete" in p for p in report["problems"])
    assert logs.records(event="startup_integrity_degraded")


def test_the_check_command_reports_it_and_exits_3_without_touching_the_file(db, capsys):
    edit(db, "DROP TRIGGER evidence_no_update")
    before = sha(db)
    code, out = run_cli(capsys, "check", "--db", db)
    assert code == cli.EXIT_PROBLEM and out["ok"] is False and any("evidence_no_update" in p for p in out["problems"])
    assert sha(db) == before


def test_a_backup_of_a_stripped_database_is_not_called_verified(db, tmp_path):
    edit(db, "DROP TRIGGER decision_versions_no_delete")
    conn = sqlite3.connect(db)
    try:
        result = check_database(conn)
    finally:
        conn.close()
    assert result["shape_problems"] and result["file_ok"] is True        # the file is sound; its protections are not


# ================================================================================================== the restore drill
@pytest.fixture
def backups(db, tmp_path):
    out = tmp_path / "backups"
    create_backup(db, str(out))
    return out


def test_the_drill_restores_starts_and_cleans_up_without_touching_the_live_database(db, backups, capsys, monkeypatch):
    made = []
    real = __import__("tempfile").mkdtemp
    monkeypatch.setattr("tempfile.mkdtemp", lambda *a, **kw: made.append(real(*a, **kw)) or made[-1])
    before_live, before_backup = sha(db), sorted(p.name for p in backups.rglob("*"))
    code, out = run_cli(capsys, "restore-drill", "--out", str(backups))
    assert code == cli.EXIT_OK and out["ok"] is True and out["problems"] == []
    assert out["counts"] == {"products": 1, "versions": 3, "audit_rows": out["counts"]["audit_rows"]} and out["counts"]["audit_rows"] > 0
    assert out["startup"]["integrity"] == "ok" and out["startup"]["state"] == "current" and out["schema_version"] == SCHEMA_VERSION
    assert out["scratch_removed"] is True and made and not Path(made[0]).exists()
    assert sha(db) == before_live
    assert sorted(p.name for p in backups.rglob("*") if p.name != cli.AUDIT_FILE) == before_backup     # only the audit record is new


def test_the_drill_fails_when_there_is_nothing_to_restore(tmp_path, capsys):
    code = cli.main(["restore-drill", "--out", str(tmp_path / "empty")])
    assert code == cli.EXIT_FAILED and "no verified backup" in capsys.readouterr().err


def test_the_drill_catches_a_backup_that_was_damaged_after_it_was_made(db, backups, capsys):
    target = next(p for p in backups.iterdir() if p.suffix == ".db")
    data = bytearray(target.read_bytes())
    for i in range(2048, 2048 + 64):
        data[i] ^= 0xFF
    target.write_bytes(bytes(data))
    code, out = run_cli(capsys, "restore-drill", "--backup", str(target))
    assert code == cli.EXIT_PROBLEM and out["ok"] is False and out["problems"] and out["scratch_removed"] is True
    assert any("SHA-256" in p or "sqlite" in p for p in out["problems"])


def test_the_drill_flags_a_backup_that_is_too_old_to_be_useful(db, backups, capsys):
    code, out = run_cli(capsys, "restore-drill", "--out", str(backups), "--max-age-hours", "0.00000001")
    assert code == cli.EXIT_PROBLEM and any("hours old" in p for p in out["problems"])
    code, out = run_cli(capsys, "restore-drill", "--out", str(backups), "--max-age-hours", "0")
    assert code == cli.EXIT_OK


def test_the_drill_catches_a_backup_whose_protections_were_stripped_before_it_was_taken(db, tmp_path, capsys):
    edit(db, "DROP TRIGGER decision_versions_no_update")
    out_dir = tmp_path / "stripped-backups"
    made = create_backup(db, str(out_dir))
    assert made["verified"] is False                                        # the backup job already said so (exit 3)
    code = cli.main(["restore-drill", "--out", str(out_dir)])               # so the drill has no verified backup to use
    assert code == cli.EXIT_FAILED and "no verified backup" in capsys.readouterr().err
    code, out = run_cli(capsys, "restore-drill", "--backup", made["path"])  # and if pointed at it anyway, restore refuses it
    assert code == cli.EXIT_PROBLEM and any("decision_versions_no_update" in p for p in out["problems"])
    assert out["scratch_removed"] is True


def test_the_drill_survives_a_backup_from_an_older_schema_by_migrating_the_scratch_copy(db, tmp_path, capsys):
    edit(db, "PRAGMA user_version = 1")
    out_dir = tmp_path / "old-backups"
    create_backup(db, str(out_dir))
    code, out = run_cli(capsys, "restore-drill", "--out", str(out_dir))
    assert code == cli.EXIT_OK and out["needs_migration"] is True and out["startup"]["state"] == "migrated"
    assert list_backups(str(out_dir))                               # the real backup is untouched


# ============================================================================================ the operator audit trail
def audit_lines(folder) -> list:
    path = Path(folder) / cli.AUDIT_FILE
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()] if path.exists() else []


def test_a_backup_leaves_a_finished_record_with_who_what_and_how_it_ended(db, tmp_path, capsys):
    out_dir = tmp_path / "backups"
    out_dir.mkdir()
    code, out = run_cli(capsys, "backup", "--db", db, "--out", str(out_dir))
    started, finished = audit_lines(out_dir)
    assert code == cli.EXIT_OK and (started["phase"], finished["phase"]) == ("started", "finished")
    for record in (started, finished):
        assert record["record"] == "operator_action" and record["command"] == "backup"
        assert record["database"] == "hermes.db" and record["user"] and record["host"] and record["pid"] > 0
        assert record["at"].endswith("+00:00")
    assert finished["outcome"] == "ok" and finished["exit_code"] == 0 and finished["verified"] is True
    assert finished["path"] == Path(out["path"]).name                                     # a name, never a full path


def test_a_failed_restore_is_recorded_with_the_reason(db, backups, tmp_path, capsys):
    target = tmp_path / "already-there.db"
    shutil.copy(db, target)
    backup = next(p for p in backups.iterdir() if p.suffix == ".db")
    code = cli.main(["restore", str(backup), "--db", str(target)])                         # no --force: refused
    capsys.readouterr()
    last = audit_lines(backups)[-1]
    assert code == cli.EXIT_FAILED and last["phase"] == "finished" and last["outcome"] == "failed" and last["exit_code"] == 1
    assert "already exists" in last["error"] and last["backup"] == backup.name


def test_a_restore_is_recorded_next_to_the_backups_so_it_survives_the_replacement_of_the_database(db, backups, tmp_path, capsys):
    target = tmp_path / "replaced.db"
    shutil.copy(db, target)
    backup = next(p for p in backups.iterdir() if p.suffix == ".db")
    code, out = run_cli(capsys, "restore", str(backup), "--db", str(target), "--force")
    started, finished = audit_lines(backups)[-2:]
    assert code == cli.EXIT_OK and started["force"] is True and finished["force"] is True
    assert finished["outcome"] == "ok" and finished["restored"] == "replaced.db"
    assert finished["previous_database_saved_as"].startswith("replaced.pre-restore-")     # the set-aside copy can be found from the record
    assert str(tmp_path) not in json.dumps(audit_lines(backups))                          # no directory layout leaks into it


def test_a_backup_of_a_database_without_its_protections_exits_3_is_never_pruned_and_is_recorded_as_a_problem(db, tmp_path, capsys):
    edit(db, "DROP TRIGGER audit_log_no_update")
    out_dir = tmp_path / "bad-backups"
    out_dir.mkdir()
    code, out = run_cli(capsys, "backup", "--db", db, "--out", str(out_dir), "--keep", "1")
    finished = audit_lines(out_dir)[-1]
    assert code == cli.EXIT_PROBLEM and out["ok"] is False and out["verified"] is False       # the hourly job's alert fires
    assert any("audit_log_no_update" in f for f in out["findings"])
    assert finished["outcome"] == "problem" and finished["exit_code"] == 3 and finished["verified"] is False
    assert [b["verified"] for b in list_backups(str(out_dir))] == [False]


def test_the_drill_and_migrate_are_recorded_and_the_read_only_commands_are_not(db, backups, capsys):
    run_cli(capsys, "restore-drill", "--out", str(backups))
    run_cli(capsys, "list-backups", "--out", str(backups))
    run_cli(capsys, "verify-backup", str(next(p for p in backups.iterdir() if p.suffix == ".db")))
    run_cli(capsys, "check", "--db", db)
    commands = [r["command"] for r in audit_lines(backups)]
    assert commands == ["restore-drill", "restore-drill"]


def test_migrate_is_recorded(db, tmp_path, capsys):
    edit(db, "PRAGMA user_version = 1")
    out_dir = tmp_path / "mig"
    out_dir.mkdir()
    code, out = run_cli(capsys, "migrate", "--db", db, "--out", str(out_dir))
    finished = audit_lines(out_dir)[-1]
    assert code == cli.EXIT_OK and finished["command"] == "migrate" and finished["state"] == "migrated"
    assert finished["pre_migration_backup"].startswith("hermes-") and "/" not in finished["pre_migration_backup"]


def test_a_command_that_fails_before_any_directory_exists_creates_none(tmp_path, capsys):
    out_dir = tmp_path / "typo-dir"
    code = cli.main(["backup", "--db", str(tmp_path / "missing.db"), "--out", str(out_dir)])
    err = capsys.readouterr().err
    assert code == cli.EXIT_FAILED and not out_dir.exists() and json.loads(err)["ok"] is False   # one JSON document, no warning


def test_a_record_that_cannot_be_written_warns_on_stderr_but_never_changes_the_result(db, tmp_path, capsys, monkeypatch):
    out_dir = tmp_path / "ro"
    out_dir.mkdir()
    monkeypatch.setattr(cli, "AUDIT_FILE", "no-such-folder/operator-audit.jsonl")          # opening it raises FileNotFoundError
    code = cli.main(["backup", "--db", db, "--out", str(out_dir)])
    captured = capsys.readouterr()
    assert code == cli.EXIT_OK and json.loads(captured.out)["verified"] is True            # the backup itself is unaffected
    assert "could not be written" in captured.err and captured.err.count("warning") == 1


def test_the_audit_record_holds_no_secret_or_data(db, backups, tmp_path, capsys, monkeypatch):
    anthropic_like, hermes_like = "sk-" + "ant-CANARY" + "0" * 24, "hpk" + "_CANARY" + "0" * 28      # built at run time: not secret-shaped in the repo
    monkeypatch.setenv("ANTHROPIC_API_KEY", anthropic_like)
    monkeypatch.setenv("HERMES_API_KEYS_JSON", json.dumps({hermes_like: "x"}))
    run_cli(capsys, "restore-drill", "--out", str(backups))
    text = (backups / cli.AUDIT_FILE).read_text(encoding="utf-8")
    assert "CANARY" not in text and "decision_text" not in text and "REWRITTEN" not in text
