"""Guardrails (never invent evidence, forced caution) and the approval workflow (immutability)."""
import copy
import sqlite3

import pytest

from app import service
from app.db import verify_chain
from conftest import EVIDENCE, fake_proposer, run_pipeline


def count_versions(conn, pid):
    return conn.execute("SELECT COUNT(*) FROM decision_versions WHERE product_id=?", (pid,)).fetchone()[0]


# ---------- never invent evidence ----------
def test_invented_evidence_id_in_cited_is_rejected(conn, product):
    ev_id = service.submit_evidence(conn, product, copy.deepcopy(EVIDENCE))
    a = service.analyze(conn, ev_id)
    with pytest.raises(service.ProposalRejected):
        service.propose(conn, a["id"], fake_proposer(cited=[999]))
    assert conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0] == 0


def test_invented_evidence_id_in_fact_is_rejected(conn, product):
    ev_id = service.submit_evidence(conn, product, copy.deepcopy(EVIDENCE))
    a = service.analyze(conn, ev_id)
    with pytest.raises(service.ProposalRejected):
        service.propose(conn, a["id"], fake_proposer(fact_ev_id=42))


def test_calculations_come_from_engine_not_claude(conn, product):
    _, a, p = run_pipeline(conn, product)
    vals = {c["label"]: c["value"] for c in p["proposal"]["calculations"]}
    assert vals["Absolute change"] == "-6.00 pp"
    assert vals["Baseline rate"].startswith("0.1500")
    assert a["calc"]["absolute_change_pp"] == pytest.approx(-6.0)


# ---------- forced caution ----------
def test_not_comparable_cannot_produce_revise(conn, product):
    bad = dict(EVIDENCE, denominator_def="all visitors, including bots")
    _, a, p = run_pipeline(conn, product, evidence=bad, action="REVERSE")
    assert a["comparability"] == "NOT_COMPARABLE"
    assert p["action"] == "NEED_MORE_EVIDENCE"
    assert p["proposal"]["model_action"] == "REVERSE"
    assert p["proposal"]["guardrail_notes"]


def test_small_sample_forces_need_more_evidence(conn, product):
    small = dict(EVIDENCE, numerator=9, denominator=50)
    _, _, p = run_pipeline(conn, product, evidence=small, action="REVERSE")
    assert p["action"] == "NEED_MORE_EVIDENCE"


def test_insignificant_change_cannot_revise(conn, product):
    flat = dict(EVIDENCE, numerator=148, denominator=1000)
    _, a, p = run_pipeline(conn, product, evidence=flat, action="REVISE")
    assert not a["calc"]["significant"]
    assert p["action"] == "NEED_MORE_EVIDENCE"


def test_keep_with_high_contradiction_is_forced_down(conn, product):
    _, _, p = run_pipeline(conn, product, action="KEEP", text="same")
    assert p["action"] == "NEED_MORE_EVIDENCE"


def test_humour_only_when_low_stakes(conn, product):
    _, _, p = run_pipeline(conn, product, action="REVERSE", humour="Conversion ne chai pe chutti li.")
    assert p["proposal"]["light_humour"] == ""
    good = dict(EVIDENCE, numerator=152, denominator=1000)
    _, _, p2 = run_pipeline(conn, product, evidence=good, action="KEEP", text="same", humour="Sab shaant hai.")
    assert p2["action"] == "KEEP" and p2["proposal"]["light_humour"] == "Sab shaant hai."


def test_revise_needs_revised_text(conn, product):
    ev_id = service.submit_evidence(conn, product, copy.deepcopy(EVIDENCE))
    a = service.analyze(conn, ev_id)
    with pytest.raises(service.ProposalRejected):
        service.propose(conn, a["id"], fake_proposer(action="REVISE", text="  "))


# ---------- approval workflow ----------
def test_proposal_alone_never_changes_decision(conn, product):
    run_pipeline(conn, product)
    assert count_versions(conn, product) == 1


def test_approve_creates_new_immutable_version(conn, product):
    _, _, p = run_pipeline(conn, product, action="REVERSE")
    out = service.approve(conn, p["id"], "Reviewer", "APPROVE v2")
    assert out["new_version"] == 2
    h = service.history(conn, product)
    assert [v["version"] for v in h] == [1, 2]
    assert h[1]["verdict"] == "REVERSED" and h[1]["approved_by"] == "Reviewer"
    assert h[0]["decision_text"] == "Annual plan discount (20%) rollout karo."   # v1 untouched
    assert h[1]["prev_hash"] == h[0]["content_hash"]
    assert verify_chain(conn, product)["ok"]
    assert service.get_proposal(conn, p["id"])["status"] == "APPROVED"


@pytest.mark.parametrize("confirm", ["", "yes", "approve v2", "APPROVE v3", "APPROVE"])
def test_wrong_confirm_phrase_does_not_write(conn, product, confirm):
    _, _, p = run_pipeline(conn, product)
    with pytest.raises(service.InvalidApproval):
        service.approve(conn, p["id"], "Reviewer", confirm)
    assert count_versions(conn, product) == 1
    assert service.get_proposal(conn, p["id"])["status"] == "PENDING"


def test_missing_approver_does_not_write(conn, product):
    _, _, p = run_pipeline(conn, product)
    with pytest.raises(service.InvalidApproval):
        service.approve(conn, p["id"], "  ", "APPROVE v2")
    assert count_versions(conn, product) == 1


def test_need_more_evidence_is_not_approvable(conn, product):
    bad = dict(EVIDENCE, cohort="enterprise accounts")
    _, _, p = run_pipeline(conn, product, evidence=bad)
    with pytest.raises(service.InvalidApproval):
        service.approve(conn, p["id"], "Reviewer", "APPROVE v2")
    assert count_versions(conn, product) == 1


def test_double_approve_conflicts(conn, product):
    _, _, p = run_pipeline(conn, product)
    service.approve(conn, p["id"], "Reviewer", "APPROVE v2")
    with pytest.raises(service.Conflict):
        service.approve(conn, p["id"], "Reviewer", "APPROVE v3")
    assert count_versions(conn, product) == 2


def test_stale_proposal_conflicts_after_newer_version(conn, product):
    _, _, p1 = run_pipeline(conn, product)
    _, _, p2 = run_pipeline(conn, product)
    service.approve(conn, p1["id"], "Reviewer", "APPROVE v2")
    with pytest.raises(service.Conflict):
        service.approve(conn, p2["id"], "Reviewer", "APPROVE v3")


def test_reject_leaves_decision_unchanged(conn, product):
    _, _, p = run_pipeline(conn, product)
    r = service.reject(conn, p["id"], "Reviewer")
    assert r["status"] == "REJECTED" and count_versions(conn, product) == 1
    with pytest.raises(service.Conflict):
        service.approve(conn, p["id"], "Reviewer", "APPROVE v2")


def test_chain_across_three_versions(conn, product):
    # round 2 baseline is the approved v2 evidence (9%), so v3 needs a fresh window and a real change
    rounds = {2: EVIDENCE, 3: dict(EVIDENCE, window_start="2026-12-01", window_end="2026-12-30", numerator=40)}
    for expected, evidence in rounds.items():
        _, _, p = run_pipeline(conn, product, evidence=evidence)
        assert service.approve(conn, p["id"], "Reviewer", f"APPROVE v{expected}")["new_version"] == expected
    assert verify_chain(conn, product) == {"ok": True, "broken_at_version": None, "versions": 3}


# ---------- database-level immutability ----------
@pytest.mark.parametrize("sql", [
    "UPDATE decision_versions SET decision_text='hacked'",
    "DELETE FROM decision_versions",
])
def test_decision_versions_immutable(conn, product, sql):
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute(sql)


@pytest.mark.parametrize("sql", [
    "UPDATE evidence SET numerator=1", "DELETE FROM evidence",
    "UPDATE analyses SET comparability='COMPARABLE'", "DELETE FROM analyses",
])
def test_evidence_and_analyses_immutable(conn, product, sql):
    run_pipeline(conn, product)
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute(sql)


def test_proposal_content_frozen_and_status_moves_once(conn, product):
    _, _, p = run_pipeline(conn, product)
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE proposals SET proposal_json='{}' WHERE id=?", (p["id"],))
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE proposals SET action='KEEP' WHERE id=?", (p["id"],))
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM proposals")
    service.reject(conn, p["id"], "Reviewer")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE proposals SET status='APPROVED' WHERE id=?", (p["id"],))


def test_tampering_via_dropped_trigger_is_detected_by_hash_chain(conn, product):
    _, _, p = run_pipeline(conn, product)
    service.approve(conn, p["id"], "Reviewer", "APPROVE v2")
    conn.execute("DROP TRIGGER decision_versions_no_update")      # attacker bypasses the trigger...
    conn.execute("UPDATE decision_versions SET decision_text='edited' WHERE version=1")
    result = verify_chain(conn, product)                          # ...but the chain notices
    assert result["ok"] is False and result["broken_at_version"] == 1
