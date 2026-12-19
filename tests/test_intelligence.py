"""Decision Intelligence Layer: statistics, findings, trend, confidence, severity, executive recommendation,
audit coverage. Unit, API and end-to-end tests."""
import copy
import json
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import audit, config
from app import decision_engine as engine
from app import intelligence as intel
from app import review as orch
from app import service
from app.api import app, get_conn
from app.calculations import trend_test, wilson_interval
from app.db import verify_chain
from conftest import DECISION, EVIDENCE

REVISION = dict(verdict="REVERSED", decision_text="Rollout roko.", rationale="Conversion gira.")


def ev(**over):
    d = copy.deepcopy(EVIDENCE)          # Nov 2026, 90/1000 vs baseline 150/1000, criterion >= 0.12
    d.update(over)
    return d


NO_CHANGE = dict(numerator=148)                                         # clean: CI wholly above the threshold
AT_RISK = dict(numerator=125)                                           # passes by point estimate, CI crosses 0.12
SMALL = dict(numerator=5, denominator=50)
OVERLAP = dict(window_start="2026-09-15", window_end="2026-10-14")
MONTHS = [("2026-10-01", "2026-10-31"), ("2026-11-01", "2026-11-30"), ("2026-12-01", "2026-12-30")]


def start(conn, pid, by="Asha", **over):
    return orch.start_review(conn, pid, by, ev(**over))


def intelligence_of(rv):
    return rv["result"]["intelligence"]


@pytest.fixture
def no_criteria_product(conn):
    d = {**copy.deepcopy(DECISION), "criteria": None}
    return service.create_product_with_decision(conn, "Pricing-NC", d, approved_by="Boss")["product_id"]


def step_down(conn, pid, numerators):
    """Review a falling series month by month, approving all but the last (no revision: each becomes the baseline)."""
    last = None
    for i, (n, (ws, we)) in enumerate(zip(numerators, MONTHS)):
        last = start(conn, pid, numerator=n, window_start=ws, window_end=we)
        if i < len(numerators) - 1:
            orch.approve_review(conn, last["id"], "Boss", f"APPROVE v{i + 2}")
    return last


# ======================= statistics =======================
def test_wilson_interval_known_values():
    lo, hi = wilson_interval(90, 1000)
    assert lo == pytest.approx(0.0738, abs=1e-4) and hi == pytest.approx(0.1093, abs=1e-4)
    assert wilson_interval(0, 50)[0] == pytest.approx(0.0, abs=1e-12)
    assert wilson_interval(50, 50)[1] == pytest.approx(1.0, abs=1e-12)
    assert wilson_interval(5, 50)[0] < 0.10 < wilson_interval(5, 50)[1]


@pytest.mark.parametrize("k,n", [(1, 0), (-1, 10), (11, 10)])
def test_wilson_rejects_bad_counts(k, n):
    with pytest.raises(ValueError):
        wilson_interval(k, n)


def test_trend_test_detects_falling_rate():
    t = trend_test([(150, 1000), (140, 1000), (90, 1000)])
    assert t["z"] == pytest.approx(-4.034, abs=1e-3) and t["significant"] and t["p_value"] < 1e-4


def test_trend_test_rising_and_flat():
    assert trend_test([(90, 1000), (120, 1000), (150, 1000)])["z"] > 0
    assert not trend_test([(100, 1000), (101, 1000), (99, 1000)])["significant"]


def test_trend_test_degenerate_and_invalid():
    assert trend_test([(0, 100), (0, 100), (0, 100)]) == {"z": None, "p_value": 1.0, "significant": False}
    with pytest.raises(ValueError):
        trend_test([(1, 10), (2, 10)])
    with pytest.raises(ValueError):
        trend_test([(1, 10), (2, 0), (3, 10)])


# ======================= trend analysis =======================
def obs(label, ws, we, n, d=1000):
    return dict(label=label, window_start=ws, window_end=we, numerator=n, denominator=d)


SERIES = [obs("a", "2026-09-01", "2026-09-30", 150), obs("b", "2026-10-01", "2026-10-31", 140),
          obs("c", "2026-11-01", "2026-11-30", 90)]


def test_trend_declining():
    t = intel.analyze_trend(SERIES)
    assert t["direction"] == "DECLINING" and t["reliable"] and t["significant"] and t["n_points"] == 3
    assert t["slope_pp_per_period"] == pytest.approx(-3.0) and t["consecutive_declines"] == 2
    assert [p["label"] for p in t["points"]] == ["a", "b", "c"]


def test_trend_improving():
    t = intel.analyze_trend([obs("a", "2026-09-01", "2026-09-30", 90), obs("b", "2026-10-01", "2026-10-31", 120),
                             obs("c", "2026-11-01", "2026-11-30", 150)])
    assert t["direction"] == "IMPROVING" and t["consecutive_improvements"] == 2 and t["consecutive_declines"] == 0


def test_trend_stable():
    t = intel.analyze_trend([obs("a", "2026-09-01", "2026-09-30", 100), obs("b", "2026-10-01", "2026-10-31", 102),
                             obs("c", "2026-11-01", "2026-11-30", 99)])
    assert t["direction"] == "STABLE" and not t["significant"]


def test_trend_needs_three_points():
    t = intel.analyze_trend(SERIES[:2])
    assert t["direction"] == "INSUFFICIENT_DATA" and not t["reliable"] and "3" in t["note"]
    assert intel.analyze_trend([])["n_points"] == 0


def test_trend_is_order_independent():
    assert intel.analyze_trend(list(reversed(SERIES)))["points"] == intel.analyze_trend(SERIES)["points"]


def test_trend_with_overlapping_windows_is_unreliable():
    t = intel.analyze_trend([obs("a", "2026-09-01", "2026-09-30", 150), obs("b", "2026-09-20", "2026-10-20", 140),
                             obs("c", "2026-11-01", "2026-11-30", 90)])
    assert t["overlapping_windows"] and not t["reliable"] and "independent" in t["note"]


def test_observations_dedupe_versions_and_reviews(conn, product):
    rv = start(conn, product, **NO_CHANGE)
    orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2")                # v2 baseline == this review's evidence
    assert [o["label"] for o in intel.collect_observations(conn, product)] == ["v1", "v2"]


def test_observations_skip_blocked_and_rejected(conn, product):
    start(conn, product, cohort="enterprise")                               # BLOCKED
    rejected = start(conn, product, **NO_CHANGE)
    orch.reject_review(conn, rejected["id"], "Boss")
    assert [o["label"] for o in intel.collect_observations(conn, product)] == ["v1"]
    pending = start(conn, product, numerator=120)
    assert [o["label"] for o in intel.collect_observations(conn, product)] == ["v1", f"review#{pending['id']}"]


# ======================= findings & severity =======================
def codes(i):
    return {f["code"] for f in i["findings"]}


def test_confident_criterion_failure_is_critical(conn, product):
    i = intelligence_of(start(conn, product))
    assert {"CRITERION_FAILED_CONFIDENTLY", "CRITERION_FAILED", "SIGNIFICANT_DROP"} <= codes(i)
    assert i["severity"]["level"] == "CRITICAL" and i["severity"]["drivers"] == ["CRITERION_FAILED_CONFIDENTLY"]
    assert {f["source"] for f in i["findings"]} == {"contradiction_engine", "intelligence"}


def test_unclear_failure_is_high_not_critical(conn, product):
    i = intelligence_of(start(conn, product, numerator=110))                 # CI 9.2%..13.1% straddles 12%
    assert "CRITERION_FAILED_CONFIDENTLY" not in codes(i) and i["severity"]["level"] == "HIGH"


def test_criterion_at_risk_is_low(conn, product):
    rv = start(conn, product, **AT_RISK)
    i = intelligence_of(rv)
    assert codes(i) == {"CRITERION_AT_RISK"} and i["severity"]["level"] == "LOW"
    assert rv["result"]["recommendation"] == "NO_CHANGE"


def test_clean_evidence_has_no_findings(conn, product):
    i = intelligence_of(start(conn, product, **NO_CHANGE))
    assert i["findings"] == [] and i["severity"]["level"] == "NONE" and i["severity"]["drivers"] == []


def test_negative_decision_now_confidently_passing_is_high(conn):
    d = {**copy.deepcopy(DECISION), "verdict": "NO_GO", "baseline_numerator": 80}
    pid = service.create_product_with_decision(conn, "Held", d, approved_by="Boss")["product_id"]
    i = intelligence_of(start(conn, pid, numerator=200))                     # CI 17.6%..22.6% wholly above 12%
    assert {"CRITERION_PASSED_CONFIDENTLY", "CRITERION_NOW_MET", "SIGNIFICANT_RISE"} <= codes(i)
    assert i["severity"]["level"] == "HIGH"


def test_small_sample_caps_severity_at_medium(conn, product):
    i = intelligence_of(start(conn, product, **SMALL))
    assert any(f["severity"] == "HIGH" for f in i["findings"])
    assert i["severity"]["level"] == "MEDIUM" and i["severity"]["caps_applied"] == ["SMALL_SAMPLE"]


def test_warning_evidence_caps_critical_at_high(conn, product):
    rv = start(conn, product, **OVERLAP)
    i = intelligence_of(rv)
    assert rv["validation_status"] == "WARNING" and "CRITERION_FAILED_CONFIDENTLY" in codes(i)
    assert i["severity"]["level"] == "HIGH" and i["severity"]["caps_applied"] == ["WARNING_EVIDENCE"]


def test_blocked_evidence_is_unassessed(conn, product):
    i = intelligence_of(start(conn, product, cohort="enterprise"))
    assert i["findings"] == [] and i["severity"]["level"] == "UNASSESSED" and i["severity"]["reason"]
    assert i["confidence"]["score"] == 0.0 and i["confidence"]["label"] == "NONE"
    assert i["executive_recommendation"]["action"] == "FIX_EVIDENCE"


def test_classify_severity_rules():
    f = lambda sev: {"code": sev, "severity": sev}
    assert intel.classify_severity([], "VALID", False)["level"] == "NONE"
    assert intel.classify_severity([f("INFO")], "VALID", False)["level"] == "NONE"          # INFO never raises the level
    assert intel.classify_severity([f("LOW"), f("MEDIUM")], "VALID", False)["level"] == "MEDIUM"
    assert intel.classify_severity([f("CRITICAL"), f("LOW")], "VALID", False) == {
        "level": "CRITICAL", "drivers": ["CRITICAL"], "caps_applied": [], "reason": None}
    assert intel.classify_severity([f("CRITICAL")], "VALID", True)["level"] == "MEDIUM"
    both = intel.classify_severity([f("CRITICAL")], "WARNING", True)
    assert both["level"] == "MEDIUM" and both["caps_applied"] == ["SMALL_SAMPLE"]
    assert intel.classify_severity([f("MEDIUM")], "WARNING", False)["caps_applied"] == []   # cap not needed
    assert intel.classify_severity([f("HIGH")], "BLOCKED", False)["level"] == "UNASSESSED"


def test_trend_against_decision_findings():
    base = {"verdict": "GO", "criteria_json": None}
    result = {"contradictions": {"items": []}}
    e = {"numerator": 100, "denominator": 1000}
    down = {"reliable": True, "direction": "DECLINING", "n_points": 4, "slope_pp_per_period": -2.0}
    up = {"reliable": True, "direction": "IMPROVING", "n_points": 4, "slope_pp_per_period": 2.0}
    assert [f["code"] for f in intel.build_findings(base, e, result, down)] == ["TREND_AGAINST_DECISION"]
    assert intel.build_findings(base, e, result, up) == []                                   # improving fits a GO
    assert [f["code"] for f in intel.build_findings({**base, "verdict": "NO_GO"}, e, result, up)] == ["TREND_AGAINST_DECISION"]
    assert intel.build_findings(base, e, result, {**down, "reliable": False}) == []          # unreliable trend is ignored


# ======================= confidence =======================
CALC = {"baseline_n": 250, "evidence_n": 250, "significant": False, "p_value": 0.5, "ci95_diff_pp": [-4.0, 4.0],
        "direction": "flat"}
NO_TREND = {"reliable": False, "direction": "INSUFFICIENT_DATA"}


@pytest.fixture
def min_n_100(monkeypatch):
    monkeypatch.setattr(config, "MIN_N", 100)


def test_confidence_formula_exact(min_n_100):
    c = intel.confidence_score("VALID", [], CALC, NO_TREND)
    # sample = sqrt(250/1000) = 0.5 ; clarity = 1 - 4/10 = 0.6 ; 1.0 * (0.25 + 0.30) = 0.55
    assert c["score"] == 55.0 and c["label"] == "MEDIUM" and c["method"] == "heuristic"
    assert c["components"]["sample_size"] == 0.5 and c["components"]["signal_clarity"] == 0.6


def test_confidence_warning_lowers_score(min_n_100):
    w = [{"severity": "WARNING"}]
    assert intel.confidence_score("WARNING", w, CALC, NO_TREND)["score"] == 44.0          # quality 0.8
    assert intel.confidence_score("WARNING", w * 5, CALC, NO_TREND)["components"]["data_quality"] == 0.4   # floor


def test_confidence_trend_modifier(min_n_100):
    calc = {**CALC, "direction": "down"}
    sup = intel.confidence_score("VALID", [], calc, {"reliable": True, "direction": "DECLINING"})
    con = intel.confidence_score("VALID", [], calc, {"reliable": True, "direction": "IMPROVING"})
    unrel = intel.confidence_score("VALID", [], calc, {"reliable": False, "direction": "DECLINING"})
    assert (sup["score"], con["score"], unrel["score"]) == (60.0, 45.0, 55.0)
    assert sup["components"]["trend_agreement"] == "SUPPORTS" and con["components"]["trend_agreement"] == "CONFLICTS"


def test_confidence_grows_with_sample_and_is_capped(min_n_100):
    small = intel.confidence_score("VALID", [], {**CALC, "baseline_n": 60, "evidence_n": 60}, NO_TREND)["score"]
    big = intel.confidence_score("VALID", [], {**CALC, "baseline_n": 900, "evidence_n": 900}, NO_TREND)["score"]
    assert small < 55.0 < big
    strong = {**CALC, "baseline_n": 5000, "evidence_n": 5000, "significant": True, "p_value": 1e-9}
    assert intel.confidence_score("VALID", [], strong, NO_TREND)["score"] == 95.0         # never claims certainty


def test_confidence_labels(min_n_100):
    high = {**CALC, "baseline_n": 900, "evidence_n": 900, "significant": True, "p_value": 0.001}
    assert intel.confidence_score("VALID", [], high, NO_TREND)["label"] == "HIGH"
    assert intel.confidence_score("VALID", [], {**CALC, "baseline_n": 60, "evidence_n": 60}, NO_TREND)["label"] == "LOW"


def test_review_confidence_is_attached(conn, product):
    c = intelligence_of(start(conn, product))["confidence"]
    assert c["score"] == 95.0 and c["label"] == "HIGH" and len(c["explanation"]) == 4


# ======================= executive recommendation =======================
def exec_of(rv):
    return intelligence_of(rv)["executive_recommendation"]


def test_executive_revise_decision(conn, product):
    ex = exec_of(start(conn, product))
    assert ex["action"] == "REVISE_DECISION" and ex["urgency"] == "IMMEDIATE" and ex["requires_human_approval"] is True
    assert ex["headline"].startswith("Verdict:") and "severity CRITICAL" in ex["headline"]
    r = ex["rationale"]
    assert set(r) == {"facts", "calculations", "assumptions", "caveats", "drivers"}        # facts / calcs / assumptions kept apart
    assert any("9.0% (90/1000)" in f for f in r["facts"]) and any("15.0% (150/1000)" in f for f in r["facts"])
    assert any("-6.00 pp" in c and "-40.0% relative" in c for c in r["calculations"])
    assert any("p = " in c for c in r["calculations"]) and r["assumptions"] and r["drivers"]
    assert ex["light_humour"] == "" and ex["next_steps"]


def test_executive_numbers_match_the_engine(conn, product):
    rv = start(conn, product)
    calc = rv["result"]["calculation"]
    text = " ".join(exec_of(rv)["rationale"]["calculations"])
    assert f"{calc['absolute_change_pp']:+.2f} pp" in text and f"{calc['p_value']:.3g}" in text


def test_executive_continue_with_light_humour_only_when_clean(conn, product):
    clean = exec_of(start(conn, product, **NO_CHANGE))
    assert clean["action"] == "CONTINUE" and clean["urgency"] == "ROUTINE" and clean["light_humour"]
    risky = exec_of(start(conn, product, **AT_RISK))
    assert risky["action"] == "CONTINUE" and risky["light_humour"] == ""                  # severity LOW: no jokes


def test_executive_collect_more_evidence(conn, product):
    ex = exec_of(start(conn, product, **SMALL))
    assert ex["action"] == "COLLECT_MORE_EVIDENCE" and ex["urgency"] == "SCHEDULED"
    assert any("Sample chhota" in c for c in ex["rationale"]["caveats"])


def test_executive_fix_evidence(conn, product):
    ex = exec_of(start(conn, product, source=""))
    assert ex["action"] == "FIX_EVIDENCE" and ex["urgency"] == "ROUTINE" and ex["light_humour"] == ""
    assert any("Source nahi diya" in c for c in ex["rationale"]["caveats"])


def test_executive_warning_caveats_are_surfaced(conn, product):
    ex = exec_of(start(conn, product, **OVERLAP))
    assert any("overlap" in c.lower() for c in ex["rationale"]["caveats"])
    assert any("Severity cap" in c for c in ex["rationale"]["caveats"])


def test_executive_monitor_closely_on_trend(conn, no_criteria_product):
    rv = step_down(conn, no_criteria_product, [138, 126, 114])
    i = intelligence_of(rv)
    assert rv["result"]["recommendation"] == "NO_CHANGE"                     # engine alone sees nothing wrong ...
    assert i["trend"]["direction"] == "DECLINING" and i["trend"]["n_points"] == 4 and i["trend"]["reliable"]
    assert "TREND_AGAINST_DECISION" in codes(i) and i["severity"]["level"] == "MEDIUM"
    ex = i["executive_recommendation"]                                       # ... the intelligence layer does
    assert ex["action"] == "MONITOR_CLOSELY" and ex["urgency"] == "SCHEDULED"
    assert any("Trend (4 measurements): DECLINING" in c for c in ex["rationale"]["calculations"])


def test_intelligence_is_advisory_only(conn, product):
    """A CRITICAL finding does not change gates: approval rules are exactly as before."""
    rv = start(conn, product)
    assert rv["gate"] == "ALLOW" and rv["result"]["recommendation"] == "REVISE_RECOMMENDED"
    with pytest.raises(service.InvalidApproval):                              # still needs a revision
        orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2")
    warn = start(conn, product, **OVERLAP)
    with pytest.raises(service.WarningsNotAcknowledged):
        orch.approve_review(conn, warn["id"], "Boss", "APPROVE v2", revision=REVISION)


# ======================= audit coverage =======================
SNAP_KEYS = {"severity", "confidence_score", "confidence_label", "executive_action", "urgency", "trend_direction",
             "finding_codes"}


def test_snapshot_shape(conn, product):
    s = intel.snapshot(intelligence_of(start(conn, product)))
    assert set(s) == SNAP_KEYS and s["severity"] == "CRITICAL" and s["executive_action"] == "REVISE_DECISION"
    assert intel.snapshot(None) == {}


def test_review_created_audit_carries_intelligence(conn, product):
    rv = start(conn, product)
    e = audit.list_log(conn, product, "REVIEW_CREATED")[0]
    assert e["detail"]["intelligence"] == intel.snapshot(intelligence_of(rv))
    assert e["detail"]["intelligence"]["trend_direction"] == "INSUFFICIENT_DATA"


def test_every_review_decision_event_carries_intelligence(conn, product):
    a = start(conn, product)
    with pytest.raises(service.InvalidApproval):
        orch.approve_review(conn, a["id"], "Boss", "APPROVE v2")                   # refused: revision required
    orch.approve_review(conn, a["id"], "Boss", "APPROVE v2", revision=REVISION)
    b = start(conn, product, numerator=95, window_start="2026-12-01", window_end="2026-12-30")
    orch.reject_review(conn, b["id"], "Boss", "nahi chahiye")
    for kind in ("APPROVAL_REFUSED", "REVIEW_APPROVED", "REVIEW_REJECTED"):
        [e] = audit.list_log(conn, product, kind)
        assert set(e["detail"]["intelligence"]) == SNAP_KEYS, kind
    approved = audit.list_log(conn, product, "REVIEW_APPROVED")[0]["detail"]["intelligence"]
    assert approved == intel.snapshot(orch.get_intelligence(conn, a["id"]))


def test_intelligence_is_frozen_with_the_review(conn, product):
    rv = start(conn, product)
    before = orch.get_intelligence(conn, rv["id"])
    start(conn, product, **NO_CHANGE)                                               # more data arrives later ...
    assert orch.get_intelligence(conn, rv["id"]) == before                          # ... the stored assessment does not move
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE decision_reviews SET result_json='{}' WHERE id=?", (rv["id"],))


def test_review_from_before_the_layer_still_works(conn, product):
    rv = start(conn, product, **NO_CHANGE)
    row = dict(conn.execute("SELECT * FROM decision_reviews WHERE id=?", (rv["id"],)).fetchone())
    result = json.loads(row["result_json"])
    del result["intelligence"]
    row.update(id=None, result_json=json.dumps(result))
    cols = list(row)
    conn.execute(f"INSERT INTO decision_reviews({','.join(cols)}) VALUES ({','.join('?' * len(cols))})", list(row.values()))
    old_id = conn.execute("SELECT MAX(id) FROM decision_reviews").fetchone()[0]
    with pytest.raises(service.NotFound, match="before the intelligence layer"):
        orch.get_intelligence(conn, old_id)
    orch.approve_review(conn, old_id, "Boss", "APPROVE v2")                         # approval does not need it
    assert audit.list_log(conn, product, "REVIEW_APPROVED")[0]["detail"]["intelligence"] == {}


def test_reconcile_clean_across_all_paths(conn, product):
    d = engine.create_draft(conn, product, "Asha", {
        **{k: DECISION[k] for k in ("metric_name", "definition", "numerator_def", "denominator_def", "cohort")},
        "verdict": "REVISED", "decision_text": "x", "rationale": "y", "baseline_numerator": 120, "baseline_denominator": 1000,
        "window_start": "2026-10-01", "window_end": "2026-10-31", "criteria": None})
    engine.approve_draft(conn, d["id"], "Boss", "APPROVE v2")
    rv = start(conn, product, **NO_CHANGE)
    orch.approve_review(conn, rv["id"], "Boss", "APPROVE v3")
    orch.reject_review(conn, start(conn, product)["id"], "Boss")
    got = audit.reconcile(conn, product)
    assert got["ok"] and got["missing"] == []
    assert got["checked"] == {"versions": 3, "reviews": 2, "drafts": 1, "proposals": 0}


def test_reconcile_detects_removed_audit_rows(conn, product):
    rv = start(conn, product, **NO_CHANGE)
    orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2")
    assert audit.reconcile(conn, product)["ok"]
    conn.execute("DROP TRIGGER audit_log_no_delete")                                 # tampering outside the app
    conn.execute("DELETE FROM audit_log WHERE event_type='REVIEW_APPROVED'")
    conn.execute("DELETE FROM audit_log WHERE event_type='VERSION_CREATED' AND version=2")
    got = audit.reconcile(conn, product)
    assert not got["ok"] and set(got["missing"]) == {"REVIEW_APPROVED for review 1", "VERSION_CREATED for version 2"}


def test_reconcile_detects_hash_mismatch(conn, product):
    rv = start(conn, product, **NO_CHANGE)
    orch.approve_review(conn, rv["id"], "Boss", "APPROVE v2")
    conn.execute("DROP TRIGGER audit_log_no_update")
    conn.execute("UPDATE audit_log SET detail_json='{\"content_hash\": \"deadbeef\"}' "
                 "WHERE event_type='VERSION_CREATED' AND version=2")
    assert audit.reconcile(conn, product)["missing"] == ["VERSION_CREATED for version 2"]


def test_reconcile_covers_proposals(conn, product):
    from conftest import run_pipeline
    _, _, proposal = run_pipeline(conn, product)
    service.reject(conn, proposal["id"], "Boss")
    got = audit.reconcile(conn, product)
    assert got["checked"]["proposals"] == 1 and got["ok"]


# ======================= end to end =======================
def test_e2e_four_cycles_of_decline(conn, no_criteria_product):
    pid = no_criteria_product
    r1 = start(conn, pid, numerator=138, window_start="2026-10-01", window_end="2026-10-31")
    assert intelligence_of(r1)["trend"]["direction"] == "INSUFFICIENT_DATA"           # 2 points: v1 + this
    orch.approve_review(conn, r1["id"], "Boss", "APPROVE v2")
    r2 = start(conn, pid, numerator=126, window_start="2026-11-01", window_end="2026-11-30")
    assert intelligence_of(r2)["trend"]["n_points"] == 3 and intelligence_of(r2)["trend"]["direction"] == "STABLE"
    assert intelligence_of(r2)["executive_recommendation"]["action"] == "CONTINUE"
    orch.approve_review(conn, r2["id"], "Boss", "APPROVE v3")
    r3 = start(conn, pid, numerator=114, window_start="2026-12-01", window_end="2026-12-30")
    i3 = intelligence_of(r3)
    assert i3["trend"]["direction"] == "DECLINING" and i3["trend"]["consecutive_declines"] == 3
    assert i3["executive_recommendation"]["action"] == "MONITOR_CLOSELY" and i3["severity"]["level"] == "MEDIUM"
    orch.approve_review(conn, r3["id"], "Boss", "APPROVE v4")

    assert verify_chain(conn, pid) == {"ok": True, "broken_at_version": None, "versions": 4}
    assert [e["detail"]["intelligence"]["executive_action"] for e in audit.list_log(conn, pid, "REVIEW_APPROVED")] == [
        "CONTINUE", "CONTINUE", "MONITOR_CLOSELY"]
    assert audit.list_log(conn, pid, "REVIEW_CREATED")[-1]["detail"]["intelligence"]["trend_direction"] == "DECLINING"
    assert audit.reconcile(conn, pid) == {"product_id": pid, "ok": True, "missing": [],
                                          "checked": {"versions": 4, "reviews": 3, "drafts": 0, "proposals": 0}}
    assert orch.product_trend(conn, pid)["direction"] == "DECLINING"


def test_e2e_blocked_then_corrected_evidence(conn, product):
    bad = start(conn, product, cohort="enterprise accounts")
    assert intelligence_of(bad)["severity"]["level"] == "UNASSESSED"
    assert intelligence_of(bad)["trend"]["n_points"] == 1                               # blocked evidence is no data point
    with pytest.raises(service.EvidenceBlocked):
        orch.approve_review(conn, bad["id"], "Boss", "APPROVE v2", revision=REVISION)
    orch.reject_review(conn, bad["id"], "Boss")
    good = start(conn, product)
    assert intelligence_of(good)["severity"]["level"] == "CRITICAL" and intelligence_of(good)["trend"]["n_points"] == 2
    orch.approve_review(conn, good["id"], "Boss", "APPROVE v2", revision=REVISION)
    assert [e["event_type"] for e in audit.list_log(conn, product)] == [
        "VERSION_CREATED", "REVIEW_CREATED", "APPROVAL_REFUSED", "REVIEW_REJECTED", "REVIEW_CREATED",
        "VERSION_CREATED", "REVIEW_APPROVED"]
    assert audit.reconcile(conn, product)["ok"]
    snaps = [e["detail"]["intelligence"]["severity"] for e in audit.list_log(conn, product)
             if "intelligence" in e["detail"]]
    assert snaps == ["UNASSESSED", "UNASSESSED", "UNASSESSED", "CRITICAL", "CRITICAL"]


# ======================= HTTP =======================
@pytest.fixture
def client(conn):
    app.dependency_overrides[get_conn] = lambda: conn
    yield TestClient(app)
    app.dependency_overrides.clear()


def submit(client, pid, **over):
    return client.post(f"/products/{pid}/reviews", json={**ev(**over), "submitted_by": "Asha"})


def test_http_review_contains_intelligence(client, product):
    rv = submit(client, product).json()
    i = rv["result"]["intelligence"]
    assert set(i) == {"version", "findings", "severity", "trend", "confidence", "executive_recommendation"}
    assert i["severity"]["level"] == "CRITICAL" and i["confidence"]["label"] == "HIGH"
    assert i["executive_recommendation"]["action"] == "REVISE_DECISION"
    assert rv["result"]["recommendation"] == "REVISE_RECOMMENDED"                      # existing fields untouched


def test_http_intelligence_endpoint(client, product):
    rv = submit(client, product).json()
    r = client.get(f"/reviews/{rv['id']}/intelligence")
    assert r.status_code == 200 and r.json() == rv["result"]["intelligence"]
    assert client.get("/reviews/999/intelligence").status_code == 404


def test_http_trend_endpoint(client, no_criteria_product):
    pid = no_criteria_product
    t = client.get(f"/products/{pid}/trend").json()
    assert t["direction"] == "INSUFFICIENT_DATA" and t["n_points"] == 1
    for i, (n, (ws, we)) in enumerate(zip([138, 126, 114], MONTHS)):
        rid = submit(client, pid, numerator=n, window_start=ws, window_end=we).json()["id"]
        assert client.post(f"/reviews/{rid}/approve", json={"approver": "Boss", "confirm": f"APPROVE v{i + 2}"}).status_code == 200
    t = client.get(f"/products/{pid}/trend").json()
    assert t["direction"] == "DECLINING" and t["n_points"] == 4 and t["reliable"]
    assert [round(p["rate"], 3) for p in t["points"]] == [0.15, 0.138, 0.126, 0.114]
    assert client.get("/products/999/trend").status_code == 404


def test_http_audit_check(client, product):
    rv = submit(client, product, **NO_CHANGE).json()
    client.post(f"/reviews/{rv['id']}/approve", json={"approver": "Boss", "confirm": "APPROVE v2"})
    r = client.get(f"/products/{product}/audit-check").json()
    assert r["ok"] and r["missing"] == [] and r["checked"]["versions"] == 2 and r["checked"]["reviews"] == 1
    assert client.get("/products/999/audit-check").status_code == 404


def test_http_e2e_intelligence_to_audit(client, product):
    rv = submit(client, product).json()
    assert client.post(f"/reviews/{rv['id']}/approve", json={"approver": "Boss", "confirm": "APPROVE v2"}).status_code == 422
    ok = client.post(f"/reviews/{rv['id']}/approve", json={
        "approver": "Boss", "confirm": "APPROVE v2",
        "revision": {"verdict": "REVERSED", "decision_text": "Roko.", "rationale": "Executive recommendation maani."}})
    assert ok.status_code == 200
    events = client.get(f"/products/{product}/audit-log").json()["events"]
    by_type = {e["event_type"]: e for e in events if "intelligence" in e["detail"]}
    assert set(by_type) == {"REVIEW_CREATED", "APPROVAL_REFUSED", "REVIEW_APPROVED"}
    assert all(e["detail"]["intelligence"]["executive_action"] == "REVISE_DECISION" for e in by_type.values())
    assert client.get(f"/products/{product}/audit-check").json()["ok"]
    v2 = client.get(f"/products/{product}/decision").json()
    assert v2["origin"] == "REVIEW" and v2["version"] == 2
