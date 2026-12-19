"""Decision Review Orchestrator: new evidence for an existing decision, end to end.

    submit evidence -> validate -> compare with approved decision -> calculate -> structured result
        -> gate (VALID / WARNING / BLOCKED) -> explicit approval -> new immutable version -> audit

Pure code. No LLM: every number and every routing decision here is deterministic.
A decision version is created ONLY by approve_review(); starting a review changes nothing.

Gate (same rule as draft approval):
  VALID    -> approval allowed
  WARNING  -> approval only with acknowledge_warnings=True
  BLOCKED  -> approval refused, no override (reject the review, resubmit corrected evidence)
Approvable only when the recommendation is NO_CHANGE or REVISE_RECOMMENDED.
"""
import json

from . import audit, config, intelligence
from .calculations import compute_change
from .contradictions import detect_contradictions
from .db import latest_version, now
from .decision_engine import OPERATORS
from .evidence_validation import BLOCKED, VALID, WARN, validate_evidence
from .service import (METRIC_FIELDS, VERDICTS, AlreadyDecided, Conflict, EvidenceBlocked, InvalidApproval, NotFound,
                      StaleVersion, WarningsNotAcknowledged, _insert_version, describe_change)

APPROVABLE = {"NO_CHANGE", "REVISE_RECOMMENDED"}
_COMPARABILITY = {VALID: "COMPARABLE", WARN: "PARTIAL"}
_REQUIRED = [*METRIC_FIELDS, "numerator", "denominator"]


# ---------- the review result (pure) ----------
def gate_for(validation_status: str) -> str:
    return {BLOCKED: "BLOCKED", WARN: "NEEDS_ACKNOWLEDGEMENT"}.get(validation_status, "ALLOW")


def build_result(decision: dict, ev: dict, validation: dict) -> dict:
    """Compare evidence with the approved decision. Calculation and contradictions are skipped when
    the evidence is BLOCKED: numbers from evidence that is not about the same thing mean nothing."""
    status = validation["status"]
    base_rate = decision["baseline_numerator"] / decision["baseline_denominator"]
    result = {
        "base_version": decision["version"],
        "evidence_status": status,
        "issues": validation["issues"],
        "comparison": {
            "baseline": {"version": decision["version"], "verdict": decision["verdict"], "rate": base_rate,
                         "numerator": decision["baseline_numerator"], "denominator": decision["baseline_denominator"],
                         "window": [decision["window_start"], decision["window_end"]]},
            "evidence": {"numerator": ev["numerator"], "denominator": ev["denominator"],
                         "rate": ev["numerator"] / ev["denominator"] if status != BLOCKED else None,
                         "window": [ev["window_start"], ev["window_end"]]},
        },
        "calculation": None, "contradictions": None,
        "gate": gate_for(status),
    }
    if status == BLOCKED:
        result["calculation_skipped"] = "Evidence BLOCKED hai: numbers compare nahi kiye."
        result["recommendation"] = "FIX_EVIDENCE"
        result["summary"] = "BLOCKED: evidence usable nahi hai (" + ", ".join(i["code"] for i in validation["issues"] if i["severity"] == "BLOCKING") + ")."
        return result

    calc = compute_change(decision["baseline_numerator"], decision["baseline_denominator"],
                          ev["numerator"], ev["denominator"], config.MIN_N)
    contra = detect_contradictions(decision, calc, _COMPARABILITY[status])
    serious = [i for i in contra["items"] if i["severity"] in ("HIGH", "MEDIUM")]
    result["calculation"], result["contradictions"] = calc, contra
    if calc["small_sample"]:
        result["recommendation"] = "NEED_MORE_EVIDENCE"
    elif serious:
        result["recommendation"] = "REVISE_RECOMMENDED"
    else:
        result["recommendation"] = "NO_CHANGE"
    result["summary"] = (f"{status}: rate {calc['baseline_rate']:.1%} -> {calc['evidence_rate']:.1%} "
                         f"({calc['absolute_change_pp']:+.2f} pp, p={calc['p_value']:.3g}, "
                         f"{'significant' if calc['significant'] else 'not significant'}). "
                         f"Contradictions: {len(serious)}. Recommendation: {result['recommendation']}.")
    return result


# ---------- persistence ----------
def _present(r) -> dict:
    d = dict(r)
    d["issues"] = json.loads(d.pop("issues_json"))
    d["result"] = json.loads(d.pop("result_json"))
    d["gate"] = d["result"]["gate"]
    return d


def start_review(conn, product_id: int, submitted_by: str, ev: dict) -> dict:
    """Accept new evidence for a product's current approved decision. Stores the validated, calculated
    review (even if BLOCKED, flagged). Does NOT change any decision."""
    if not submitted_by.strip():
        raise InvalidApproval("submitted_by ka naam zaroori hai")
    if not conn.execute("SELECT 1 FROM products WHERE id=?", (product_id,)).fetchone():
        raise NotFound("product not found")
    missing = [k for k in _REQUIRED if k not in ev]
    if missing:
        raise ValueError("missing fields: " + ", ".join(missing))
    decision = dict(latest_version(conn, product_id))
    validation = validate_evidence(decision, {**ev, "source": ev.get("source", "")}, window_mode="successor")
    result = build_result(decision, ev, validation)
    extra = ev if validation["status"] != BLOCKED else None            # BLOCKED evidence is not a usable data point
    trend = intelligence.analyze_trend(intelligence.collect_observations(conn, product_id, extra))
    result["intelligence"] = intelligence.assess(decision, {**ev, "source": str(ev.get("source") or "")},
                                                 validation, result, trend)
    by = submitted_by.strip()
    with conn:
        rid = conn.execute(
            """INSERT INTO decision_reviews(product_id, base_version, submitted_by, source, metric_name, definition,
               numerator_def, denominator_def, cohort, window_start, window_end, numerator, denominator, notes,
               validation_status, issues_json, result_json, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (product_id, decision["version"], by, str(ev.get("source") or "").strip(), *[ev[k] for k in METRIC_FIELDS],
             ev["numerator"], ev["denominator"], ev.get("notes", ""), validation["status"],
             json.dumps(validation["issues"]), json.dumps(result), now()),
        ).lastrowid
        audit.record(conn, "REVIEW_CREATED", product_id, by, "review", rid, None,
                     {"base_version": decision["version"], "evidence_status": validation["status"],
                      "recommendation": result["recommendation"], "gate": result["gate"],
                      "issue_codes": [i["code"] for i in validation["issues"]],
                      "intelligence": intelligence.snapshot(result["intelligence"])})
    return get_review(conn, rid)


def get_review(conn, review_id: int) -> dict:
    r = conn.execute("SELECT * FROM decision_reviews WHERE id=?", (review_id,)).fetchone()
    if not r:
        raise NotFound("review not found")
    return _present(r)


def list_reviews(conn, product_id: int, status: str | None = None) -> list[dict]:
    if not conn.execute("SELECT 1 FROM products WHERE id=?", (product_id,)).fetchone():
        raise NotFound("product not found")
    q, args = "SELECT * FROM decision_reviews WHERE product_id=?", [product_id]
    if status:
        q, args = q + " AND status=?", args + [status]
    return [_present(r) for r in conn.execute(q + " ORDER BY id", args)]


# ---------- approve / reject: the only write paths for reviews ----------
def _validate_revision(rev: dict) -> None:
    if rev.get("verdict") not in VERDICTS:
        raise InvalidApproval(f"revision.verdict must be one of {sorted(VERDICTS)}")
    for f in ("decision_text", "rationale"):
        if not str(rev.get(f, "")).strip():
            raise InvalidApproval(f"revision.{f} khaali nahi ho sakta")
    c = rev.get("criteria")
    if c and (c.get("operator") not in OPERATORS or not isinstance(c.get("threshold"), (int, float))):
        raise InvalidApproval(f"revision.criteria mein operator {sorted(OPERATORS)} aur numeric threshold chahiye")


def _refuse(conn, rv, approver, reason):
    with conn:
        audit.record(conn, "APPROVAL_REFUSED", rv["product_id"], approver.strip(), "review", rv["id"], None,
                     {"reason": reason, "evidence_status": rv["validation_status"],
                      "recommendation": rv["result"]["recommendation"],
                      "issue_codes": [i["code"] for i in rv["issues"]],
                      "intelligence": intelligence.snapshot(rv["result"].get("intelligence"))})


def approve_review(conn, review_id: int, approver: str, confirm: str,
                   acknowledge_warnings: bool = False, revision: dict | None = None) -> dict:
    """revision = {verdict, decision_text, rationale, criteria?}. Required when the recommendation is
    REVISE_RECOMMENDED; optional for NO_CHANGE (omitted = keep verdict/text/criteria, re-baseline on the evidence)."""
    rv = get_review(conn, review_id)
    if not approver.strip():
        raise InvalidApproval("approver ka naam zaroori hai")
    if rv["status"] != "PENDING":
        raise AlreadyDecided(f"review already {rv['status']}")
    latest = latest_version(conn, rv["product_id"])
    if latest["version"] != rv["base_version"]:
        raise StaleVersion("Decision ka version aage badh chuka hai; naya review banao.")
    if rv["gate"] == "BLOCKED":
        _refuse(conn, rv, approver, "EVIDENCE_BLOCKED")
        raise EvidenceBlocked("Evidence BLOCKED hai: approval nahi ho sakta. Review reject karke sahi evidence se naya review banao.")
    if rv["gate"] == "NEEDS_ACKNOWLEDGEMENT" and not acknowledge_warnings:
        _refuse(conn, rv, approver, "WARNINGS_NOT_ACKNOWLEDGED")
        raise WarningsNotAcknowledged("Evidence mein WARNING hai: approve karne ke liye acknowledge_warnings=true se explicitly maano.")
    rec = rv["result"]["recommendation"]
    if rec not in APPROVABLE:
        _refuse(conn, rv, approver, "NOT_APPROVABLE")
        raise InvalidApproval(f"Recommendation {rec} approve nahi hoti; naya evidence lao ya reject karo.")
    if rec == "REVISE_RECOMMENDED" and not revision:
        _refuse(conn, rv, approver, "REVISION_REQUIRED")
        raise InvalidApproval("Evidence decision se takrata hai: approve karne ke liye revision (verdict, decision_text, rationale) do.")
    if revision:
        _validate_revision(revision)
    expected = f"APPROVE v{latest['version'] + 1}"
    if confirm.strip() != expected:
        raise InvalidApproval(f"Explicit approval ke liye confirm mein exactly '{expected}' likho.")

    new = {
        "verdict": revision["verdict"] if revision else latest["verdict"],
        "decision_text": revision["decision_text"] if revision else latest["decision_text"],
        **{k: latest[k] for k in METRIC_FIELDS},                      # same metric, canonical wording
        "window_start": rv["window_start"], "window_end": rv["window_end"],
        "baseline_numerator": rv["numerator"], "baseline_denominator": rv["denominator"],
        "criteria": (revision.get("criteria") if revision and "criteria" in revision
                     else json.loads(latest["criteria_json"]) if latest["criteria_json"] else None),
    }
    reason = revision["rationale"] if revision else f"Review #{review_id}: evidence current decision ko confirm karta hai."
    version = latest["version"] + 1
    with conn:   # new version + review status + audit rows in one transaction, or nothing
        _insert_version(conn, rv["product_id"], version, new, json.loads(latest["evidence_ids_json"]),
                        None, None, approver.strip(), prev_hash=latest["content_hash"],
                        change_summary=describe_change(latest, new, reason), review_id=review_id)
        conn.execute("UPDATE decision_reviews SET status='APPROVED', decided_by=?, decided_at=?, approved_version=? WHERE id=?",
                     (approver.strip(), now(), version, review_id))
        audit.record(conn, "REVIEW_APPROVED", rv["product_id"], approver.strip(), "review", review_id, version,
                     {"evidence_status": rv["validation_status"], "recommendation": rec,
                      "warnings_acknowledged": rv["gate"] == "NEEDS_ACKNOWLEDGEMENT" and acknowledge_warnings,
                      "revised": bool(revision),
                      "intelligence": intelligence.snapshot(rv["result"].get("intelligence"))})
    return {"product_id": rv["product_id"], "review_id": review_id, "new_version": version}


def reject_review(conn, review_id: int, reviewer: str, reason: str = "") -> dict:
    rv = get_review(conn, review_id)
    if not reviewer.strip():
        raise InvalidApproval("reviewer ka naam zaroori hai")
    if rv["status"] != "PENDING":
        raise AlreadyDecided(f"review already {rv['status']}")
    with conn:
        conn.execute("UPDATE decision_reviews SET status='REJECTED', decided_by=?, decided_at=? WHERE id=?",
                     (reviewer.strip(), now(), review_id))
        audit.record(conn, "REVIEW_REJECTED", rv["product_id"], reviewer.strip(), "review", review_id, None,
                     {"base_version": rv["base_version"], "evidence_status": rv["validation_status"],
                      "reason": reason.strip(),
                      "intelligence": intelligence.snapshot(rv["result"].get("intelligence"))})
    return get_review(conn, review_id)


def get_intelligence(conn, review_id: int) -> dict:
    """The intelligence block frozen into the review at creation time."""
    intel = get_review(conn, review_id)["result"].get("intelligence")
    if not intel:
        raise NotFound("review has no intelligence block (created before the intelligence layer)")
    return intel


def product_trend(conn, product_id: int) -> dict:
    """Trend over everything measured so far for this product (read-only, computed from stored data)."""
    if not conn.execute("SELECT 1 FROM products WHERE id=?", (product_id,)).fetchone():
        raise NotFound("product not found")
    return intelligence.analyze_trend(intelligence.collect_observations(conn, product_id))
