"""Security events and request correlation: what is recorded, what must never be, and how a request id ties it together."""
import json
import re
import sqlite3

import pytest

from app import audit, service
from app.db import connect, verify_chain
from app.hardening import context
from app.hardening.auth import generate_key
from hardening_support import ACTORS, BLOCK_EV, Env
from conftest import DECISION


@pytest.fixture
def env():
    return Env()


def only(env, **params):
    events = env.events(**params)
    assert len(events) == 1, events
    return events[0]


# ======================= each kind of denial leaves a record =======================
def test_failed_authentication_is_recorded_without_the_key(env):
    secret = generate_key()
    r = env.get("/products", headers={"Authorization": f"Bearer {secret}"})
    e = only(env, event_type="AUTH_FAILED")
    assert (e["error_code"], e["status"], e["method"], e["route"]) == ("AUTH_INVALID", 401, "GET", "/products")
    assert e["request_id"] == r.headers["X-Request-ID"] and e["principal_id"] is None and e["detail"] == {"reason": "unknown_key"}
    assert e["client_ip"] and e["created_at"]
    assert secret not in json.dumps(env.ops.list_events(limit=500))                    # not in any column, not even truncated
    assert secret[:12] not in json.dumps(env.ops.list_events(limit=500))


def test_missing_credentials_are_recorded_too(env):
    env.get("/products")
    e = only(env, event_type="AUTH_FAILED")
    assert e["error_code"] == "AUTH_REQUIRED" and e["detail"] == {"reason": "missing"}


def test_access_denied_records_who_wanted_what(env):
    r = env.post("/products", "viewer", json=env.product_body())
    e = only(env, event_type="ACCESS_DENIED")
    assert (e["principal_id"], e["role"], e["route"], e["status"]) == ("viewer-1", "viewer", "/products", 403)
    assert e["request_id"] == r.headers["X-Request-ID"] and e["detail"]["required_permission"] == "product:create"


def test_the_route_is_the_template_so_ids_do_not_fragment_the_log(env):
    env.get("/drafts/11/gate")
    env.get("/drafts/22/gate")
    env.post("/drafts/33/approve", "viewer", json={})
    routes = {e["route"] for e in env.events()}
    assert routes == {"/drafts/{draft_id}/gate", "/drafts/{draft_id}/approve"}


def test_spoofed_names_invalid_input_and_domain_refusals_are_recorded(env):
    pid = env.make_product()
    d = env.make_draft(pid)
    env.post(f"/drafts/{d}/approve", "approver", json={"approver": "Impostor", "confirm": "APPROVE v2"})
    env.post("/products", "approver", content=b"{bad", headers={"Content-Type": "application/json"})
    env.add_draft_evidence(d, **BLOCK_EV)
    env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(2, acknowledge_warnings=True))     # BLOCKED -> 409
    by_type = {e["event_type"]: e for e in env.events()}
    assert {"ACCESS_DENIED", "INPUT_REJECTED", "ACTION_REJECTED"} <= set(by_type)
    assert by_type["ACTION_REJECTED"]["error_code"] == "EVIDENCE_BLOCKED" and by_type["ACTION_REJECTED"]["status"] == 409
    assert by_type["INPUT_REJECTED"]["error_code"] == "VALIDATION_ERROR"
    assert by_type["ACCESS_DENIED"]["error_code"] == "ACTOR_MISMATCH" and by_type["ACCESS_DENIED"]["detail"] == {"field": "approver"}


def test_invalid_actions_name_the_actor_and_the_target_so_an_investigator_can_follow_them(env):
    d = env.make_draft(env.make_product())
    env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(99))
    e = only(env, event_type="ACTION_REJECTED")
    assert (e["principal_id"], e["role"], e["route"], e["error_code"]) == ("approver-1", "approver", "/drafts/{draft_id}/approve", "INVALID_APPROVAL")
    assert str(d) in e["path"]


def test_oversize_and_wrong_type_requests_are_recorded(env):
    env.post("/products", "approver", json={"pad": "x" * 300_000})
    env.client.post("/products", content=b"a=b", headers=env.headers("approver", **{"Content-Type": "text/plain"}))
    assert {e["error_code"] for e in env.events(event_type="INPUT_REJECTED")} == {"PAYLOAD_TOO_LARGE", "UNSUPPORTED_MEDIA_TYPE"}


def test_successes_and_plain_404_reads_are_not_security_events(env):
    pid = env.make_product()
    env.get("/products", "viewer")
    env.get("/products/999/decision", "viewer")                     # looking for a record that is not there: ordinary
    env.get(f"/products/{pid}/decision", "viewer")
    assert env.events() == []
    env.get("/nowhere", "viewer")                                   # a probe of a route that does not exist: also a GET 404
    assert env.events() == []
    assert env.post("/products/999/drafts", "analyst", json=env.draft_body()).status_code == 404
    assert only(env)["error_code"] == "NOT_FOUND"                   # but a failed WRITE is worth keeping


def test_one_event_per_request_never_two(env):
    env.post("/products", "viewer", json=env.product_body())
    env.get("/products")
    ids = [e["request_id"] for e in env.events()]
    assert len(ids) == len(set(ids)) == 2


# ======================= the records themselves cannot be altered =======================
def test_events_are_append_only(env):
    env.get("/products")
    db = env.ops._db()
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        db.execute("UPDATE security_events SET status=200")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        db.execute("DELETE FROM security_events")
    assert len(env.events()) == 1


def test_recording_failures_never_turn_a_denial_into_a_crash(env, caplog):
    env.ops.close()
    env.ops.path = "/nonexistent-dir/nope/ops.db"                   # the store can no longer be opened
    r = env.get("/products")
    assert r.status_code == 401 and r.json()["error"]["code"] == "AUTH_REQUIRED"
    assert "could not record security event" in caplog.text


# ======================= who may read them =======================
@pytest.mark.parametrize("role, status", [("viewer", 403), ("analyst", 403), ("approver", 403), ("auditor", 200), ("admin", 200)])
def test_only_auditors_and_admins_read_security_events(env, role, status):
    assert env.get("/security-events", role).status_code == status


def test_events_page_newest_first_and_continue_where_they_stopped(env):
    for _ in range(5):
        env.get("/products")
    page1 = env.get("/security-events", "auditor", params={"limit": 2}).json()
    assert [e["id"] for e in page1["events"]] == sorted((e["id"] for e in page1["events"]), reverse=True)
    page2 = env.get("/security-events", "auditor", params={"limit": 2, "before_id": page1["next_before_id"]}).json()
    seen = [e["id"] for e in page1["events"] + page2["events"]]
    assert len(seen) == len(set(seen)) == 4 and max(page2["events"][0]["id"], 0) < page1["events"][-1]["id"]
    last = env.get("/security-events", "auditor", params={"limit": 500, "before_id": 1}).json()
    assert last["events"] == [] and last["next_before_id"] is None


def test_reading_security_events_is_itself_not_noise(env):
    env.get("/security-events", "auditor")
    env.get("/security-events", "viewer")                            # denied
    assert [e["error_code"] for e in env.events()] == ["FORBIDDEN"]


# ======================= request ids =======================
def test_a_sane_client_request_id_is_kept_end_to_end(env):
    rid = "client-trace-12345"
    r = env.get("/products", headers={"X-Request-ID": rid})
    assert r.headers["X-Request-ID"] == rid and r.json()["error"]["request_id"] == rid
    assert only(env)["request_id"] == rid


@pytest.mark.parametrize("bad", ["short", "x" * 65, "has space in it", "semi;colon;id", "new\tline-id-1234", "<script>alert(1)</script>"])
def test_hostile_or_malformed_request_ids_are_replaced(env, bad):
    r = env.get("/health", headers={"X-Request-ID": bad})
    assert re.fullmatch(r"req_[0-9a-f]{24}", r.headers["X-Request-ID"])


def test_every_response_has_a_distinct_generated_id(env):
    ids = {env.get("/health").headers["X-Request-ID"] for _ in range(25)}
    assert len(ids) == 25


def test_request_id_sanitiser_unit():
    assert context.sanitize_request_id(None).startswith("req_") and context.sanitize_request_id("").startswith("req_")
    assert context.sanitize_request_id("abc-12345.XYZ_6") == "abc-12345.XYZ_6"
    assert context.sanitize_request_id("ab") != "ab"


def test_the_same_id_ties_the_response_the_audit_log_and_the_security_log_together(env):
    pid = env.make_product()
    d = env.make_draft(pid)
    ok = env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(2), headers={"X-Request-ID": "approve-req-0001"})
    assert ok.status_code == 200
    log = env.get(f"/products/{pid}/audit-log", "auditor").json()["events"]
    approved = [e for e in log if e["event_type"] == "DRAFT_APPROVED"][0]
    created = [e for e in log if e["event_type"] == "VERSION_CREATED"]
    assert approved["request_id"] == "approve-req-0001"
    assert {e["request_id"] for e in created} == {env.conn.execute("SELECT request_id FROM audit_request ORDER BY audit_id LIMIT 1").fetchone()[0],
                                                  "approve-req-0001"}                       # bootstrap and approval each have their own
    refused = env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(3), headers={"X-Request-ID": "approve-req-0002"})
    assert refused.status_code == 409
    assert only(env, event_type="ACTION_REJECTED")["request_id"] == "approve-req-0002"


def test_a_refused_approval_audit_row_also_carries_the_request_id(env):
    pid = env.make_product()
    d = env.make_draft(pid)
    env.add_draft_evidence(d, **BLOCK_EV)
    r = env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(2, acknowledge_warnings=True), headers={"X-Request-ID": "refuse-req-00001"})
    assert r.status_code == 409
    refused = env.get(f"/products/{pid}/audit-log", "auditor", params={"event_type": "APPROVAL_REFUSED"}).json()["events"]
    assert [e["request_id"] for e in refused] == ["refuse-req-00001"]
    assert env.get(f"/products/{pid}/audit-check", "auditor").json()["ok"] is True


def test_audit_events_written_outside_a_request_have_no_request_id():
    conn = connect(":memory:")
    pid = service.create_product_with_decision(conn, "Script", dict(DECISION), "Cron")["product_id"]
    assert [e["request_id"] for e in audit.list_log(conn, pid)] == [None]
    assert conn.execute("SELECT COUNT(*) FROM audit_request").fetchone()[0] == 0


def test_audit_request_ids_are_written_with_the_event_or_not_at_all(env):
    """A failed approval rolls its audit row back; the id table must not keep an orphan."""
    pid = env.make_product()
    d = env.make_draft(pid)
    before = env.conn.execute("SELECT COUNT(*) FROM audit_request").fetchone()[0]
    env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(42))                  # refused before any event
    assert env.conn.execute("SELECT COUNT(*) FROM audit_request").fetchone()[0] == before
    assert env.conn.execute("SELECT COUNT(*) FROM audit_request WHERE audit_id NOT IN (SELECT id FROM audit_log)").fetchone()[0] == 0


def test_the_audit_correlation_table_is_append_only_like_the_audit_log(env):
    env.make_product()
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        env.conn.execute("UPDATE audit_request SET request_id='forged'")
    with pytest.raises(sqlite3.DatabaseError, match="append-only"):
        env.conn.execute("DELETE FROM audit_request")


# ======================= old databases keep working =======================
def strip_hardening_objects(conn):
    """Turn a current database into the shape main wrote before this milestone (schema.sql diff is exactly these 4 objects + table)."""
    conn.executescript("""
        DROP TRIGGER audit_request_no_update; DROP TRIGGER audit_request_no_delete;
        DROP INDEX idx_audit_request; DROP TABLE audit_request;""")
    conn.commit()


def test_a_database_from_before_the_milestone_opens_chains_and_gains_correlation(tmp_path):
    path = str(tmp_path / "old.db")
    conn = connect(path)
    pid = service.create_product_with_decision(conn, "Legacy", dict(DECISION), "Boss")["product_id"]
    strip_hardening_objects(conn)
    conn.close()
    old = sqlite3.connect(path)
    assert old.execute("SELECT 1 FROM sqlite_master WHERE name='audit_request'").fetchone() is None
    old.close()

    migrated = connect(path)                                                     # opening it is the whole migration
    assert verify_chain(migrated, pid)["ok"] is True
    assert [(e["event_type"], e["request_id"]) for e in audit.list_log(migrated, pid)] == [("VERSION_CREATED", None)]
    token = context.activate(context.RequestContext(request_id="after-migration-1", method="POST", path="/x", client_ip="t"))
    try:
        audit.record(migrated, "DRAFT_REJECTED", pid, "Boss", "draft", 1)
    finally:
        context.deactivate(token)
    assert [e["request_id"] for e in audit.list_log(migrated, pid)] == [None, "after-migration-1"]
    migrated.commit()                                                            # audit.record leaves committing to its caller
    assert connect(path).execute("SELECT COUNT(*) FROM audit_request").fetchone()[0] == 1       # reopening is idempotent


def test_audit_log_columns_are_untouched_by_the_milestone():
    conn = connect(":memory:")
    cols = [r[1] for r in conn.execute("PRAGMA table_info(audit_log)")]
    assert cols == ["id", "created_at", "event_type", "product_id", "actor", "entity_type", "entity_id", "version", "detail_json"]


def test_security_events_live_in_their_own_database_connection(env):
    """The ops store must not share (and so cannot commit or roll back) the domain connection."""
    assert env.ops._db() is not env.conn
    tables = {r[0] for r in env.conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    assert "security_events" not in tables and "idempotency_keys" not in tables
