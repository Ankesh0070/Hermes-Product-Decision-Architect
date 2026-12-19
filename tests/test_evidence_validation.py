"""Evidence Validation Engine: evidence linked to a draft, validated as VALID / WARNING / BLOCKED."""
import copy
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import decision_engine as engine
from app import evidence_validation as evval
from app import service
from app.api import app, get_conn
from conftest import BASELINE

DRAFT = dict(
    BASELINE,
    verdict="REVISED",
    decision_text="Discount 10% par rakho.",
    rationale="Q4 mein conversion gira.",
    baseline_numerator=90,
    baseline_denominator=1000,
    window_start="2026-11-01",
    window_end="2026-11-30",
    criteria=None,
)

GOOD = dict(
    BASELINE,
    window_start="2026-11-01",
    window_end="2026-11-30",
    numerator=90,
    denominator=1000,
    source="Mixpanel export, 2026-12-01",
    notes="",
)


def ev(**over):
    d = copy.deepcopy(GOOD)
    d.update(over)
    return d


def codes(result):
    return {i["code"] for i in result["issues"]}


@pytest.fixture
def draft_id(conn, product):
    return engine.create_draft(conn, product, "Asha", copy.deepcopy(DRAFT))["id"]


# ======================= pure rules =======================
def test_matching_evidence_is_valid():
    r = evval.validate_evidence(DRAFT, GOOD)
    assert r == {"status": "VALID", "issues": []}


def test_case_and_whitespace_differences_are_not_mismatches():
    r = evval.validate_evidence(DRAFT, ev(cohort="  SELF-SERVE   new signups ", denominator_def=BASELINE["denominator_def"].upper()))
    assert r["status"] == "VALID"


@pytest.mark.parametrize("source", ["", "   ", "\n\t"])
def test_missing_source_blocked(source):
    r = evval.validate_evidence(DRAFT, ev(source=source))
    assert r["status"] == "BLOCKED" and codes(r) == {"MISSING_SOURCE"}


def test_denominator_mismatch_blocked():
    r = evval.validate_evidence(DRAFT, ev(denominator_def="all signups including internal users"))
    assert r["status"] == "BLOCKED" and codes(r) == {"DENOMINATOR_MISMATCH"}
    issue = r["issues"][0]
    assert issue["expected"] == BASELINE["denominator_def"] and "internal" in issue["actual"]


def test_cohort_mismatch_blocked():
    r = evval.validate_evidence(DRAFT, ev(cohort="enterprise accounts"))
    assert r["status"] == "BLOCKED" and codes(r) == {"COHORT_MISMATCH"}


@pytest.mark.parametrize("field", ["metric_name", "definition", "numerator_def"])
def test_metric_definition_mismatch_blocked(field):
    r = evval.validate_evidence(DRAFT, ev(**{field: "something else"}))
    assert r["status"] == "BLOCKED" and codes(r) == {"METRIC_DEFINITION_MISMATCH"}


def test_window_disjoint_blocked():
    r = evval.validate_evidence(DRAFT, ev(window_start="2026-09-01", window_end="2026-09-30"))
    assert r["status"] == "BLOCKED" and codes(r) == {"TIME_WINDOW_MISMATCH"}


@pytest.mark.parametrize("start,end", [("2026-11-10", "2026-11-30"), ("2026-10-15", "2026-11-15"), ("2026-10-01", "2026-12-31")])
def test_window_partial_overlap_is_warning(start, end):
    r = evval.validate_evidence(DRAFT, ev(window_start=start, window_end=end))
    assert r["status"] == "WARNING" and codes(r) == {"TIME_WINDOW_PARTIAL"}


@pytest.mark.parametrize("start,end", [("2026-11-30", "2026-11-01"), ("not-a-date", "2026-11-30"), ("2026-13-01", "2026-13-30")])
def test_window_invalid_blocked(start, end):
    r = evval.validate_evidence(DRAFT, ev(window_start=start, window_end=end))
    assert r["status"] == "BLOCKED" and codes(r) == {"WINDOW_INVALID"}


@pytest.mark.parametrize("n,d", [(5, 0), (-1, 100), (101, 100)])
def test_invalid_counts_blocked(n, d):
    r = evval.validate_evidence(DRAFT, ev(numerator=n, denominator=d))
    assert r["status"] == "BLOCKED" and codes(r) == {"INVALID_COUNTS"}


def test_blocking_beats_warning_and_all_issues_are_listed():
    r = evval.validate_evidence(DRAFT, ev(cohort="x", source="", window_start="2026-11-10"))
    assert r["status"] == "BLOCKED"
    assert codes(r) == {"COHORT_MISMATCH", "MISSING_SOURCE", "TIME_WINDOW_PARTIAL"}


# ======================= persistence =======================
def test_add_valid_evidence_is_stored_and_linked(conn, draft_id):
    rec = evval.add_evidence(conn, draft_id, ev())
    assert rec["draft_id"] == draft_id and rec["validation_status"] == "VALID" and rec["issues"] == []
    assert rec["source"] == "Mixpanel export, 2026-12-01" and rec["denominator"] == 1000
    assert evval.get_evidence(conn, rec["id"]) == rec


def test_blocked_evidence_is_recorded_not_dropped(conn, draft_id):
    rec = evval.add_evidence(conn, draft_id, ev(source=""))
    assert rec["validation_status"] == "BLOCKED" and rec["source"] == ""
    assert evval.list_evidence(conn, draft_id)["counts"]["BLOCKED"] == 1


def test_invalid_counts_can_be_stored_as_blocked(conn, draft_id):
    rec = evval.add_evidence(conn, draft_id, ev(numerator=500, denominator=100))
    assert rec["validation_status"] == "BLOCKED"


def test_summary_is_worst_status(conn, draft_id):
    assert evval.list_evidence(conn, draft_id)["overall_status"] is None
    evval.add_evidence(conn, draft_id, ev())
    assert evval.list_evidence(conn, draft_id)["overall_status"] == "VALID"
    evval.add_evidence(conn, draft_id, ev(window_start="2026-11-10"))
    assert evval.list_evidence(conn, draft_id)["overall_status"] == "WARNING"
    evval.add_evidence(conn, draft_id, ev(cohort="other"))
    s = evval.list_evidence(conn, draft_id)
    assert s["overall_status"] == "BLOCKED" and s["counts"] == {"VALID": 1, "WARNING": 1, "BLOCKED": 1}


def test_unknown_draft_not_found(conn):
    with pytest.raises(service.NotFound):
        evval.add_evidence(conn, 999, ev())
    with pytest.raises(service.NotFound):
        evval.list_evidence(conn, 999)
    with pytest.raises(service.NotFound):
        evval.get_evidence(conn, 999)


def test_missing_fields_rejected(conn, draft_id):
    bad = ev()
    del bad["cohort"]
    with pytest.raises(ValueError, match="cohort"):
        evval.add_evidence(conn, draft_id, bad)


def test_only_pending_drafts_accept_evidence(conn, product, draft_id):
    engine.reject_draft(conn, draft_id, "Boss")
    with pytest.raises(service.Conflict):
        evval.add_evidence(conn, draft_id, ev())


def test_records_are_immutable(conn, draft_id):
    rec = evval.add_evidence(conn, draft_id, ev(cohort="other"))
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE draft_evidence SET validation_status='VALID' WHERE id=?", (rec["id"],))
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM draft_evidence WHERE id=?", (rec["id"],))


def test_attaching_evidence_does_not_touch_draft_or_decision(conn, product, draft_id):
    before = engine.get_draft(conn, draft_id)
    evval.add_evidence(conn, draft_id, ev())
    assert engine.get_draft(conn, draft_id) == before
    assert conn.execute("SELECT COUNT(*) FROM decision_versions").fetchone()[0] == 1


# ======================= HTTP =======================
@pytest.fixture
def client(conn):
    app.dependency_overrides[get_conn] = lambda: conn
    yield TestClient(app)
    app.dependency_overrides.clear()


def post(client, draft_id, **over):
    return client.post(f"/drafts/{draft_id}/evidence", json=ev(**over))


def test_http_valid(client, draft_id):
    r = post(client, draft_id)
    assert r.status_code == 201
    body = r.json()
    assert body["validation_status"] == "VALID" and body["issues"] == [] and body["draft_id"] == draft_id
    assert client.get(f"/draft-evidence/{body['id']}").json() == body


def test_http_missing_source_blocked(client, draft_id):
    r = post(client, draft_id, source="  ")
    assert r.status_code == 201 and r.json()["validation_status"] == "BLOCKED"
    assert [i["code"] for i in r.json()["issues"]] == ["MISSING_SOURCE"]


def test_http_source_omitted_entirely_is_blocked_too(client, draft_id):
    body = ev()
    del body["source"]
    r = client.post(f"/drafts/{draft_id}/evidence", json=body)
    assert r.status_code == 201 and r.json()["validation_status"] == "BLOCKED"


def test_http_denominator_mismatch_blocked(client, draft_id):
    r = post(client, draft_id, denominator_def="all signups")
    assert r.json()["validation_status"] == "BLOCKED"
    assert [i["code"] for i in r.json()["issues"]] == ["DENOMINATOR_MISMATCH"]


def test_http_cohort_mismatch_blocked(client, draft_id):
    r = post(client, draft_id, cohort="enterprise")
    assert [i["code"] for i in r.json()["issues"]] == ["COHORT_MISMATCH"]
    assert r.json()["validation_status"] == "BLOCKED"


def test_http_metric_definition_mismatch_blocked(client, draft_id):
    r = post(client, draft_id, definition="refunds / signups")
    assert [i["code"] for i in r.json()["issues"]] == ["METRIC_DEFINITION_MISMATCH"]


def test_http_time_window_disjoint_blocked(client, draft_id):
    r = post(client, draft_id, window_start="2026-01-01", window_end="2026-01-31")
    assert r.json()["validation_status"] == "BLOCKED"
    assert [i["code"] for i in r.json()["issues"]] == ["TIME_WINDOW_MISMATCH"]


def test_http_time_window_partial_is_warning(client, draft_id):
    r = post(client, draft_id, window_start="2026-11-10")
    assert r.status_code == 201 and r.json()["validation_status"] == "WARNING"
    assert [i["code"] for i in r.json()["issues"]] == ["TIME_WINDOW_PARTIAL"]


def test_http_invalid_window_and_counts_blocked(client, draft_id):
    assert [i["code"] for i in post(client, draft_id, window_start="bad").json()["issues"]] == ["WINDOW_INVALID"]
    assert [i["code"] for i in post(client, draft_id, numerator=9, denominator=3).json()["issues"]] == ["INVALID_COUNTS"]


def test_http_list_with_summary(client, draft_id):
    post(client, draft_id)
    post(client, draft_id, cohort="other")
    body = client.get(f"/drafts/{draft_id}/evidence").json()
    assert body["overall_status"] == "BLOCKED" and body["counts"] == {"VALID": 1, "WARNING": 0, "BLOCKED": 1}
    assert [e["validation_status"] for e in body["evidence"]] == ["VALID", "BLOCKED"]


def test_http_errors(client, draft_id):
    assert post(client, 999).status_code == 404
    assert client.get("/drafts/999/evidence").status_code == 404
    assert client.get("/draft-evidence/999").status_code == 404
    bad = ev()
    del bad["cohort"]
    assert client.post(f"/drafts/{draft_id}/evidence", json=bad).status_code == 422
    client.post(f"/drafts/{draft_id}/reject", json={"reviewer": "Boss"})
    assert post(client, draft_id).status_code == 409
