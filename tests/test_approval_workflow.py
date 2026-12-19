"""Approval workflow: evidence gates, immutable versions with metadata, audit log."""
import copy
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import audit
from app import decision_engine as engine
from app import evidence_validation as evval
from app import service
from app.api import app, get_conn
from app.db import verify_chain
from conftest import DECISION, run_pipeline
from test_evidence_validation import DRAFT, GOOD


def ev(**over):
    d = copy.deepcopy(GOOD)
    d.update(over)
    return d


VALID_EV = {}
WARN_EV = {"window_start": "2026-11-10"}        # partial window overlap -> WARNING
BLOCK_EV = {"cohort": "enterprise accounts"}    # cohort mismatch -> BLOCKED


@pytest.fixture
def draft_id(conn, product):
    return engine.create_draft(conn, product, "Asha", copy.deepcopy(DRAFT))["id"]


def attach(conn, draft_id, *overrides):
    return [evval.add_evidence(conn, draft_id, ev(**o))["id"] for o in overrides]


def nversions(conn, pid):
    return conn.execute("SELECT COUNT(*) FROM decision_versions WHERE product_id=?", (pid,)).fetchone()[0]


def events(conn, pid, kind=None):
    return audit.list_log(conn, pid, kind)


# ======================= gates =======================
def test_no_evidence_is_allowed(conn, product, draft_id):
    assert engine.approval_gate(conn, draft_id)["decision"] == "ALLOW"
    assert engine.approve_draft(conn, draft_id, "Boss", "APPROVE v2")["new_version"] == 2


def test_valid_evidence_allows_approval(conn, product, draft_id):
    ids = attach(conn, draft_id, VALID_EV)
    gate = engine.approval_gate(conn, draft_id)
    assert gate["decision"] == "ALLOW" and gate["evidence_status"] == "VALID" and gate["flagged"] == []
    engine.approve_draft(conn, draft_id, "Boss", "APPROVE v2")
    assert engine.get_decision(conn, product)["draft_evidence_ids"] == ids


def test_warning_needs_explicit_acknowledgement(conn, product, draft_id):
    attach(conn, draft_id, WARN_EV)
    gate = engine.approval_gate(conn, draft_id)
    assert gate["decision"] == "NEEDS_ACKNOWLEDGEMENT" and gate["flagged"][0]["codes"] == ["TIME_WINDOW_PARTIAL"]
    with pytest.raises(service.WarningsNotAcknowledged):
        engine.approve_draft(conn, draft_id, "Boss", "APPROVE v2")
    with pytest.raises(service.InvalidApproval):         # it is an InvalidApproval subtype (422)
        engine.approve_draft(conn, draft_id, "Boss", "APPROVE v2", acknowledge_warnings=False)
    assert nversions(conn, product) == 1 and engine.get_draft(conn, draft_id)["status"] == "PENDING"


def test_warning_approved_when_acknowledged_and_recorded(conn, product, draft_id):
    attach(conn, draft_id, WARN_EV)
    engine.approve_draft(conn, draft_id, "Boss", "APPROVE v2", acknowledge_warnings=True)
    assert nversions(conn, product) == 2
    detail = events(conn, product, "DRAFT_APPROVED")[0]["detail"]
    assert detail["evidence_status"] == "WARNING" and detail["warnings_acknowledged"] is True


def test_acknowledgement_is_not_recorded_when_there_was_nothing_to_acknowledge(conn, product, draft_id):
    attach(conn, draft_id, VALID_EV)
    engine.approve_draft(conn, draft_id, "Boss", "APPROVE v2", acknowledge_warnings=True)
    assert events(conn, product, "DRAFT_APPROVED")[0]["detail"]["warnings_acknowledged"] is False


def test_blocked_evidence_prevents_approval_even_if_acknowledged(conn, product, draft_id):
    attach(conn, draft_id, BLOCK_EV)
    assert engine.approval_gate(conn, draft_id)["decision"] == "BLOCKED"
    with pytest.raises(service.EvidenceBlocked):
        engine.approve_draft(conn, draft_id, "Boss", "APPROVE v2", acknowledge_warnings=True)
    assert nversions(conn, product) == 1 and engine.get_draft(conn, draft_id)["status"] == "PENDING"


def test_blocked_is_a_conflict_subtype(conn, product, draft_id):
    attach(conn, draft_id, {"source": ""})
    with pytest.raises(service.Conflict):
        engine.approve_draft(conn, draft_id, "Boss", "APPROVE v2")


def test_one_blocked_among_valid_and_warning_blocks(conn, product, draft_id):
    attach(conn, draft_id, VALID_EV, WARN_EV, BLOCK_EV)
    gate = engine.approval_gate(conn, draft_id)
    assert gate["decision"] == "BLOCKED" and gate["counts"] == {"VALID": 1, "WARNING": 1, "BLOCKED": 1}
    assert [f["status"] for f in gate["flagged"]] == ["WARNING", "BLOCKED"]


def test_later_valid_evidence_does_not_unblock(conn, product, draft_id):
    attach(conn, draft_id, BLOCK_EV, VALID_EV)
    with pytest.raises(service.EvidenceBlocked):
        engine.approve_draft(conn, draft_id, "Boss", "APPROVE v2")


def test_blocked_draft_can_still_be_rejected(conn, product, draft_id):
    attach(conn, draft_id, BLOCK_EV)
    assert engine.reject_draft(conn, draft_id, "Boss")["status"] == "REJECTED"


def test_refused_approvals_are_audited(conn, product, draft_id):
    attach(conn, draft_id, BLOCK_EV)
    with pytest.raises(service.EvidenceBlocked):
        engine.approve_draft(conn, draft_id, "Boss", "APPROVE v2")
    [e] = events(conn, product, "APPROVAL_REFUSED")
    assert e["actor"] == "Boss" and e["entity_type"] == "draft" and e["entity_id"] == draft_id
    assert e["detail"]["reason"] == "EVIDENCE_BLOCKED" and e["detail"]["flagged"][0]["codes"] == ["COHORT_MISMATCH"]


def test_unacknowledged_warning_refusal_is_audited(conn, product, draft_id):
    attach(conn, draft_id, WARN_EV)
    with pytest.raises(service.WarningsNotAcknowledged):
        engine.approve_draft(conn, draft_id, "Boss", "APPROVE v2")
    assert events(conn, product, "APPROVAL_REFUSED")[0]["detail"]["reason"] == "WARNINGS_NOT_ACKNOWLEDGED"


def test_gate_unknown_draft(conn):
    with pytest.raises(service.NotFound):
        engine.approval_gate(conn, 999)


def test_existing_checks_still_apply_with_valid_evidence(conn, product, draft_id):
    attach(conn, draft_id, VALID_EV)
    with pytest.raises(service.InvalidApproval):
        engine.approve_draft(conn, draft_id, "Boss", "yes")
    with pytest.raises(service.InvalidApproval):
        engine.approve_draft(conn, draft_id, " ", "APPROVE v2")
    assert nversions(conn, product) == 1


# ======================= versions =======================
def test_version_stores_approver_time_evidence_and_summary(conn, product, draft_id):
    ids = attach(conn, draft_id, VALID_EV, WARN_EV)
    engine.approve_draft(conn, draft_id, "Boss", "APPROVE v2", acknowledge_warnings=True)
    v = engine.get_decision(conn, product, 2)
    assert v["approved_by"] == "Boss" and v["approved_at"] and v["origin"] == "HUMAN_DRAFT"
    assert v["draft_evidence_ids"] == ids
    s = v["change_summary"]
    assert "verdict GO -> REVISED" in s and "baseline 15.0% (150/1000) -> 9.0% (90/1000)" in s
    assert "window 2026-09-01..2026-09-30 -> 2026-11-01..2026-11-30" in s
    assert s.endswith("Reason: Q4 mein conversion gira.")


def test_bootstrap_version_has_summary_and_audit(conn, product):
    v = engine.get_decision(conn, product, 1)
    assert v["change_summary"].startswith("Initial decision: GO, baseline 15.0% (150/1000)")
    [e] = events(conn, product)
    assert e["event_type"] == "VERSION_CREATED" and e["version"] == 1 and e["actor"] == "Reviewer"


def test_proposal_path_also_gets_summary_and_audit(conn, product):
    _, _, proposal = run_pipeline(conn, product)
    service.approve(conn, proposal["id"], "Boss", "APPROVE v2")
    v = engine.get_decision(conn, product, 2)
    assert v["origin"] == "AI_PROPOSAL" and "verdict GO -> REVERSED" in v["change_summary"]
    assert [e["event_type"] for e in events(conn, product)] == ["VERSION_CREATED", "VERSION_CREATED", "PROPOSAL_APPROVED"]
    assert events(conn, product, "PROPOSAL_APPROVED")[0]["version"] == 2


def test_old_versions_are_untouched_by_a_new_one(conn, product, draft_id):
    before = dict(conn.execute("SELECT * FROM decision_versions WHERE version=1").fetchone())
    engine.approve_draft(conn, draft_id, "Boss", "APPROVE v2")
    assert dict(conn.execute("SELECT * FROM decision_versions WHERE version=1").fetchone()) == before
    assert verify_chain(conn, product)["ok"]


@pytest.mark.parametrize("col,val", [("change_summary", "edited"), ("draft_evidence_ids_json", "[99]"),
                                     ("approved_by", "Mallory")])
def test_version_metadata_cannot_be_updated(conn, product, col, val):
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute(f"UPDATE decision_versions SET {col}=? WHERE version=1", (val,))
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM decision_versions WHERE version=1")


@pytest.mark.parametrize("col,val", [("change_summary", "edited"), ("draft_evidence_ids_json", "[99]")])
def test_hash_chain_covers_new_metadata(conn, product, draft_id, col, val):
    attach(conn, draft_id, VALID_EV)
    engine.approve_draft(conn, draft_id, "Boss", "APPROVE v2")
    conn.execute("DROP TRIGGER decision_versions_no_update")      # simulate tampering outside the app
    conn.execute(f"UPDATE decision_versions SET {col}=? WHERE version=2", (val,))
    assert verify_chain(conn, product) == {"ok": False, "broken_at_version": 2, "versions": 2}


# ======================= audit log =======================
def test_approve_draft_audit_trail(conn, product, draft_id):
    attach(conn, draft_id, VALID_EV)
    engine.approve_draft(conn, draft_id, "Boss", "APPROVE v2")
    log = events(conn, product)
    assert [e["event_type"] for e in log] == ["VERSION_CREATED", "VERSION_CREATED", "DRAFT_APPROVED"]
    created, approved = log[1], log[2]
    assert created["version"] == 2 and created["actor"] == "Boss" and created["created_at"]
    assert created["detail"]["change_summary"] and len(created["detail"]["content_hash"]) == 64
    assert approved["actor"] == "Boss" and approved["entity_id"] == draft_id and approved["version"] == 2
    assert approved["detail"]["draft_evidence_ids"] == created["detail"]["draft_evidence_ids"]


def test_reject_draft_audit(conn, product, draft_id):
    engine.reject_draft(conn, draft_id, "Boss")
    [e] = events(conn, product, "DRAFT_REJECTED")
    assert e["actor"] == "Boss" and e["entity_id"] == draft_id and e["version"] is None
    assert nversions(conn, product) == 1 and len(events(conn, product, "VERSION_CREATED")) == 1


def test_reject_proposal_audit(conn, product):
    _, _, proposal = run_pipeline(conn, product)
    service.reject(conn, proposal["id"], "Boss")
    [e] = events(conn, product, "PROPOSAL_REJECTED")
    assert e["actor"] == "Boss" and e["entity_type"] == "proposal" and e["detail"]["action"] == "REVERSE"


def test_failed_approvals_leave_no_approval_events(conn, product, draft_id):
    with pytest.raises(service.InvalidApproval):
        engine.approve_draft(conn, draft_id, "Boss", "wrong phrase")
    engine.approve_draft(conn, draft_id, "Boss", "APPROVE v2")
    with pytest.raises(service.Conflict):
        engine.approve_draft(conn, draft_id, "Boss", "APPROVE v3")       # already approved
    assert len(events(conn, product, "DRAFT_APPROVED")) == 1


def test_audit_log_is_append_only(conn, product):
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE audit_log SET actor='x'")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM audit_log")


def test_audit_log_is_per_product_and_filterable(conn, product):
    other = service.create_product_with_decision(conn, "Other", copy.deepcopy(DECISION), approved_by="Zed")["product_id"]
    assert {e["actor"] for e in events(conn, other)} == {"Zed"}
    assert {e["actor"] for e in events(conn, product)} == {"Reviewer"}
    assert events(conn, product, "DRAFT_REJECTED") == []


def test_unknown_event_type_rejected(conn, product):
    with pytest.raises(ValueError):
        audit.record(conn, "SOMETHING", product, "x", "draft", 1)


# ======================= HTTP =======================
@pytest.fixture
def client(conn):
    app.dependency_overrides[get_conn] = lambda: conn
    yield TestClient(app)
    app.dependency_overrides.clear()


def add_ev(client, draft_id, **over):
    r = client.post(f"/drafts/{draft_id}/evidence", json=ev(**over))
    assert r.status_code == 201
    return r.json()["id"]


def approve(client, draft_id, **extra):
    return client.post(f"/drafts/{draft_id}/approve", json={"approver": "Boss", "confirm": "APPROVE v2", **extra})


def test_http_gate_three_states(client, draft_id):
    assert client.get(f"/drafts/{draft_id}/gate").json()["decision"] == "ALLOW"
    add_ev(client, draft_id, **WARN_EV)
    g = client.get(f"/drafts/{draft_id}/gate").json()
    assert g["decision"] == "NEEDS_ACKNOWLEDGEMENT" and g["evidence_status"] == "WARNING"
    add_ev(client, draft_id, **BLOCK_EV)
    assert client.get(f"/drafts/{draft_id}/gate").json()["decision"] == "BLOCKED"
    assert client.get("/drafts/999/gate").status_code == 404


def test_http_valid_evidence_approves_and_version_has_metadata(client, product, draft_id):
    eid = add_ev(client, draft_id)
    r = approve(client, draft_id)
    assert r.status_code == 200 and r.json()["new_version"] == 2
    v = client.get(f"/products/{product}/decision").json()
    assert v["version"] == 2 and v["approved_by"] == "Boss" and v["draft_evidence_ids"] == [eid]
    assert "verdict GO -> REVISED" in v["change_summary"]


def test_http_blocked_is_409_and_nothing_changes(client, product, draft_id):
    add_ev(client, draft_id, **BLOCK_EV)
    r = approve(client, draft_id, acknowledge_warnings=True)
    assert r.status_code == 409 and "BLOCKED" in r.json()["detail"]
    assert client.get(f"/products/{product}/decision").json()["version"] == 1
    assert client.get(f"/drafts/{draft_id}").json()["status"] == "PENDING"


def test_http_warning_needs_ack_then_passes(client, product, draft_id):
    add_ev(client, draft_id, **WARN_EV)
    r = approve(client, draft_id)
    assert r.status_code == 422 and "acknowledge_warnings" in r.json()["detail"]
    assert approve(client, draft_id, acknowledge_warnings=False).status_code == 422
    assert approve(client, draft_id, acknowledge_warnings=True).status_code == 200


def test_http_approve_without_flag_still_works_for_drafts_without_evidence(client, product, draft_id):
    assert approve(client, draft_id).status_code == 200


def test_http_audit_log(client, product, draft_id):
    add_ev(client, draft_id, **BLOCK_EV)
    approve(client, draft_id)                                  # refused
    client.post(f"/drafts/{draft_id}/reject", json={"reviewer": "Boss"})
    body = client.get(f"/products/{product}/audit-log").json()
    assert [e["event_type"] for e in body["events"]] == ["VERSION_CREATED", "APPROVAL_REFUSED", "DRAFT_REJECTED"]
    only = client.get(f"/products/{product}/audit-log", params={"event_type": "DRAFT_REJECTED"}).json()["events"]
    assert len(only) == 1 and only[0]["actor"] == "Boss"
    assert client.get("/products/999/audit-log").status_code == 404
    assert client.get(f"/products/{product}/audit-log", params={"event_type": "NOPE"}).status_code == 422


def test_http_audit_log_records_approval_and_revision(client, product, draft_id):
    add_ev(client, draft_id)
    approve(client, draft_id)
    kinds = [e["event_type"] for e in client.get(f"/products/{product}/audit-log").json()["events"]]
    assert kinds == ["VERSION_CREATED", "VERSION_CREATED", "DRAFT_APPROVED"]
