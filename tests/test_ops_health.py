"""/health/live and /health/ready: what they check, what they refuse to say, and that they are cheap and quiet."""
import json
import sqlite3

import pytest

from app.operations import lifecycle as lc
from app.operations.database import Database
from ops_support import LogCapture, OpsEnv
from hardening_support import Env


@pytest.fixture
def env(tmp_path):
    return OpsEnv(tmp_path)


# ======================= liveness =======================
def test_live_is_public_and_answers_without_a_key(env):
    r = env.get("/health/live")
    assert r.status_code == 200 and r.json() == {"status": "alive"}
    assert r.headers["X-Request-ID"].startswith("req_")                  # still a normal request: it gets an id


def test_live_checks_nothing_else_so_a_dead_database_never_restarts_the_process(env):
    env.app.state.database.ping = lambda *a, **k: (False, "unavailable")
    env.app.state.ops.ping = lambda: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O error"))
    assert env.get("/health/live").status_code == 200


def test_live_still_answers_while_draining(env):
    env.app.state.lifecycle.begin_drain("test")
    assert env.get("/health/live").status_code == 200


def test_the_old_health_endpoint_is_unchanged(env):
    r = env.get("/health")
    assert r.status_code == 200 and r.json() == {"ok": True}


# ======================= readiness =======================
def test_ready_is_503_until_start_up_has_finished(env):
    r = env.get("/health/ready")                           # no `with client:`, so the lifespan never ran
    assert r.status_code == 503 and r.json()["status"] == "starting"
    assert r.json()["checks"]["startup"] == "fail"
    assert r.headers["Retry-After"] == "5"


def test_ready_is_200_with_every_check_ok_once_started(env):
    with env.client:
        r = env.get("/health/ready")
    assert r.status_code == 200
    assert r.json() == {"status": "ready", "checks": {"startup": "ok", "lifecycle": "ok", "database": "ok",
                                                      "ops_store": "ok", "auth": "ok"}}


def test_ready_needs_no_credentials_and_is_not_a_security_event(env):
    with env.client:
        assert env.get("/health/ready").status_code == 200           # anonymous
        env.app.state.lifecycle.begin_drain("test")
        assert env.get("/health/ready").status_code == 503           # a failing probe is a report...
    assert env.ops.list_events() == []                               # ...not a security event


def test_ready_turns_503_when_the_database_cannot_be_read(env, monkeypatch):
    with env.client:
        monkeypatch.setattr(env.app.state.database, "ping", lambda *a, **k: (False, "unavailable"))
        env.app.state.readiness._cached = None
        r = env.get("/health/ready")
    assert r.status_code == 503 and r.json()["status"] == "not_ready"
    assert r.json()["checks"]["database"] == "fail" and r.json()["checks"]["lifecycle"] == "ok"


def test_ready_turns_503_when_the_operational_store_fails(env, monkeypatch):
    with env.client:
        def broken():
            raise sqlite3.OperationalError("disk I/O error at /secret/path/hermes.db")
        monkeypatch.setattr(env.app.state.ops, "ping", broken)
        env.app.state.readiness._cached = None
        r = env.get("/health/ready")
    assert r.status_code == 503 and r.json()["checks"]["ops_store"] == "fail"


def test_ready_database_check_notices_a_deleted_database_file(env):
    with env.client:
        env.conn.close()
        env.app.state.database.close()
        import os
        env.ops.close()
        os.remove(env.db_file)
        env.app.state.readiness._cached = None
        r = env.get("/health/ready")
    assert r.status_code == 503 and r.json()["checks"]["database"] == "fail"


def test_ready_notices_a_database_stamped_with_a_different_schema(env):
    with env.client:
        raw = sqlite3.connect(env.db_file)
        raw.execute("PRAGMA user_version = 99")
        raw.commit()
        raw.close()
        env.app.state.readiness._cached = None
        r = env.get("/health/ready")
    assert r.status_code == 503 and r.json()["checks"]["database"] == "fail"


def test_ready_is_503_when_auth_is_enforced_but_no_keys_are_configured():
    from fastapi.testclient import TestClient
    from app.api import create_app
    from app.hardening.settings import Settings
    app = create_app(Settings(env="test", auth_mode="enforced", db_path=":memory:", ops_db_path=":memory:"))
    r = TestClient(app).get("/health/ready")               # public: answers even though every other route would be a 503
    assert r.status_code == 503 and r.json()["checks"]["auth"] == "fail"


def test_the_public_body_never_contains_reasons_paths_or_exception_text(env, monkeypatch):
    with env.client:
        monkeypatch.setattr(env.app.state.ops, "ping",
                            lambda: (_ for _ in ()).throw(sqlite3.OperationalError(f"cannot open {env.db_file}")))
        env.app.state.readiness._cached = None
        r = env.get("/health/ready")
    body = r.text
    assert env.db_file not in body and "cannot open" not in body and "OperationalError" not in body
    assert set(json.loads(body)) <= {"status", "checks", "integrity"}


def test_readiness_is_cached_for_a_moment_so_the_public_probe_cannot_hammer_the_database(env, monkeypatch):
    calls = []
    real = env.app.state.database.ping
    monkeypatch.setattr(env.app.state.database, "ping", lambda *a, **k: (calls.append(1), real(*a, **k))[1])
    with env.client:
        for _ in range(20):
            assert env.get("/health/ready").status_code == 200
    assert len(calls) <= 2                                  # 20 probes, at most one real check per cache window


def test_ready_is_not_rate_limited_or_authenticated_even_when_limits_are_tight(tmp_path):
    env = OpsEnv(tmp_path, rate_limit_per_minute=1, rate_limit_writes_per_minute=1, auth_fail_limit_per_minute=1)
    with env.client:
        assert all(env.get("/health/ready").status_code == 200 for _ in range(10))
        assert all(env.get("/health/live").status_code == 200 for _ in range(10))


def test_ready_degraded_integrity_is_reported_but_does_not_fail_the_probe(tmp_path):
    env = OpsEnv(tmp_path)
    with env.client:
        report = env.app.state.get_startup_report()
        report["integrity"] = "degraded"                     # as when started with HERMES_STARTUP_CHECKS=warn
        r = env.get("/health/ready")
    assert r.status_code == 200 and r.json()["integrity"] == "degraded"


# ======================= draining =======================
def test_draining_flips_readiness_at_once_with_a_clear_status(env):
    with env.client:
        assert env.get("/health/ready").status_code == 200
        env.app.state.lifecycle.begin_drain("SIGTERM")
        r = env.get("/health/ready")
    assert r.status_code == 503 and r.json()["status"] == "draining"
    assert r.json()["checks"]["lifecycle"] == "fail"


def test_draining_readiness_skips_the_disk_checks(env, monkeypatch):
    with env.client:
        env.app.state.lifecycle.begin_drain("test")
        monkeypatch.setattr(env.app.state.database, "ping", lambda *a, **k: pytest.fail("must not touch the disk"))
        assert env.get("/health/ready").status_code == 503


def test_readiness_changes_are_logged_once_not_on_every_probe(env):
    with env.client, LogCapture() as logs:               # capture AFTER the lifespan has installed its own logging
        for _ in range(5):
            env.get("/health/ready")
        env.app.state.lifecycle.begin_drain("test")
        for _ in range(5):
            env.get("/health/ready")
    changes = logs.records(event="readiness_changed")
    assert [c["status"] for c in changes] == ["ready", "draining"]


def test_successful_probes_are_quiet_in_the_log_failures_are_not(env):
    with env.client, LogCapture(level="INFO") as logs:
        env.get("/health/live")
        env.get("/health/ready")
        assert [r for r in logs.access() if r["route"].startswith("/health")] == []        # DEBUG only
        env.app.state.lifecycle.begin_drain("test")
        env.get("/health/ready")
    failing = [r for r in logs.access() if r["route"] == "/health/ready"]
    assert len(failing) == 1 and failing[0]["level"] == "WARNING" and failing[0]["status_code"] == 503


# ======================= the Database handle =======================
def test_database_ping_reports_a_short_code_not_an_exception(tmp_path):
    db = Database(str(tmp_path / "missing.db"))
    ok, reason = db.ping()
    assert (ok, reason) == (False, "unavailable")


def test_database_ping_on_a_real_file_is_ok_and_does_not_use_the_shared_connection(tmp_path):
    env = OpsEnv(tmp_path)
    db = Database(env.db_file)
    assert db.ping() == (True, "ok") and db._conn is None                    # a separate read-only probe connection


def test_database_close_is_idempotent_and_reopens_on_demand(tmp_path):
    db = Database(str(tmp_path / "x.db"))
    first = db.connection()
    assert db.connection() is first
    db.close(); db.close()
    assert db.connection() is not first
    db.close()


def test_readiness_state_machine_values():
    life = lc.Lifecycle()
    assert life.state == lc.STARTING and not life.draining
    life.mark_ready()
    assert life.state == lc.READY
    assert life.begin_drain("a") is True and life.begin_drain("b") is False         # idempotent; first reason wins
    assert life.drain_reason == "a" and life.draining
    life.mark_ready()                                                                # cannot un-drain
    assert life.state == lc.DRAINING
    life.mark_stopped()
    assert life.state == lc.STOPPED and life.draining
