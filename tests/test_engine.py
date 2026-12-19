"""Deterministic engine: calculations, comparability validation, contradictions."""
import copy

import pytest

from app.calculations import compute_change
from app.contradictions import detect_contradictions
from app.validation import validate_comparability
from conftest import BASELINE, DECISION


# ---------- calculations ----------
def test_change_basic():
    c = compute_change(100, 1000, 150, 1000, min_n=100)
    assert c["baseline_rate"] == pytest.approx(0.10)
    assert c["evidence_rate"] == pytest.approx(0.15)
    assert c["absolute_change_pp"] == pytest.approx(5.0)
    assert c["relative_change_pct"] == pytest.approx(50.0)
    assert c["direction"] == "up"
    assert c["significant"] is True
    assert c["ci95_diff_pp"][0] < 5.0 < c["ci95_diff_pp"][1]


def test_change_known_pvalue():
    # 10/100 vs 20/100 -> z ~ 1.98, p ~ 0.0477
    c = compute_change(10, 100, 20, 100, min_n=50)
    assert c["z"] == pytest.approx(1.980, abs=0.01)
    assert c["p_value"] == pytest.approx(0.0477, abs=0.002)


def test_identical_rates_not_significant():
    c = compute_change(50, 500, 100, 1000, min_n=100)
    assert c["direction"] == "flat" and c["p_value"] == pytest.approx(1.0) and not c["significant"]


def test_small_sample_flag():
    assert compute_change(5, 50, 6, 50, min_n=100)["small_sample"] is True
    assert compute_change(50, 500, 60, 500, min_n=100)["small_sample"] is False


def test_zero_baseline_relative_change_none():
    assert compute_change(0, 100, 5, 100, min_n=10)["relative_change_pct"] is None


@pytest.mark.parametrize("args", [(1, 0, 1, 10), (11, 10, 1, 10), (-1, 10, 1, 10)])
def test_invalid_counts_raise(args):
    with pytest.raises(ValueError):
        compute_change(*args, min_n=10)


# ---------- validation ----------
def ev(**over):
    e = dict(BASELINE, window_start="2026-11-01", window_end="2026-11-30")
    e.update(over)
    return e


def test_comparable():
    r = validate_comparability(BASELINE, ev())
    assert r["comparability"] == "COMPARABLE" and r["issues"] == []


def test_whitespace_and_case_ignored():
    r = validate_comparability(BASELINE, ev(cohort="  Self-Serve   NEW signups "))
    assert r["comparability"] == "COMPARABLE"


@pytest.mark.parametrize("field,code", [
    ("metric_name", "METRIC_NAME_MISMATCH"),
    ("definition", "DEFINITION_MISMATCH"),
    ("numerator_def", "NUMERATOR_DEF_MISMATCH"),
    ("denominator_def", "DENOMINATOR_DEF_MISMATCH"),
    ("cohort", "COHORT_MISMATCH"),
])
def test_mismatch_is_not_comparable(field, code):
    r = validate_comparability(BASELINE, ev(**{field: "something else entirely"}))
    assert r["comparability"] == "NOT_COMPARABLE"
    assert code in {i["code"] for i in r["issues"]}


def test_window_length_differs_is_partial():
    r = validate_comparability(BASELINE, ev(window_start="2026-11-24", window_end="2026-11-30"))
    assert r["comparability"] == "PARTIAL"
    assert "WINDOW_LENGTH_DIFFERS" in {i["code"] for i in r["issues"]}


def test_overlapping_windows_is_partial():
    r = validate_comparability(BASELINE, ev(window_start="2026-09-15", window_end="2026-10-14"))
    assert r["comparability"] == "PARTIAL"
    assert "WINDOWS_OVERLAP" in {i["code"] for i in r["issues"]}


@pytest.mark.parametrize("s,e", [("2026-13-01", "2026-13-30"), ("2026-11-30", "2026-11-01"), ("junk", "junk")])
def test_bad_window_is_not_comparable(s, e):
    r = validate_comparability(BASELINE, ev(window_start=s, window_end=e))
    assert r["comparability"] == "NOT_COMPARABLE"


# ---------- contradictions ----------
def decision_row(**over):
    import json
    d = copy.deepcopy(DECISION)
    d["criteria_json"] = json.dumps(d.pop("criteria"))
    d.update(over)
    return d


def test_go_decision_failing_criterion():
    calc = compute_change(150, 1000, 90, 1000, min_n=100)
    r = detect_contradictions(decision_row(), calc, "COMPARABLE")
    codes = {i["code"] for i in r["items"]}
    assert {"CRITERION_FAILED", "CRITERION_FLIPPED_TO_FAIL", "SIGNIFICANT_DROP"} <= codes
    assert r["reliable"] is True


def test_no_contradiction_when_evidence_supports_decision():
    calc = compute_change(150, 1000, 155, 1000, min_n=100)
    r = detect_contradictions(decision_row(), calc, "COMPARABLE")
    assert [i for i in r["items"] if i["severity"] == "HIGH"] == []


def test_no_go_decision_now_met():
    calc = compute_change(80, 1000, 150, 1000, min_n=100)
    r = detect_contradictions(decision_row(verdict="NO_GO"), calc, "COMPARABLE")
    assert "CRITERION_NOW_MET" in {i["code"] for i in r["items"]}


def test_not_comparable_marks_unreliable():
    calc = compute_change(150, 1000, 90, 1000, min_n=100)
    assert detect_contradictions(decision_row(), calc, "NOT_COMPARABLE")["reliable"] is False


def test_missing_criteria_is_reported_not_guessed():
    calc = compute_change(150, 1000, 90, 1000, min_n=100)
    r = detect_contradictions(decision_row(criteria_json=None), calc, "COMPARABLE")
    assert "NO_CRITERIA" in {i["code"] for i in r["items"]}
