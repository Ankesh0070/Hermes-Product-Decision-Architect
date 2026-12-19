"""Decision Review Orchestrator: unit tests and end-to-end workflow tests."""
import copy
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import audit
from app import decision_engine as engine
from app import evidence_validation as evval
from app import review as orch
from app import service
from app.api import app, get_conn
from app.db import connect, latest_version, verify_chain
from conftest import BASELINE, DECISION, EVIDENCE

REVISION = dict(verdict="REVERSED", decision_text="Rollout roko aur pricing dobara dekho.",
                rationale="Conversion 15% se 9% gira, criterion fail.")


def ev(**over):
    d = copy.deepcopy(EVIDENCE)          # Nov 2026, 90/1000: significant drop vs baseline 150/1000
    d.update(over)
    return d


NO_CHANGE = dict(numerator=148)                                           # 14.8%: same as baseline
SMALL = dict(numerator=5, denominator=50)                                 # below HERMES_MIN_N
OVERLAP = dict(window_start="2026-09-15", window_end="2026-10-14")        # overlaps baseline -> WARNING
BLOCKERS = {
    "cohort": dict(cohort="enterprise accounts"),
    "denominator": dict(denominator_def="all signups including internal users"),
    "metric": dict(definition="refunds / signups"),
    "source": dict(source=""),
    "counts": dict(numerator=500, denominator=100),
    "window": dict(window_start="2026-11-30", window_end="2026-11-01"),
}


def start(conn, pid, by="Asha", **over):
    return orch.start_review(conn, pid, by, ev(**over))


def versions(conn, pid):
    return conn.execute("SELECT COUNT(*) FROM decision_versions WHERE product_id=?", (pid,)).fetchone()[0]


def kinds(conn, pid, only=None):
    return [e["event_type"] for e in audit.list_log(conn, pid, only)]


# ======================= validation against a decision (window_mode=successor) =======================
@pytest.fixture
def decision(conn, product):
    return dict(latest_version(conn, product))


def codes(r):
    return {i["code"] for i in r["issues"]}


def test_new_period_is_valid_against_decision(decision):
    assert evval.validate_evidence(decision, ev(), "successor") == {"status": "VALID", "issues": []}


def test_same_evidence_window_is_a_draft_mismatch_but_fine_here(decision):
    # "match" mode (drafts) wants the same window; successor mode expects a different period.
    assert evval.validate_evidence(decision, ev(), "match")["status"] == "BLOCKED"
    assert evval.validate_evidence(decision, ev(), "successor")["status"] == "VALID"


def test_overlapping_window_is_warning(decision):
    r = evval.validate_evidence(decision, ev(**OVERLAP), "successor")
    assert r["status"] == "WARNING" and codes(r) == {"WINDOWS_OVERLAP"}


def test_window_before_baseline_is_warning(decision):
    r = evval.validate_evidence(decision, ev(window_start="2026-07-01", window_end="2026-07-30"), "successor")
    assert r["status"] == "WARNING" and codes(r) == {"WINDOW_BEFORE_BASELINE"}


def test_window_length_difference_is_warning(decision):
    r = evval.validate_evidence(decision, ev(window_start="2026-11-01", window_end="2026-11-10"), "successor")
    assert r["status"] == "WARNING" and codes(r) == {"WINDOW_LENGTH_DIFFERS"}


@pytest.mark.parametrize("name", BLOCKERS)
def test_blockers_still_block_in_successor_mode(decision, name):
    assert evval.validate_evidence(decision, ev(**BLOCKERS[name]), "successor")["status"] == "BLOCKED"


# ======================= the structured review result =======================
def test_result_for_valid_evidence_has_comparison_calculation_and_contradictions(conn, product):
    rv = start(conn, product)
    res = rv["result"]
    assert rv["validation_status"] == "VALID" and res["gate"] == "ALLOW" and rv["gate"] == "ALLOW"
    assert res["base_version"] == 1 and res["recommendation"] == "REVISE_RECOMMENDED"
    base, new = res["comparison"]["baseline"], res["comparison"]["evidence"]
    assert (base["rate"], base["verdict"]) == (0.15, "GO") and new["rate"] == 0.09
    calc = res["calculation"]
    assert calc["absolute_change_pp"] == pytest.approx(-6.0) and calc["relative_change_pct"] == pytest.approx(-40.0)
    assert calc["significant"] and calc["direction"] == "down" and not calc["small_sample"]
    assert {i["code"] for i in res["contradictions"]["items"]} >= {"CRITERION_FAILED", "SIGNIFICANT_DROP"}
    assert "15.0% -> 9.0%" in res["summary"]


def test_numbers_come_from_the_engine(conn, product):
    from app.calculations import compute_change
    from app import config
    calc = start(conn, product)["result"]["calculation"]
    assert calc == compute_change(150, 1000, 90, 1000, config.MIN_N)


def test_consistent_evidence_recommends_no_change(conn, product):
    res = start(conn, product, **NO_CHANGE)["result"]
    assert res["recommendation"] == "NO_CHANGE" and not res["calculation"]["significant"]


def test_significant_improvement_is_not_a_contradiction(conn, product):
    res = start(conn, product, numerator=200)["result"]
    assert res["calculation"]["significant"] and res["calculation"]["direction"] == "up"
    assert res["recommendation"] == "NO_CHANGE"


def test_small_sample_needs_more_evidence(conn, product):
    res = start(conn, product, **SMALL)["result"]
    assert res["calculation"]["small_sample"] and res["recommendation"] == "NEED_MORE_EVIDENCE"


def test_warning_evidence_is_calculated_but_flagged(conn, product):
    rv = start(conn, product, **OVERLAP)
    assert rv["validation_status"] == "WARNING" and rv["gate"] == "NEEDS_ACKNOWLEDGEMENT"
    assert rv["result"]["calculation"] is not None
    assert [i["code"] for i in rv["issues"]] == ["WINDOWS_OVERLAP"]


@pytest.mark.parametrize("name", BLOCKERS)
def test_blocked_evidence_is_stored_but_not_calculated(conn, product, name):
    rv = start(conn, product, **BLOCKERS[name])
    res = rv["result"]
    assert rv["validation_status"] == "BLOCKED" and rv["gate"] == "BLOCKED" and rv["status"] == "PENDING"
    assert res["calculation"] is None and res["contradictions"] is None and res["comparison"]["evidence"]["rate"] is None
    assert res["recommendation"] == "FIX_EVIDENCE" and "BLOCKED" in res["summary"]


def test_starting_a_review_changes_no_decision(conn, product):
    start(conn, product)
    assert versions(conn, product) == 1 and verify_chain(conn, product)["ok"]
    assert kinds(conn, product) == ["VERSION_CREATED", "REVIEW_CREATED"]
    e = audit.list_log(conn, product, "REVIEW_CREATED")[0]
    assert e["actor"] == "Asha" and e["entity_type"] == "review"
    assert e["detail"]["evidence_status"] == "VALID" and e["detail"]["recommendation"] == "REVISE_RECOMMENDED"


def test_review_content_is_frozen(conn, product):
    rv = start(conn, product)
    for col, val in [("numerator", 1), ("result_json", "{}"), ("validation_status", "VALID"), ("source", "x")]:
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(f"UPDATE decision_reviews SET {col}=? WHERE id=?", (val, rv["id"]))
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM decision_reviews WHERE id=?", (rv["id"],))
    orch.reject_review(conn, rv["id"], "Boss")
    with pytest.raises(sqlite3.DatabaseError):                       # status can leave PENDING only once
        conn.execute("UPDATE decision_reviews SET status='PENDING' WHERE id=?", (rv["id"],))


def test_start_review_input_errors(conn, product):
    with pytest.raises(service.NotFound):
        orch.start_review(conn, 999, "Asha", ev())
    with pytest.raises(service.InvalidApproval):
        orch.start_review(conn, product, "  ", ev())
    bad = ev()
    del bad["cohort"]
    with pytest.raises(ValueError, match="cohort"):
        orch.start_review(conn, product, "Asha", bad)


# ======================= end-to-end: VALID =======================
def test_e2e_valid_evidence_to_new_version(conn, product):
    rv = start(conn, product)
    v1_before = dict(conn.execute("SELECT * FROM decision_versions WHERE version=1").fetchone())

    with pytest.raises(service.InvalidApproval, match="revision"):          # contradiction: needs a revision
        orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2")
    assert versions(conn, product) == 1

    out = orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2", revision=copy.deepcopy(REVISION))
    assert out == {"product_id": product, "review_id": rv["id"], "new_version": 2}

    v2 = engine.get_decision(conn, product, 2)
    assert v2["verdict"] == "REVERSED" and v2["decision_text"] == REVISION["decision_text"]
    assert (v2["baseline_numerator"], v2["baseline_denominator"]) == (90, 1000)
    assert (v2["window_start"], v2["window_end"]) == ("2026-11-01", "2026-11-30")
    assert v2["approved_by"] == "Boss" and v2["approved_at"] and v2["origin"] == "REVIEW" and v2["review_id"] == rv["id"]
    assert v2["criteria"] == {"operator": ">=", "threshold": 0.12}                 # carried forward
    assert "verdict GO -> REVERSED" in v2["change_summary"] and "15.0% (150/1000) -> 9.0% (90/1000)" in v2["change_summary"]
    assert v2["change_summary"].endswith("Reason: " + REVISION["rationale"])
    assert dict(conn.execute("SELECT * FROM decision_versions WHERE version=1").fetchone()) == v1_before
    assert verify_chain(conn, product) == {"ok": True, "broken_at_version": None, "versions": 2}
    done = orch.get_review(conn, rv["id"])
    assert done["status"] == "APPROVED" and done["approved_version"] == 2 and done["decided_by"] == "Boss"
    assert kinds(conn, product) == ["VERSION_CREATED", "REVIEW_CREATED", "APPROVAL_REFUSED",
                                    "VERSION_CREATED", "REVIEW_APPROVED"]
    approved = audit.list_log(conn, product, "REVIEW_APPROVED")[0]
    assert approved["version"] == 2 and approved["detail"]["revised"] is True


def test_e2e_consistent_evidence_rebaselines_without_revision(conn, product):
    rv = start(conn, product, **NO_CHANGE)
    orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2")
    v2 = engine.get_decision(conn, product, 2)
    assert v2["verdict"] == "GO" and v2["decision_text"] == DECISION["decision_text"]
    assert (v2["baseline_numerator"], v2["baseline_denominator"]) == (148, 1000)
    assert v2["criteria"] == {"operator": ">=", "threshold": 0.12}
    assert "baseline 15.0% (150/1000) -> 14.8% (148/1000)" in v2["change_summary"]
    assert "confirm" in v2["change_summary"]
    assert audit.list_log(conn, product, "REVIEW_APPROVED")[0]["detail"]["revised"] is False


def test_revision_can_replace_or_remove_criteria(conn, product):
    a = start(conn, product)
    orch.approve_review(conn, a["id"], "Boss", "APPROVE v2",
                        revision={**REVISION, "criteria": {"operator": ">=", "threshold": 0.08}})
    assert engine.get_decision(conn, product)["criteria"] == {"operator": ">=", "threshold": 0.08}
    b = start(conn, product, numerator=95, window_start="2026-12-01", window_end="2026-12-30")
    orch.approve_review(conn, b["id"], "Boss", "APPROVE v3",
                        revision={**REVISION, "verdict": "KEEP", "criteria": None})
    assert engine.get_decision(conn, product)["criteria"] is None


@pytest.mark.parametrize("bad", [
    {**REVISION, "verdict": "MAYBE"},
    {**REVISION, "decision_text": " "},
    {**REVISION, "rationale": ""},
    {**REVISION, "criteria": {"operator": "!=", "threshold": 1}},
    {**REVISION, "criteria": {"operator": ">=", "threshold": "high"}},
])
def test_invalid_revision_rejected(conn, product, bad):
    rv = start(conn, product)
    with pytest.raises(service.InvalidApproval):
        orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2", revision=bad)
    assert versions(conn, product) == 1 and orch.get_review(conn, rv["id"])["status"] == "PENDING"


# ======================= end-to-end: WARNING =======================
def test_e2e_warning_needs_explicit_acknowledgement(conn, product):
    rv = start(conn, product, **OVERLAP)
    with pytest.raises(service.WarningsNotAcknowledged):
        orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2", revision=REVISION)
    assert versions(conn, product) == 1
    orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2", acknowledge_warnings=True, revision=REVISION)
    assert versions(conn, product) == 2 and engine.get_decision(conn, product)["origin"] == "REVIEW"
    assert audit.list_log(conn, product, "APPROVAL_REFUSED")[0]["detail"]["reason"] == "WARNINGS_NOT_ACKNOWLEDGED"
    assert audit.list_log(conn, product, "REVIEW_APPROVED")[0]["detail"]["warnings_acknowledged"] is True


def test_acknowledgement_not_recorded_for_valid_evidence(conn, product):
    rv = start(conn, product, **NO_CHANGE)
    orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2", acknowledge_warnings=True)
    assert audit.list_log(conn, product, "REVIEW_APPROVED")[0]["detail"]["warnings_acknowledged"] is False


# ======================= end-to-end: BLOCKED =======================
@pytest.mark.parametrize("name", BLOCKERS)
def test_e2e_blocked_evidence_cannot_be_approved_then_recovers(conn, product, name):
    rv = start(conn, product, **BLOCKERS[name])
    with pytest.raises(service.EvidenceBlocked):
        orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2", acknowledge_warnings=True, revision=REVISION)
    assert versions(conn, product) == 1 and orch.get_review(conn, rv["id"])["status"] == "PENDING"
    refused = audit.list_log(conn, product, "APPROVAL_REFUSED")[0]
    assert refused["detail"]["reason"] == "EVIDENCE_BLOCKED" and refused["entity_id"] == rv["id"]

    rejected = orch.reject_review(conn, rv["id"], "Boss", "evidence galat tha")
    assert rejected["status"] == "REJECTED"
    # corrected evidence goes through as a brand-new review
    good = start(conn, product)
    orch.approve_review(conn, good["id"], "Boss", "APPROVE v2", revision=REVISION)
    assert versions(conn, product) == 2 and verify_chain(conn, product)["ok"]
    assert kinds(conn, product) == ["VERSION_CREATED", "REVIEW_CREATED", "APPROVAL_REFUSED", "REVIEW_REJECTED",
                                    "REVIEW_CREATED", "VERSION_CREATED", "REVIEW_APPROVED"]
    assert audit.list_log(conn, product, "REVIEW_REJECTED")[0]["detail"]["reason"] == "evidence galat tha"


def test_blocked_is_a_conflict_subtype(conn, product):
    rv = start(conn, product, **BLOCKERS["source"])
    with pytest.raises(service.Conflict):
        orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2")


# ======================= end-to-end: other routing =======================
def test_need_more_evidence_is_not_approvable(conn, product):
    rv = start(conn, product, **SMALL)
    with pytest.raises(service.InvalidApproval, match="NEED_MORE_EVIDENCE"):
        orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2", revision=REVISION)
    assert versions(conn, product) == 1
    assert audit.list_log(conn, product, "APPROVAL_REFUSED")[0]["detail"]["reason"] == "NOT_APPROVABLE"
    assert orch.reject_review(conn, rv["id"], "Boss")["status"] == "REJECTED"


def test_stale_review_cannot_be_approved(conn, product):
    first, second = start(conn, product), start(conn, product, by="Ravi")
    orch.approve_review(conn, first["id"], "Boss", "APPROVE v2", revision=REVISION)
    with pytest.raises(service.Conflict, match="aage badh"):
        orch.approve_review(conn, second["id"], "Boss", "APPROVE v3", revision=REVISION)
    assert versions(conn, product) == 2


def test_decided_review_cannot_be_decided_again(conn, product):
    rv = start(conn, product, **NO_CHANGE)
    orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2")
    with pytest.raises(service.Conflict):
        orch.approve_review(conn, rv["id"], "Boss", "APPROVE v3")
    with pytest.raises(service.Conflict):
        orch.reject_review(conn, rv["id"], "Boss")
    assert versions(conn, product) == 2 and kinds(conn, product).count("REVIEW_APPROVED") == 1


def test_explicit_approval_phrase_and_approver_required(conn, product):
    rv = start(conn, product, **NO_CHANGE)
    for approver, phrase in [("Boss", "yes"), ("Boss", "approve v2"), ("Boss", "APPROVE v3"), ("  ", "APPROVE v2")]:
        with pytest.raises(service.InvalidApproval):
            orch.approve_review(conn, rv["id"], approver, phrase)
    with pytest.raises(service.InvalidApproval):
        orch.reject_review(conn, rv["id"], " ")
    assert versions(conn, product) == 1
    assert "REVIEW_APPROVED" not in kinds(conn, product)


def test_unknown_ids(conn, product):
    with pytest.raises(service.NotFound):
        orch.get_review(conn, 999)
    with pytest.raises(service.NotFound):
        orch.approve_review(conn, 999, "Boss", "APPROVE v2")
    with pytest.raises(service.NotFound):
        orch.list_reviews(conn, 999)


def test_two_full_cycles_build_a_clean_chain(conn, product):
    a = start(conn, product)
    orch.approve_review(conn, a["id"], "Boss", "APPROVE v2",
                        revision={**REVISION, "verdict": "REVISED", "criteria": {"operator": ">=", "threshold": 0.08}})
    b = start(conn, product, numerator=40, window_start="2026-12-01", window_end="2026-12-30")
    assert b["base_version"] == 2 and b["result"]["comparison"]["baseline"]["rate"] == 0.09   # compared with v2, not v1
    assert b["result"]["recommendation"] == "REVISE_RECOMMENDED"
    orch.approve_review(conn, b["id"], "Boss2", "APPROVE v3", revision={**REVISION, "verdict": "HOLD"})
    assert [v["version"] for v in service.history(conn, product)] == [1, 2, 3]
    assert verify_chain(conn, product) == {"ok": True, "broken_at_version": None, "versions": 3}
    assert "9.0% (90/1000) -> 4.0% (40/1000)" in engine.get_decision(conn, product, 3)["change_summary"]
    assert kinds(conn, product).count("VERSION_CREATED") == 3
    assert [r["status"] for r in orch.list_reviews(conn, product)] == ["APPROVED", "APPROVED"]
    assert engine.diff_versions(conn, product, 1, 3)["changed_fields"]


def test_hash_chain_covers_review_id(conn, product):
    rv = start(conn, product, **NO_CHANGE)
    orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2")
    conn.execute("DROP TRIGGER decision_versions_no_update")        # tamper outside the app
    conn.execute("UPDATE decision_versions SET review_id=99 WHERE version=2")
    assert verify_chain(conn, product)["ok"] is False


def test_existing_draft_flow_untouched(conn, product):
    d = engine.create_draft(conn, product, "Asha", {**BASELINE, "verdict": "REVISED", "decision_text": "x",
                                                    "rationale": "y", "baseline_numerator": 90, "baseline_denominator": 1000,
                                                    "window_start": "2026-11-01", "window_end": "2026-11-30", "criteria": None})
    engine.approve_draft(conn, d["id"], "Boss", "APPROVE v2")
    assert engine.get_decision(conn, product)["origin"] == "HUMAN_DRAFT"


# ======================= migration =======================
def test_old_database_is_migrated(tmp_path):
    path = str(tmp_path / "old.db")
    c = connect(path)
    pid = service.create_product_with_decision(c, "P", copy.deepcopy(DECISION), approved_by="Boss")["product_id"]
    # rewind audit_log to the previous schema: event_type CHECK that rejects review events
    c.executescript("""
        DROP TRIGGER audit_log_no_update; DROP TRIGGER audit_log_no_delete; DROP INDEX idx_audit_product;
        ALTER TABLE audit_log RENAME TO audit_log_new;
        CREATE TABLE audit_log (
            id INTEGER PRIMARY KEY AUTOINCREMENT, created_at TEXT NOT NULL,
            event_type TEXT NOT NULL CHECK (event_type IN ('VERSION_CREATED','DRAFT_APPROVED','DRAFT_REJECTED',
                'PROPOSAL_APPROVED','PROPOSAL_REJECTED','APPROVAL_REFUSED')),
            product_id INTEGER NOT NULL REFERENCES products(id), actor TEXT NOT NULL, entity_type TEXT NOT NULL,
            entity_id INTEGER, version INTEGER, detail_json TEXT NOT NULL DEFAULT '{}');
        INSERT INTO audit_log SELECT * FROM audit_log_new; DROP TABLE audit_log_new;
    """)
    with pytest.raises(sqlite3.IntegrityError):
        audit.record(c, "REVIEW_CREATED", pid, "x", "review", 1)
    c.close()

    c = connect(path)                                                 # migration runs here
    assert [e["event_type"] for e in audit.list_log(c, pid)] == ["VERSION_CREATED"]       # row preserved
    with c:
        audit.record(c, "REVIEW_CREATED", pid, "x", "review", 1)
    assert len(audit.list_log(c, pid)) == 2
    with pytest.raises(sqlite3.DatabaseError):                        # triggers back
        c.execute("DELETE FROM audit_log")
    assert verify_chain(c, pid)["ok"]
    c.close()


# ======================= HTTP end-to-end =======================
@pytest.fixture
def client(conn):
    app.dependency_overrides[get_conn] = lambda: conn
    yield TestClient(app)
    app.dependency_overrides.clear()


def submit(client, pid, **over):
    return client.post(f"/products/{pid}/reviews", json={**ev(**over), "submitted_by": "Asha"})


def approve(client, rid, version=2, **extra):
    return client.post(f"/reviews/{rid}/approve", json={"approver": "Boss", "confirm": f"APPROVE v{version}", **extra})


def test_http_e2e_valid(client, product):
    r = submit(client, product)
    assert r.status_code == 201
    rv = r.json()
    assert rv["validation_status"] == "VALID" and rv["gate"] == "ALLOW" and rv["status"] == "PENDING"
    assert rv["result"]["recommendation"] == "REVISE_RECOMMENDED" and rv["result"]["calculation"]["significant"]
    assert client.get(f"/products/{product}/decision").json()["version"] == 1      # nothing changed yet

    assert approve(client, rv["id"]).status_code == 422                            # revision required
    ok = approve(client, rv["id"], revision=REVISION)
    assert ok.status_code == 200 and ok.json()["new_version"] == 2

    v = client.get(f"/products/{product}/decision").json()
    assert v["version"] == 2 and v["origin"] == "REVIEW" and v["approved_by"] == "Boss" and v["review_id"] == rv["id"]
    assert v["criteria"] == {"operator": ">=", "threshold": 0.12} and "GO -> REVERSED" in v["change_summary"]
    assert client.get(f"/reviews/{rv['id']}").json()["status"] == "APPROVED"
    assert client.get(f"/products/{product}/diff", params={"from_version": 1, "to_version": 2}).json()["changed_fields"]
    log = client.get(f"/products/{product}/audit-log").json()["events"]
    assert [e["event_type"] for e in log] == ["VERSION_CREATED", "REVIEW_CREATED", "APPROVAL_REFUSED",
                                              "VERSION_CREATED", "REVIEW_APPROVED"]
    assert client.get(f"/products/{product}/audit-log", params={"event_type": "REVIEW_APPROVED"}).json()["events"][0]["actor"] == "Boss"


def test_http_revision_without_criteria_keeps_existing_criteria(client, product):
    rid = submit(client, product).json()["id"]
    assert approve(client, rid, revision=REVISION).status_code == 200
    assert client.get(f"/products/{product}/decision").json()["criteria"] == {"operator": ">=", "threshold": 0.12}


def test_http_e2e_warning(client, product):
    rv = submit(client, product, **OVERLAP).json()
    assert rv["validation_status"] == "WARNING" and rv["gate"] == "NEEDS_ACKNOWLEDGEMENT"
    r = approve(client, rv["id"], revision=REVISION)
    assert r.status_code == 422 and "acknowledge_warnings" in r.json()["detail"]
    assert approve(client, rv["id"], revision=REVISION, acknowledge_warnings=False).status_code == 422
    assert client.get(f"/products/{product}/decision").json()["version"] == 1
    assert approve(client, rv["id"], revision=REVISION, acknowledge_warnings=True).status_code == 200
    assert client.get(f"/products/{product}/decision").json()["version"] == 2


@pytest.mark.parametrize("name", BLOCKERS)
def test_http_e2e_blocked(client, product, name):
    rv = submit(client, product, **BLOCKERS[name]).json()
    assert rv["validation_status"] == "BLOCKED" and rv["gate"] == "BLOCKED"
    r = approve(client, rv["id"], revision=REVISION, acknowledge_warnings=True)
    assert r.status_code == 409 and "BLOCKED" in r.json()["detail"]
    assert client.get(f"/products/{product}/decision").json()["version"] == 1
    assert client.post(f"/reviews/{rv['id']}/reject", json={"reviewer": "Boss", "reason": "galat"}).json()["status"] == "REJECTED"
    kinds_ = [e["event_type"] for e in client.get(f"/products/{product}/audit-log").json()["events"]]
    assert kinds_ == ["VERSION_CREATED", "REVIEW_CREATED", "APPROVAL_REFUSED", "REVIEW_REJECTED"]


def test_http_source_omitted_entirely_is_blocked(client, product):
    body = {**ev(), "submitted_by": "Asha"}
    del body["source"]
    r = client.post(f"/products/{product}/reviews", json=body)
    assert r.status_code == 201 and r.json()["validation_status"] == "BLOCKED"


def test_http_no_change_rebaselines(client, product):
    rid = submit(client, product, **NO_CHANGE).json()["id"]
    assert approve(client, rid).status_code == 200
    v = client.get(f"/products/{product}/decision").json()
    assert v["verdict"] == "GO" and v["baseline_numerator"] == 148


def test_http_need_more_evidence_and_wrong_phrase(client, product):
    small = submit(client, product, **SMALL).json()
    assert small["result"]["recommendation"] == "NEED_MORE_EVIDENCE"
    assert approve(client, small["id"], revision=REVISION).status_code == 422
    ok = submit(client, product, **NO_CHANGE).json()
    assert approve(client, ok["id"], version=5).status_code == 422
    assert client.get(f"/products/{product}/decision").json()["version"] == 1


def test_http_stale_and_double_decisions(client, product):
    a, b = submit(client, product, **NO_CHANGE).json(), submit(client, product, **NO_CHANGE).json()
    assert approve(client, a["id"]).status_code == 200
    assert approve(client, a["id"], version=3).status_code == 409
    assert approve(client, b["id"], version=3).status_code == 409
    assert client.post(f"/reviews/{a['id']}/reject", json={"reviewer": "Boss"}).status_code == 409


def test_http_listing_and_errors(client, product):
    submit(client, product, **NO_CHANGE)
    submit(client, product)
    assert [r["status"] for r in client.get(f"/products/{product}/reviews").json()["reviews"]] == ["PENDING", "PENDING"]
    assert client.get(f"/products/{product}/reviews", params={"status": "APPROVED"}).json()["reviews"] == []
    assert client.get(f"/products/{product}/reviews", params={"status": "NOPE"}).status_code == 422
    assert submit(client, 999).status_code == 404
    assert client.get("/reviews/999").status_code == 404
    assert client.get("/products/999/reviews").status_code == 404
    assert client.post("/reviews/999/approve", json={"approver": "B", "confirm": "x"}).status_code == 404
    bad = {**ev(), "submitted_by": "Asha"}
    del bad["cohort"]
    assert client.post(f"/products/{product}/reviews", json=bad).status_code == 422
    assert client.post(f"/products/{product}/reviews", json={**ev(), "submitted_by": ""}).status_code == 422
    rid = submit(client, product).json()["id"]
    assert approve(client, rid, revision={"verdict": "MAYBE"}).status_code == 422
    assert approve(client, rid, revision={"verdict": "HOLD", "decision_text": " ", "rationale": "r"}).status_code == 422
