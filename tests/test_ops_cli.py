"""The operator CLI (python -m app.operations): exit codes, one JSON document, nothing destructive by accident."""
import hashlib
import json
import sqlite3
from pathlib import Path

import pytest

from app.db import SCHEMA_VERSION
from app.operations import cli
from app.operations import logs as logs_module
from ops_support import make_crash_image, make_database, tamper_with_history

EXIT_OK, EXIT_FAILED, EXIT_USAGE, EXIT_PROBLEM = 0, 1, 2, 3


def sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def run(capsys, *argv):
    """Run the CLI in-process: (exit code, parsed stdout or None, parsed stderr or None)."""
    code = cli.main([str(a) for a in argv])
    out, err = capsys.readouterr()
    return code, (json.loads(out) if out.strip() else None), (json.loads(err) if err.strip() else None)


@pytest.fixture
def db(tmp_path):
    return make_database(tmp_path / "live" / "x", versions=3)


@pytest.fixture
def backups(tmp_path):
    return str(tmp_path / "backups")


def make_legacy(path) -> None:
    conn = sqlite3.connect(str(path))
    for name in ("idx_audit_event", "idx_audit_actor", "idx_audit_entity"):
        conn.execute(f"DROP INDEX IF EXISTS {name}")
    conn.execute("PRAGMA user_version = 0")
    conn.commit()
    conn.close()


# ======================= backup / list / verify =======================
def test_backup_prints_one_json_document_and_exits_zero(capsys, db, backups):
    code, out, err = run(capsys, "backup", "--db", db, "--out", backups)
    assert code == EXIT_OK and err is None
    assert out["ok"] is True and out["verified"] is True and Path(out["path"]).is_file()
    assert out["counts"] == {"products": 1, "versions": 3, "audit_rows": 5} and out["schema_version"] == SCHEMA_VERSION


def test_backup_keep_prunes_old_verified_backups(capsys, db, backups):
    for _ in range(3):
        run(capsys, "backup", "--db", db, "--out", backups, "--keep", 2)
    code, out, _ = run(capsys, "list-backups", "--out", backups)
    assert code == EXIT_OK and len(out["backups"]) == 2 and all(b["verified"] for b in out["backups"])


def test_backup_of_a_tampered_database_exits_3_but_keeps_the_evidence(capsys, db, backups):
    tamper_with_history(db)
    code, out, err = run(capsys, "backup", "--db", db, "--out", backups)
    assert code == EXIT_PROBLEM and out["ok"] is False and out["verified"] is False
    assert Path(out["path"]).is_file() and any("hash chain broken" in f for f in out["findings"])


def test_backup_of_a_missing_database_fails_with_the_error_on_stderr_and_nothing_on_stdout(capsys, tmp_path, backups):
    code, out, err = run(capsys, "backup", "--db", tmp_path / "nope.db", "--out", backups)
    assert code == EXIT_FAILED and out is None and err["ok"] is False and "does not exist" in err["error"]
    assert not Path(backups).exists() or not list(Path(backups).iterdir())


def test_list_backups_is_newest_first_and_an_empty_directory_is_not_an_error(capsys, db, backups):
    assert run(capsys, "list-backups", "--out", backups)[1] == {"ok": True, "directory": backups, "backups": []}
    run(capsys, "backup", "--db", db, "--out", backups)
    run(capsys, "backup", "--db", db, "--out", backups)
    names = [Path(b["path"]).name for b in run(capsys, "list-backups", "--out", backups)[1]["backups"]]
    assert names == sorted(names, reverse=True) and len(names) == 2


def test_verify_backup_exit_codes_distinguish_ok_damaged_and_unusable(capsys, db, backups, tmp_path):
    made = run(capsys, "backup", "--db", db, "--out", backups)[1]
    code, out, _ = run(capsys, "verify-backup", made["path"])
    assert code == EXIT_OK and out["ok"] is True and out["problems"] == [] and out["counts"]["versions"] == 3

    raw = bytearray(Path(made["path"]).read_bytes()); raw[-10] ^= 0xFF
    Path(made["path"]).write_bytes(bytes(raw))
    code, out, _ = run(capsys, "verify-backup", made["path"])
    assert code == EXIT_PROBLEM and out["ok"] is False and any("SHA-256" in p for p in out["problems"])

    code, out, err = run(capsys, "verify-backup", tmp_path / "missing.db")
    assert code == EXIT_FAILED and out is None and "does not exist" in err["error"]


# ======================= restore =======================
def test_restore_into_a_new_file(capsys, db, backups, tmp_path):
    made = run(capsys, "backup", "--db", db, "--out", backups)[1]
    target = tmp_path / "new" / "hermes.db"
    target.parent.mkdir()
    code, out, _ = run(capsys, "restore", made["path"], "--db", target)
    assert code == EXIT_OK and out["ok"] is True and out["previous_database_saved_as"] is None
    assert out["counts"]["versions"] == 3 and target.is_file()


def test_restore_refuses_to_replace_without_force_and_changes_nothing(capsys, db, backups):
    made = run(capsys, "backup", "--db", db, "--out", backups)[1]
    before = sha(db)
    code, out, err = run(capsys, "restore", made["path"], "--db", db)
    assert code == EXIT_FAILED and out is None and "--force" in err["error"] and sha(db) == before


def test_restore_force_keeps_the_replaced_database(capsys, db, backups):
    made = run(capsys, "backup", "--db", db, "--out", backups)[1]
    before = sha(db)
    code, out, _ = run(capsys, "restore", made["path"], "--db", db, "--force")
    assert code == EXIT_OK and sha(out["previous_database_saved_as"]) == before


def test_restore_refuses_a_damaged_backup(capsys, db, backups, tmp_path):
    made = run(capsys, "backup", "--db", db, "--out", backups)[1]
    raw = bytearray(Path(made["path"]).read_bytes()); raw[-10] ^= 0xFF
    Path(made["path"]).write_bytes(bytes(raw))
    target = tmp_path / "t.db"
    code, out, err = run(capsys, "restore", made["path"], "--db", target)
    assert code == EXIT_FAILED and "refusing to restore" in err["error"] and not target.exists()


# ======================= check =======================
def test_check_a_healthy_database(capsys, db):
    before = sha(db)
    code, out, err = run(capsys, "check", "--db", db)
    assert code == EXIT_OK and err is None
    assert out == {"ok": True, "problems": [], "database": "hermes.db", "schema_version_found": SCHEMA_VERSION,
                   "schema_version_expected": SCHEMA_VERSION, "needs_migration": False,
                   "counts": {"products": 1, "versions": 3, "audit_rows": 5}, "check": "quick"}
    assert sha(db) == before                                           # strictly read-only


def test_check_full_runs_the_slow_check(capsys, db):
    assert run(capsys, "check", "--db", db, "--full")[1]["check"] == "full"


def test_check_finds_a_rewritten_history_and_exits_3(capsys, db):
    tamper_with_history(db)
    code, out, _ = run(capsys, "check", "--db", db)
    assert code == EXIT_PROBLEM and out["ok"] is False and out["problems"] == [
        "the protection decision_versions_no_update is missing, so history could be edited without trace",
        "hash chain broken: product 1 at version 1"]      # the dropped trigger is itself found now


def test_check_never_migrates_or_creates_anything_it_only_reports(capsys, db, tmp_path):
    make_legacy(db)
    before = sha(db)
    code, out, _ = run(capsys, "check", "--db", db)
    assert code == EXIT_OK and out["needs_migration"] is True and out["schema_version_found"] == 0
    assert sha(db) == before and not (tmp_path / "backups").exists()
    code, out, err = run(capsys, "check", "--db", tmp_path / "ghost.db")
    assert code == EXIT_FAILED and "does not exist" in err["error"] and not (tmp_path / "ghost.db").exists()


def test_check_flags_a_newer_schema_and_an_interrupted_migration(capsys, db):
    raw = sqlite3.connect(db)
    raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    raw.execute("CREATE TABLE audit_log_new(id INTEGER)")
    raw.commit(); raw.close()
    code, out, _ = run(capsys, "check", "--db", db)
    assert code == EXIT_PROBLEM
    assert "the schema is newer than this application supports" in out["problems"]
    assert any("interrupted migration" in p for p in out["problems"])


def test_check_and_backup_on_a_database_that_crashed_explain_it_and_change_nothing(capsys, tmp_path, backups):
    path = make_crash_image(tmp_path / "crashed")
    before = (sha(path), sha(path + "-journal"))
    code, out, err = run(capsys, "check", "--db", path)
    assert code == EXIT_FAILED and out is None and "unrecovered journal" in err["error"] and "Start the service" in err["error"]
    code, out, err = run(capsys, "backup", "--db", path, "--out", backups)
    assert code == EXIT_FAILED and "unrecovered journal" in err["error"]
    assert (sha(path), sha(path + "-journal")) == before                           # read-only tools do not recover or alter it
    assert not Path(backups).exists() or not list(Path(backups).glob("*.db"))


def test_migrate_recovers_a_crashed_database_first(capsys, tmp_path, backups):
    path = make_crash_image(tmp_path / "crashed")
    code, out, _ = run(capsys, "migrate", "--db", path, "--out", backups)
    assert code == EXIT_OK and out["recovery"]["crash_image"] and out["counts"]["products"] == 1


def test_check_on_a_file_that_is_not_a_database_is_a_clean_failure(capsys, tmp_path):
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"not sqlite " * 100)
    code, out, err = run(capsys, "check", "--db", junk)
    assert code == EXIT_FAILED and out is None and err["ok"] is False


# ======================= migrate =======================
def test_migrate_backs_up_first_then_brings_the_database_up_to_date(capsys, db, backups):
    make_legacy(db)
    code, out, _ = run(capsys, "migrate", "--db", db, "--out", backups)
    assert code == EXIT_OK and out["ok"] is True and out["state"] == "migrated" and out["found_version"] == 0
    assert Path(out["pre_migration_backup"]).is_file() and out["integrity"] == "ok"
    assert run(capsys, "check", "--db", db)[1]["needs_migration"] is False


def test_migrate_on_a_current_database_is_a_harmless_no_op(capsys, db, backups):
    code, out, _ = run(capsys, "migrate", "--db", db, "--out", backups)
    assert code == EXIT_OK and out["state"] == "current" and out["pre_migration_backup"] is None


def test_migrate_will_not_touch_a_missing_or_tampered_database(capsys, db, backups, tmp_path):
    code, out, err = run(capsys, "migrate", "--db", tmp_path / "none.db", "--out", backups)
    assert code == EXIT_FAILED and "nothing to migrate" in err["error"] and not (tmp_path / "none.db").exists()
    tamper_with_history(db)
    before = sha(db)
    code, out, err = run(capsys, "migrate", "--db", db, "--out", backups)
    assert code == EXIT_FAILED and "hash chain broken" in err["error"] and sha(db) == before


# ======================= usage, defaults and hygiene =======================
@pytest.mark.parametrize("argv", [[], ["explode"], ["backup", "--keep", "many"], ["restore"], ["verify-backup"],
                                  ["check", "--no-such-flag"]])
def test_bad_usage_exits_2(argv, capsys):
    with pytest.raises(SystemExit) as exc:
        cli.main(argv)
    assert exc.value.code == EXIT_USAGE
    capsys.readouterr()


def test_the_defaults_come_from_the_environment(capsys, db, tmp_path, monkeypatch):
    monkeypatch.setattr(cli.config, "DB_PATH", db)
    monkeypatch.setenv("HERMES_BACKUP_DIR", str(tmp_path / "env-backups"))
    code, out, _ = run(capsys, "backup")
    assert code == EXIT_OK and Path(out["path"]).parent == tmp_path / "env-backups"
    assert run(capsys, "check")[1]["database"] == "hermes.db"


def test_the_backup_directory_defaults_to_backups_in_the_current_directory(monkeypatch):
    monkeypatch.delenv("HERMES_BACKUP_DIR", raising=False)
    assert cli._default_backups() == "backups"


def test_no_command_ever_prints_an_api_key(capsys, db, backups, tmp_path, monkeypatch):
    secret = "hpk_" + "A" * 43
    monkeypatch.setenv("HERMES_API_KEYS", json.dumps([{"id": "x", "actor": "X", "role": "admin", "key": secret}]))
    monkeypatch.setenv("HERMES_API_KEYS_FILE", str(tmp_path / "keys.json"))
    texts = []
    made = run(capsys, "backup", "--db", db, "--out", backups)
    texts.append(json.dumps(made))
    for argv in (["list-backups", "--out", backups], ["verify-backup", made[1]["path"]], ["check", "--db", db],
                 ["migrate", "--db", db, "--out", backups], ["check", "--db", tmp_path / "ghost.db"]):
        texts.append(json.dumps(run(capsys, *argv)))
    assert not any("hpk_" in t for t in texts)


def test_output_is_always_exactly_one_json_document(capsys, db, backups):
    cli.main(["backup", "--db", db, "--out", backups])
    out = capsys.readouterr().out
    assert json.loads(out) and out.count("\n{") == 0 and out.endswith("\n")        # json.loads would fail on two documents


# ======================= serve =======================
@pytest.fixture
def serve_spy(monkeypatch):
    import uvicorn
    calls = {}
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: calls.update(args=a, kwargs=k))
    configured = {}

    class Handle:
        def restore(self):
            pass

    def fake_configure(level, fmt, **kw):
        configured.update(level=level, fmt=fmt, **kw)
        return Handle()
    monkeypatch.setattr(logs_module, "configure_logging", fake_configure)
    return calls, configured


def test_serve_starts_the_app_with_production_defaults(capsys, serve_spy, monkeypatch):
    monkeypatch.delenv("HERMES_SHUTDOWN_GRACE_SECONDS", raising=False)
    monkeypatch.setenv("HERMES_ENV", "development")
    calls, configured = serve_spy
    assert cli.main(["serve"]) == EXIT_OK
    assert calls["args"] == ("app.api:app",)
    kw = calls["kwargs"]
    assert (kw["host"], kw["port"]) == ("127.0.0.1", 8000)                  # loopback unless you say otherwise
    assert kw["log_config"] is None and kw["access_log"] is False           # our JSON access log replaces uvicorn's
    assert kw["lifespan"] == "on" and kw["server_header"] is False          # start-up checks must run; no version banner
    assert kw["timeout_graceful_shutdown"] == 20
    assert configured["level"] == "INFO" and configured["fmt"] == "json"
    assert configured["loggers"] == ("hermes", "uvicorn", "uvicorn.error")


def test_serve_host_and_port_are_explicit_and_the_grace_period_follows_the_setting(capsys, serve_spy, monkeypatch):
    monkeypatch.setenv("HERMES_ENV", "development")
    monkeypatch.setenv("HERMES_SHUTDOWN_GRACE_SECONDS", "45")
    calls, _ = serve_spy
    cli.main(["serve", "--host", "0.0.0.0", "--port", "9001"])
    assert (calls["kwargs"]["host"], calls["kwargs"]["port"], calls["kwargs"]["timeout_graceful_shutdown"]) == ("0.0.0.0", 9001, 45)
    monkeypatch.setenv("HERMES_SHUTDOWN_GRACE_SECONDS", "0")
    cli.main(["serve"])
    assert calls["kwargs"]["timeout_graceful_shutdown"] == 1               # uvicorn needs at least 1: never "wait forever"


def test_serve_refuses_an_unsafe_configuration_before_starting_anything(capsys, serve_spy, monkeypatch):
    monkeypatch.setenv("HERMES_ENV", "production")
    monkeypatch.setenv("HERMES_AUTH_MODE", "disabled")
    calls, configured = serve_spy
    code = cli.main(["serve"])
    err = json.loads(capsys.readouterr().err)
    assert code == EXIT_FAILED and "HERMES_AUTH_MODE=disabled" in err["error"] and calls == {} and configured == {}
