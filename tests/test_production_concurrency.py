"""Concurrent requests must never corrupt, lose or duplicate a decision.

Every endpoint is a plain `def`, so the server runs them on a thread pool, and the decision database is ONE shared
SQLite connection. Before this milestone nothing serialised that: sixteen simultaneous approvals of one proposal
produced InterfaceError / SystemError / TypeError, several callers were told "approved" for a proposal that was approved
once (or never recorded). These tests drive the REAL dependency chain (no `get_conn` override), against a real file.
"""
import copy
import json
import threading
import time

import pytest
from fastapi.testclient import TestClient

from app.api import create_app, get_proposer
from app.db import connect, verify_chain  # noqa: F401
from app.hardening.auth import generate_key, hash_key
from app.hardening.settings import Settings
from conftest import DECISION, EVIDENCE, fake_proposer

APPROVER = "Approver One"
WORKERS = 16


class Live:
    """An app on a real database file, with auth enforced and no dependency override except the AI proposer."""

    def __init__(self, tmp_path, proposer=None, **settings_over):
        self.keys = {role: generate_key() for role in ("analyst", "approver", "viewer", "auditor")}
        entries = [{"id": f"{r}-1", "actor": APPROVER if r == "approver" else f"{r.title()} One", "role": r,
                    "sha256": hash_key(k)} for r, k in self.keys.items()]
        settings = dict(env="test", auth_mode="enforced", api_keys_json=json.dumps(entries),
                        db_path=str(tmp_path / "hermes.db"), ops_db_path=str(tmp_path / "ops.db"),
                        backup_dir=str(tmp_path / "backups"), rate_limit_per_minute=0,
                        rate_limit_writes_per_minute=0, auth_fail_limit_per_minute=0, probe_limit_per_minute=0)
        settings.update(settings_over)
        self.settings = Settings(**settings)
        self.db_path = settings["db_path"]
        self.app = create_app(self.settings)
        self.app.dependency_overrides[get_proposer] = lambda: proposer or fake_proposer(action="REVERSE")
        self.client = TestClient(self.app, raise_server_exceptions=False)

    def call(self, method, path, role, body=None):
        return self.client.request(method, path, headers={"Authorization": f"Bearer {self.keys[role]}"}, json=body)

    def ok(self, method, path, role, body=None):
        r = self.call(method, path, role, body)
        assert r.status_code < 300, f"{method} {path}: {r.status_code} {r.text}"
        return r.json()

    def make_proposal(self, name="Pricing"):
        pid = self.ok("POST", "/products", "approver", {"name": name, "approved_by": APPROVER, "decision": copy.deepcopy(DECISION)})["product_id"]
        ev = self.ok("POST", f"/products/{pid}/evidence", "analyst", copy.deepcopy(EVIDENCE))["evidence_id"]
        analysis = self.ok("POST", f"/evidence/{ev}/analyze", "analyst")
        proposal = self.ok("POST", f"/analyses/{analysis['id']}/propose", "analyst")
        return pid, proposal


@pytest.fixture
def live(tmp_path):
    env = Live(tmp_path)
    with env.client:
        yield env
    env.app.state.ops.close()


def race(count, work):
    """Run `work(i)` on `count` threads released at the same instant; return the results in thread order."""
    barrier, results = threading.Barrier(count), [None] * count

    def run(i):
        barrier.wait()
        try:
            results[i] = work(i)
        except Exception as exc:                                    # noqa: BLE001 - a crash is a result to assert on
            results[i] = exc
    threads = [threading.Thread(target=run, args=(i,)) for i in range(count)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert not any(t.is_alive() for t in threads), "a request hung"
    return results


def test_many_callers_approving_one_proposal_produce_exactly_one_decision(live):
    pid, proposal = live.make_proposal()
    body = {"approver": APPROVER, "confirm": f"APPROVE v{proposal['base_version'] + 1}"}
    responses = race(WORKERS, lambda i: live.call("POST", f"/proposals/{proposal['id']}/approve", "approver", body))
    crashed = [r for r in responses if isinstance(r, Exception)]
    assert crashed == []
    statuses = sorted(r.status_code for r in responses)
    assert statuses == [200] + [409] * (WORKERS - 1), statuses        # one winner; every other caller is told, cleanly
    assert {r.json()["error"]["code"] for r in responses if r.status_code == 409} <= {"ALREADY_DECIDED", "STALE_VERSION", "CONFLICT"}
    history = live.ok("GET", f"/products/{pid}/decisions", "viewer")
    assert [v["version"] for v in history["versions"]] == [1, 2] and history["chain"]["ok"] is True


def test_concurrent_reads_and_writes_never_fail(live):
    pid, _ = live.make_proposal()

    def work(i):
        if i % 2:
            return live.call("GET", "/products", "viewer")
        return live.call("POST", f"/products/{pid}/evidence", "analyst", copy.deepcopy(EVIDENCE))
    responses = race(WORKERS, work)
    assert [r for r in responses if isinstance(r, Exception)] == []
    assert sorted({r.status_code for r in responses}) == [200], [r.text for r in responses if r.status_code != 200]


def test_the_database_lock_is_released_after_every_request_even_a_failed_one(live):
    assert live.call("GET", "/proposals/999999", "viewer").status_code == 404      # an endpoint that raises
    assert live.call("POST", "/products", "approver", {"name": ""}).status_code == 422   # a request refused before it ran
    lock = live.app.state.database.lock
    assert lock.acquire(blocking=False), "a finished request left the database lock held"
    lock.release()


def test_a_request_that_cannot_get_the_database_in_time_answers_503_not_a_hang(tmp_path):
    env = Live(tmp_path, db_busy_timeout_ms=200)
    with env.client:
        lock = env.app.state.database.lock
        lock.acquire()                                                # something else is using the database
        try:
            started = time.monotonic()
            r = env.call("GET", "/products", "viewer")
            waited = time.monotonic() - started
        finally:
            lock.release()
        assert r.status_code == 503 and r.json()["error"]["code"] == "SERVICE_UNAVAILABLE"
        assert r.headers["retry-after"] and "request_id" in r.json()["error"]
        assert waited < 5, "the wait must be bounded by HERMES_DB_BUSY_TIMEOUT_MS"
        assert env.call("GET", "/products", "viewer").status_code == 200   # and it recovers on its own
    env.app.state.ops.close()


def test_a_slow_ai_call_does_not_hold_the_database_for_everyone_else(tmp_path):
    entered, release = threading.Event(), threading.Event()

    def slow_proposer(context):
        entered.set()
        assert release.wait(timeout=30), "the test never released the AI call"
        return fake_proposer(action="REVERSE")(context)

    env = Live(tmp_path, proposer=slow_proposer, db_busy_timeout_ms=1000)
    with env.client:
        pid = env.ok("POST", "/products", "approver", {"name": "P", "approved_by": APPROVER, "decision": copy.deepcopy(DECISION)})["product_id"]
        ev = env.ok("POST", f"/products/{pid}/evidence", "analyst", copy.deepcopy(EVIDENCE))["evidence_id"]
        analysis = env.ok("POST", f"/evidence/{ev}/analyze", "analyst")
        result = {}
        worker = threading.Thread(target=lambda: result.update(r=env.call("POST", f"/analyses/{analysis['id']}/propose", "analyst")))
        worker.start()
        try:
            assert entered.wait(timeout=30), "the proposer was never called"
            others = env.call("GET", "/products", "viewer")           # while the AI call is in flight
            assert others.status_code == 200, others.text
        finally:
            release.set()
            worker.join(timeout=30)
        assert result["r"].status_code == 200, result["r"].text      # the slow request itself still completes and is stored
        assert env.ok("GET", f"/proposals/{result['r'].json()['id']}", "viewer")["status"] == "PENDING"
    env.app.state.ops.close()


def test_the_decision_database_is_opened_with_a_bounded_busy_timeout_and_full_durability(tmp_path):
    conn = connect(str(tmp_path / "x.db"), busy_timeout_ms=1234)
    try:
        assert conn.execute("PRAGMA busy_timeout").fetchone()[0] == 1234
        assert conn.execute("PRAGMA synchronous").fetchone()[0] == 2            # FULL: an approval is on disk when it is answered
        assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    finally:
        conn.close()
