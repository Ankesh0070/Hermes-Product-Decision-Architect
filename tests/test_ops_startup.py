"""Start-up checks and fail-closed behaviour: a database that is wrong must stop the service, not be served from."""
import hashlib
import sqlite3
from pathlib import Path

import pytest

from app.api import create_app
from app.db import SCHEMA_VERSION, SchemaTooNew, connect, verify_chain
from app.hardening.settings import ConfigError, Settings
from app.operations import startup as st
from app.operations.backup import verify_backup
from app.operations.startup import StartupError, inspect_database, run_startup_checks
from fastapi.testclient import TestClient
from ops_support import LogCapture, OpsEnv, hermes_logger_state, make_crash_image, make_database, tamper_with_history

NEW_INDEXES = ("idx_audit_event", "idx_audit_actor", "idx_audit_entity")


def sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def settings_for(db, tmp_path, **kw) -> Settings:
    return Settings(env="test", db_path=str(db), backup_dir=str(tmp_path / "backups"), **kw)


def user_version(path) -> int:
    conn = sqlite3.connect(str(path))
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


def index_names(path) -> set:
    conn = sqlite3.connect(str(path))
    try:
        return {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='index'")}
    finally:
        conn.close()


def make_legacy(path) -> None:
    """What a database made by the previous release looks like: no version stamp and none of the audit-query indexes."""
    conn = sqlite3.connect(str(path))
    for name in NEW_INDEXES:
        conn.execute(f"DROP INDEX IF EXISTS {name}")
    conn.execute("PRAGMA user_version = 0")
    conn.commit()
    conn.close()


@pytest.fixture
def db(tmp_path):
    return make_database(tmp_path / "live" / "x", versions=3)


# ======================= the happy paths =======================
def test_a_brand_new_database_is_created_and_stamped(tmp_path):
    path = tmp_path / "fresh.db"
    report = run_startup_checks(settings_for(path, tmp_path))
    assert report["state"] == "fresh" and report["integrity"] == "ok" and report["pre_migration_backup"] is None
    assert report["counts"] == {"products": 0, "versions": 0, "audit_rows": 0}
    assert user_version(path) == SCHEMA_VERSION and set(NEW_INDEXES) <= index_names(path)


def test_a_current_database_starts_and_is_reported_with_its_counts(db, tmp_path):
    before = sha(db)
    report = run_startup_checks(settings_for(db, tmp_path))
    assert report["state"] == "current" and report["integrity"] == "ok" and report["found_version"] == SCHEMA_VERSION
    assert report["counts"] == {"products": 1, "versions": 3, "audit_rows": 5} and report["problems"] == []
    assert not (tmp_path / "backups").exists()                         # nothing to migrate: no backup noise
    assert sha(db) == before                                           # and starting up does not touch the data


def test_an_in_memory_database_is_fine_and_skips_the_file_checks(tmp_path):
    report = run_startup_checks(Settings(env="test", db_path=":memory:", backup_dir=str(tmp_path / "b")))
    assert report["database"] == "memory" and report["integrity"] == "ok"


def test_inspect_database_reads_without_creating_or_changing_anything(db, tmp_path):
    before = sha(db)
    info = inspect_database(db)
    assert info["exists"] and info["user_version"] == SCHEMA_VERSION and {"products", "decision_versions"} <= info["tables"]
    assert inspect_database(str(tmp_path / "nothing.db")) == {"exists": False, "tables": set(), "user_version": 0}
    assert not (tmp_path / "nothing.db").exists() and sha(db) == before


# ======================= it refuses (fail closed) =======================
def test_a_database_from_a_newer_version_is_refused_and_left_untouched(db, tmp_path):
    raw = sqlite3.connect(db); raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}"); raw.commit(); raw.close()
    before = sha(db)
    with pytest.raises(StartupError, match=rf"schema is version {SCHEMA_VERSION + 1}.*supports up to {SCHEMA_VERSION}"):
        run_startup_checks(settings_for(db, tmp_path))
    assert sha(db) == before and not (tmp_path / "backups").exists()


def test_connect_itself_refuses_a_newer_schema_so_no_code_path_can_write_into_it(db):
    raw = sqlite3.connect(db); raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 3}"); raw.commit(); raw.close()
    before = sha(db)
    with pytest.raises(SchemaTooNew) as exc:
        connect(db)
    assert exc.value.found == SCHEMA_VERSION + 3 and "upgrade the application" in str(exc.value)
    assert sha(db) == before


@pytest.mark.parametrize("leftover", ["audit_log_old", "audit_log_new"])
def test_an_interrupted_migration_is_refused(db, tmp_path, leftover):
    raw = sqlite3.connect(db); raw.execute(f"CREATE TABLE {leftover}(id INTEGER)"); raw.commit(); raw.close()
    with pytest.raises(StartupError, match="previous migration was interrupted"):
        run_startup_checks(settings_for(db, tmp_path))


def test_a_file_that_is_not_a_database_is_refused_and_not_overwritten(tmp_path):
    path = tmp_path / "hermes.db"
    path.write_bytes(b"this is definitely not sqlite " * 50)
    before = sha(path)
    with pytest.raises(StartupError, match="cannot be read as SQLite"):
        run_startup_checks(settings_for(path, tmp_path))
    assert sha(path) == before


def test_a_truncated_database_is_refused_in_enforce_mode(db, tmp_path):
    raw = Path(db).read_bytes()
    Path(db).write_bytes(raw[: len(raw) // 2])
    before = sha(db)
    with pytest.raises(StartupError):
        run_startup_checks(settings_for(db, tmp_path))
    assert sha(db) == before


def test_a_missing_or_unwritable_location_is_refused(tmp_path, monkeypatch):
    with pytest.raises(StartupError, match="directory .* does not exist"):
        run_startup_checks(settings_for(tmp_path / "no" / "such" / "hermes.db", tmp_path))
    monkeypatch.setattr(st.os, "access", lambda *a, **k: False)
    with pytest.raises(StartupError, match="not writable"):
        run_startup_checks(settings_for(tmp_path / "hermes.db", tmp_path))


# ======================= migration =======================
def test_a_database_from_the_previous_release_is_backed_up_then_migrated(db, tmp_path):
    make_legacy(db)
    assert user_version(db) == 0 and not set(NEW_INDEXES) & index_names(db)
    from test_ops_backup import snapshot
    before = snapshot(db)
    report = run_startup_checks(settings_for(db, tmp_path))
    assert report["state"] == "migrated" and report["found_version"] == 0 and report["integrity"] == "ok"
    backup = Path(report["pre_migration_backup"])
    assert backup.is_file() and backup.parent == tmp_path / "backups"
    assert verify_backup(str(backup))["ok"] is True                    # the way back is itself verified
    assert snapshot(backup) == before                                  # and holds the data as it was BEFORE the migration
    assert user_version(db) == SCHEMA_VERSION and set(NEW_INDEXES) <= index_names(db)
    assert snapshot(db) == before                                      # migration is additive: not one row changed
    assert verify_chain(connect(db), 1)["ok"] is True


def test_the_migration_is_idempotent_a_second_start_is_just_a_start(db, tmp_path):
    make_legacy(db)
    first = run_startup_checks(settings_for(db, tmp_path))
    second = run_startup_checks(settings_for(db, tmp_path))
    assert first["state"] == "migrated" and second["state"] == "current" and second["pre_migration_backup"] is None
    assert len(list((tmp_path / "backups").glob("*.db"))) == 1


def test_with_auto_migrate_off_an_old_database_is_refused_and_nothing_is_written(db, tmp_path):
    make_legacy(db)
    before = sha(db)
    with pytest.raises(StartupError, match="HERMES_AUTO_MIGRATE is false.*python -m app.operations migrate"):
        run_startup_checks(settings_for(db, tmp_path, auto_migrate=False))
    assert sha(db) == before and user_version(db) == 0 and not (tmp_path / "backups").exists()


def test_auto_migrate_off_does_not_block_a_current_database(db, tmp_path):
    assert run_startup_checks(settings_for(db, tmp_path, auto_migrate=False))["state"] == "current"


def test_if_the_safety_backup_cannot_be_written_the_migration_does_not_happen(db, tmp_path):
    make_legacy(db)
    blocker = tmp_path / "backups"
    blocker.write_text("a file where the backup directory should be")
    before = sha(db)
    with pytest.raises(StartupError, match="Refusing to migrate without a safety backup"):
        run_startup_checks(settings_for(db, tmp_path))
    assert sha(db) == before and user_version(db) == 0


def test_a_failing_migration_stops_the_start_and_points_at_the_backup(db, tmp_path, monkeypatch):
    make_legacy(db)

    def broken(path):
        raise sqlite3.OperationalError("disk I/O error")
    monkeypatch.setattr(st, "connect", broken)
    with pytest.raises(StartupError, match=r"Opening or migrating the database failed \(OperationalError\).*pre-migration backup is .*hermes-"):
        run_startup_checks(settings_for(db, tmp_path))
    assert len(list((tmp_path / "backups").glob("*.db"))) == 1         # the way back exists


def test_a_migration_that_does_not_reach_the_expected_version_is_refused(db, tmp_path, monkeypatch):
    make_legacy(db)
    monkeypatch.setattr(st, "connect", lambda path: sqlite3.connect(path))      # "migrates" nothing: version stays 0
    with pytest.raises(StartupError, match="not left at the expected schema version"):
        run_startup_checks(settings_for(db, tmp_path))


def test_the_connection_is_released_even_when_a_check_fails(db, tmp_path):
    tamper_with_history(db)
    with pytest.raises(StartupError):
        run_startup_checks(settings_for(db, tmp_path))
    Path(db).rename(Path(db).with_name("moved.db"))                    # Windows refuses this if a handle was leaked


# ======================= integrity checks: enforce / warn / off =======================
def test_enforce_refuses_a_database_whose_history_was_rewritten(db, tmp_path):
    tamper_with_history(db)
    with pytest.raises(StartupError) as exc:
        run_startup_checks(settings_for(db, tmp_path))
    text = str(exc.value)
    assert "hash chain broken: product 1 at version 1" in text and "restore the latest verified backup" in text
    assert "HERMES_STARTUP_CHECKS=warn" in text and "INCIDENT_RESPONSE" in text


def test_warn_starts_but_says_so_loudly_in_the_report_and_the_log(db, tmp_path):
    tamper_with_history(db)
    with LogCapture() as logs:
        report = run_startup_checks(settings_for(db, tmp_path, startup_checks="warn"))
    assert report["integrity"] == "degraded" and report["problems"] == [
        "the protection decision_versions_no_update is missing, so history could be edited without trace",
        "hash chain broken: product 1 at version 1"]      # the dropped trigger is itself found now
    entry = logs.records(event="startup_integrity_degraded")[0]
    assert entry["level"] == "ERROR" and entry["problems"] == report["problems"]


def test_off_skips_the_integrity_checks_and_says_it_skipped_them(db, tmp_path):
    tamper_with_history(db)
    report = run_startup_checks(settings_for(db, tmp_path, startup_checks="off"))
    assert report["integrity"] == "skipped" and report["problems"] == [] and report["counts"] == {}


def test_off_does_not_switch_off_the_checks_that_protect_against_the_wrong_schema(db, tmp_path):
    raw = sqlite3.connect(db); raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}"); raw.commit(); raw.close()
    with pytest.raises(StartupError):
        run_startup_checks(settings_for(db, tmp_path, startup_checks="off"))


def test_the_integrity_check_is_read_only(db, tmp_path):
    before = sha(db)
    run_startup_checks(settings_for(db, tmp_path))
    assert sha(db) == before


def test_refusing_to_start_leaves_the_tampered_file_byte_for_byte_as_it_was(db, tmp_path):
    """Regression: db.connect() re-creates a dropped immutability trigger, which used to happen BEFORE the integrity
    check, so a refusal still changed the very file an investigator needs to preserve."""
    tamper_with_history(db)
    before = sha(db)
    with pytest.raises(StartupError, match="hash chain broken"):
        run_startup_checks(settings_for(db, tmp_path))
    assert sha(db) == before


def test_a_database_that_needs_migrating_AND_fails_its_checks_is_not_migrated(db, tmp_path):
    make_legacy(db)
    tamper_with_history(db)
    before = sha(db)
    with pytest.raises(StartupError, match="hash chain broken"):
        run_startup_checks(settings_for(db, tmp_path))
    assert sha(db) == before and user_version(db) == 0                  # still the old version: nothing was migrated


# ======================= restarting after a crash =======================
def test_a_restart_after_a_crash_recovers_instead_of_refusing_and_keeps_the_crash_image(tmp_path):
    """Regression: a database with a hot journal cannot be opened read-only, so start-up used to refuse it with the
    advice to restore a backup, which would have thrown away committed data."""
    path = make_crash_image(tmp_path / "crashed")
    assert Path(path + "-journal").is_file()
    with pytest.raises(sqlite3.OperationalError, match="readonly"):                  # the premise: read-only cannot open it
        c = sqlite3.connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
        try:
            c.execute("SELECT COUNT(*) FROM products").fetchone()
        finally:
            c.close()
    report = run_startup_checks(settings_for(path, tmp_path))
    assert report["state"] == "current" and report["integrity"] == "ok"
    assert report["counts"]["products"] == 1                                         # the committed row; the half-written ones are gone
    image = Path(report["recovery"]["crash_image"])
    assert (image / "hermes.db").is_file() and (image / "hermes.db-journal").stat().st_size > 0
    assert not Path(path + "-journal").exists()                                      # SQLite finished the rollback


def test_recovery_is_logged_as_a_warning_with_the_crash_image_location(tmp_path):
    path = make_crash_image(tmp_path / "crashed")
    with LogCapture() as logs:
        run_startup_checks(settings_for(path, tmp_path))
    entry = logs.records(event="journal_recovered")[0]
    assert entry["level"] == "WARNING" and entry["crash_image"]


def test_recovery_still_happens_if_the_crash_image_cannot_be_copied_but_says_so(tmp_path):
    path = make_crash_image(tmp_path / "crashed")
    (tmp_path / "backups").write_text("a file where the crash-image folder should go")
    with LogCapture() as logs:
        report = run_startup_checks(settings_for(path, tmp_path))
    assert report["recovery"] == {"crash_image": None} and report["counts"]["products"] == 1
    assert logs.records(event="crash_image_not_saved")[0]["level"] == "WARNING"


def test_an_empty_leftover_journal_is_not_a_crash(db, tmp_path):
    Path(db + "-journal").write_bytes(b"")
    assert run_startup_checks(settings_for(db, tmp_path))["recovery"] is None


def test_a_normal_start_has_no_recovery_and_no_crash_image(db, tmp_path):
    assert run_startup_checks(settings_for(db, tmp_path))["recovery"] is None
    assert not (tmp_path / "backups").exists()


def test_the_read_only_inspection_says_what_is_wrong_instead_of_calling_it_corruption(tmp_path):
    path = make_crash_image(tmp_path / "crashed")
    with pytest.raises(StartupError, match="unrecovered journal from a crash"):
        inspect_database(path)
    assert Path(path + "-journal").is_file()                                          # and looking did not change anything


# ======================= through the application's lifespan =======================
def test_the_server_does_not_start_on_a_newer_database(tmp_path):
    env = OpsEnv(tmp_path / "svc")
    raw = sqlite3.connect(env.db_file); raw.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}"); raw.commit(); raw.close()
    state = hermes_logger_state()
    with pytest.raises(StartupError):
        with env.client:
            pass
    assert env.app.state.lifecycle.state == "stopped"                  # it never became ready
    assert hermes_logger_state() == state                              # and left logging as it found it


def test_the_server_does_not_start_on_a_tampered_database_but_does_in_warn_mode(tmp_path):
    refused = OpsEnv(tmp_path / "enforce")
    refused.make_product()
    tamper_with_history(refused.db_file)
    with pytest.raises(StartupError, match="hash chain broken"):
        with refused.client:
            pass

    allowed = OpsEnv(tmp_path / "warn", startup_checks="warn")
    allowed.make_product()
    tamper_with_history(allowed.db_file)
    with allowed.client:
        assert allowed.app.state.lifecycle.state == "ready"
        body = allowed.client.get("/health/ready").json()
        assert body["status"] == "ready" and body["integrity"] == "degraded"


def test_a_failed_start_is_never_reported_ready_and_the_probe_says_not_ready(tmp_path):
    env = OpsEnv(tmp_path / "svc")
    env.make_product()
    tamper_with_history(env.db_file)                                   # there must be a decision to rewrite
    with pytest.raises(StartupError):
        with env.client:
            pass
    ready = env.client.get("/health/ready")                           # whatever answers after a failed start must say no
    assert ready.status_code == 503


def test_the_lifespan_applies_the_same_checks_to_a_legacy_database(tmp_path):
    home = tmp_path / "legacy"
    path = make_database(home / "x", versions=2)
    make_legacy(path)
    env_settings = Settings(env="test", auth_mode="enforced", db_path=path, ops_db_path=path,
                            api_keys_json=OpsEnv(tmp_path / "keys").settings.api_keys_json, backup_dir=str(home / "backups"))
    app = create_app(env_settings)
    with TestClient(app):
        report = app.state.get_startup_report()
        assert report["state"] == "migrated" and Path(report["pre_migration_backup"]).is_file()
    assert user_version(path) == SCHEMA_VERSION


# ======================= connect() =======================
def test_connect_stamps_a_new_database_and_is_idempotent(tmp_path):
    path = tmp_path / "x.db"
    connect(str(path)).close()
    assert user_version(path) == SCHEMA_VERSION
    first = index_names(path)
    connect(str(path)).close()
    assert user_version(path) == SCHEMA_VERSION and index_names(path) == first and set(NEW_INDEXES) <= first


def test_connect_adds_the_new_indexes_to_an_old_database_without_touching_rows(db):
    from test_ops_backup import snapshot
    make_legacy(db)
    before = snapshot(db)
    connect(db).close()
    assert set(NEW_INDEXES) <= index_names(db) and user_version(db) == SCHEMA_VERSION and snapshot(db) == before


# ======================= configuration of all of the above =======================
def test_defaults_are_the_safe_ones():
    s = Settings.from_env({})
    assert (s.log_format, s.log_level, s.startup_checks, s.auto_migrate, s.shutdown_grace_seconds, s.backup_dir, s.db_path) == \
           ("json", "INFO", "enforce", True, 20, "backups", "hermes.db")


def test_every_operations_variable_is_read_from_the_environment():
    s = Settings.from_env({"HERMES_ENV": "development", "HERMES_DB_PATH": "/data/h.db", "HERMES_LOG_FORMAT": "TEXT",
                           "HERMES_LOG_LEVEL": "debug", "HERMES_STARTUP_CHECKS": "Warn", "HERMES_AUTO_MIGRATE": "false",
                           "HERMES_SHUTDOWN_GRACE_SECONDS": "45", "HERMES_BACKUP_DIR": " /data/backups "}).validate()
    assert (s.db_path, s.ops_db_path, s.log_format, s.log_level, s.startup_checks, s.auto_migrate,
            s.shutdown_grace_seconds, s.backup_dir) == ("/data/h.db", "/data/h.db", "text", "DEBUG", "warn", False, 45, "/data/backups")


@pytest.mark.parametrize("name, value", [
    ("HERMES_LOG_FORMAT", "xml"), ("HERMES_LOG_LEVEL", "LOUD"), ("HERMES_STARTUP_CHECKS", "sometimes"),
    ("HERMES_STARTUP_CHECKS", "disabled"), ("HERMES_SHUTDOWN_GRACE_SECONDS", "301"), ("HERMES_SHUTDOWN_GRACE_SECONDS", "-1"),
    ("HERMES_SHUTDOWN_GRACE_SECONDS", "soon"), ("HERMES_AUTO_MIGRATE", "maybe"),
])
def test_a_malformed_operations_setting_stops_the_start_with_a_clear_message(name, value):
    with pytest.raises(ConfigError, match=name):
        Settings.from_env({"HERMES_ENV": "development", name: value}).validate()


def test_the_safe_settings_are_also_what_production_gets_without_any_of_them_set():
    s = Settings.from_env({"HERMES_API_KEYS": "[]"}).validate()
    assert s.env == "production" and s.startup_checks == "enforce" and s.auto_migrate is True
