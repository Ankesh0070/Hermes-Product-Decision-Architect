"""APPROVAL_REFUSED audit events: type, preserved reason, and validation of a missing/empty reason."""
import copy

import pytest
from fastapi.testclient import TestClient

from app import audit
from app import decision_engine as engine
from app import evidence_validation as evval
from app import review as orch
from app import service
from app.api import app, get_conn
from conftest import DECISION, EVIDENCE
from test_evidence_validation import DRAFT, GOOD


def ev(**over):
    d = copy.deepcopy(EVIDENCE)
    d.update(over)
    return d


NO_CHANGE = dict(numerator=148)
OVERLAP = dict(window_start="2026-09-15", window_end="2026-10-14")
SMALL = dict(numerator=5, denominator=50)
BLOCKED = dict(cohort="enterprise accounts")
REVISION = dict(verdict="REVERSED", decision_text="Roko.", rationale="Gira.")


def refused(conn, pid):
    return audit.list_log(conn, pid, "APPROVAL_REFUSED")


# (evidence overrides, approve kwargs, exception, expected reason)
REVIEW_CASES = {
    "EVIDENCE_BLOCKED": (BLOCKED, dict(revision=REVISION), service.EvidenceBlocked),
    "WARNINGS_NOT_ACKNOWLEDGED": (OVERLAP, dict(revision=REVISION), service.WarningsNotAcknowledged),
    "NOT_APPROVABLE": (SMALL, dict(revision=REVISION), service.InvalidApproval),
    "REVISION_REQUIRED": ({}, dict(), service.InvalidApproval),
}


@pytest.mark.parametrize("reason", REVIEW_CASES)
def test_review_refusal_event_preserves_reason(conn, product, reason):
    over, kwargs, exc = REVIEW_CASES[reason]
    rv = orch.start_review(conn, product, "Asha", ev(**over))
    with pytest.raises(exc):
        orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2", **kwargs)
    [e] = refused(conn, product)                                   # exactly one refusal row
    assert e["event_type"] == "APPROVAL_REFUSED"
    assert e["detail"]["reason"] == reason                         # reason preserved in the payload
    assert (e["actor"], e["entity_type"], e["entity_id"], e["version"]) == ("Boss", "review", rv["id"], None)
    assert e["detail"]["evidence_status"] == rv["validation_status"] and e["created_at"]
    assert e["detail"]["recommendation"] == rv["result"]["recommendation"]
    assert orch.get_review(conn, rv["id"])["status"] == "PENDING"  # a refusal changes nothing else


def test_each_refusal_adds_its_own_event(conn, product):
    rv = orch.start_review(conn, product, "Asha", ev())
    for _ in range(2):
        with pytest.raises(service.InvalidApproval):
            orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2")
    assert [e["detail"]["reason"] for e in refused(conn, product)] == ["REVISION_REQUIRED"] * 2


def test_wrong_phrase_is_not_a_policy_refusal(conn, product):
    rv = orch.start_review(conn, product, "Asha", ev(**NO_CHANGE))
    with pytest.raises(service.InvalidApproval):
        orch.approve_review(conn, rv["id"], "Boss", "yes")
    assert refused(conn, product) == []                            # only gate/policy refusals are audited as such


DRAFT_CASES = {"EVIDENCE_BLOCKED": (BLOCKED, service.EvidenceBlocked),
               "WARNINGS_NOT_ACKNOWLEDGED": (dict(window_start="2026-11-10"), service.WarningsNotAcknowledged)}


@pytest.mark.parametrize("reason", DRAFT_CASES)
def test_draft_refusal_event_preserves_reason(conn, product, reason):
    over, exc = DRAFT_CASES[reason]
    d = engine.create_draft(conn, product, "Asha", copy.deepcopy(DRAFT))
    evval.add_evidence(conn, d["id"], {**copy.deepcopy(GOOD), **over})
    with pytest.raises(exc):
        engine.approve_draft(conn, d["id"], "Boss", "APPROVE v2")
    [e] = refused(conn, product)
    assert e["event_type"] == "APPROVAL_REFUSED" and e["detail"]["reason"] == reason
    assert (e["actor"], e["entity_type"], e["entity_id"]) == ("Boss", "draft", d["id"])
    assert e["detail"]["flagged"] and e["detail"]["evidence_status"] in ("WARNING", "BLOCKED")


# ---- validation: a refusal must carry a reason ----
@pytest.mark.parametrize("detail", [None, {}, {"reason": ""}, {"reason": "   "}, {"reason": None},
                                    {"reason": 5}, {"other": "x"}])
def test_missing_or_empty_reason_is_rejected(conn, product, detail):
    with pytest.raises(ValueError, match="non-empty detail"):
        audit.record(conn, "APPROVAL_REFUSED", product, "Boss", "review", 1, None, detail)
    assert refused(conn, product) == []                            # nothing was written


def test_valid_reason_is_accepted(conn, product):
    with conn:
        audit.record(conn, "APPROVAL_REFUSED", product, "Boss", "review", 1, None, {"reason": "ANYTHING"})
    assert refused(conn, product)[0]["detail"] == {"reason": "ANYTHING"}


def test_reason_is_required_only_for_refusals(conn, product):
    with conn:
        audit.record(conn, "REVIEW_CREATED", product, "Asha", "review", 1)          # no detail: still fine
        audit.record(conn, "REVIEW_REJECTED", product, "Boss", "review", 1, None, {})
    with pytest.raises(ValueError, match="unknown audit event"):                      # existing validation intact
        audit.record(conn, "SOMETHING", product, "x", "review", 1)


def test_refusal_events_cannot_be_edited_or_removed(conn, product):
    rv = orch.start_review(conn, product, "Asha", ev(**BLOCKED))
    with pytest.raises(service.EvidenceBlocked):
        orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2")
    import sqlite3
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE audit_log SET detail_json='{}' WHERE event_type='APPROVAL_REFUSED'")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM audit_log WHERE event_type='APPROVAL_REFUSED'")


def test_http_refusal_is_visible_in_audit_log(conn, product):
    app.dependency_overrides[get_conn] = lambda: conn
    try:
        client = TestClient(app)
        rid = client.post(f"/products/{product}/reviews", json={**ev(**BLOCKED), "submitted_by": "Asha"}).json()["id"]
        r = client.post(f"/reviews/{rid}/approve", json={"approver": "Boss", "confirm": "APPROVE v2"})
        assert r.status_code == 409
        events = client.get(f"/products/{product}/audit-log", params={"event_type": "APPROVAL_REFUSED"}).json()["events"]
        assert [(e["event_type"], e["detail"]["reason"]) for e in events] == [("APPROVAL_REFUSED", "EVIDENCE_BLOCKED")]
    finally:
        app.dependency_overrides.clear()
