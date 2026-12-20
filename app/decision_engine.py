"""Core decision engine: create, read, version and approve product decisions.

Two ways a new version can appear, both gated by explicit approval:
  * an AI proposal      -> service.approve(...)           (needs evidence + analysis)
  * a human-authored draft -> decision_engine.approve_draft(...)   (this module)
Bootstrap (v1) lives in service.create_product_with_decision.

Reads never mutate anything. Versions are append-only (DB triggers + hash chain).
"""
import json
from datetime import date

from . import audit
from . import evidence_validation as evval
from .db import latest_version, now, verify_chain
from .service import (METRIC_FIELDS, VERDICTS, AlreadyDecided, Conflict, EvidenceBlocked, InvalidApproval, NotFound,
                      StaleVersion, WarningsNotAcknowledged, _insert_version, describe_change)

OPERATORS = {">=", ">", "<=", "<"}
DIFF_FIELDS = ["verdict", "decision_text", *METRIC_FIELDS, "baseline_numerator", "baseline_denominator", "criteria"]


# ---------- reads ----------
def _origin(conn, row) -> str:
    if row["proposal_id"] is not None:
        return "AI_PROPOSAL"
    if row["review_id"] is not None:
        return "REVIEW"
    if conn.execute("SELECT 1 FROM decision_drafts WHERE product_id=? AND approved_version=?",
                    (row["product_id"], row["version"])).fetchone():
        return "HUMAN_DRAFT"
    return "BOOTSTRAP"


def _present(conn, row) -> dict:
    d = dict(row)
    d["criteria"] = json.loads(d.pop("criteria_json")) if d["criteria_json"] else None
    d["evidence_ids"] = json.loads(d.pop("evidence_ids_json"))
    d["draft_evidence_ids"] = json.loads(d.pop("draft_evidence_ids_json"))
    d["baseline_rate"] = d["baseline_numerator"] / d["baseline_denominator"]
    d["origin"] = _origin(conn, row)
    return d


def list_products(conn) -> list[dict]:
    out = []
    for p in conn.execute("SELECT * FROM products ORDER BY id"):
        latest = latest_version(conn, p["id"])
        out.append({"product_id": p["id"], "name": p["name"], "created_at": p["created_at"],
                    "latest_version": latest["version"], "latest_verdict": latest["verdict"]})
    return out


def get_product(conn, product_id: int) -> dict:
    p = conn.execute("SELECT * FROM products WHERE id=?", (product_id,)).fetchone()
    if not p:
        raise NotFound("product not found")
    latest = latest_version(conn, product_id)
    return {
        "product_id": p["id"], "name": p["name"], "created_at": p["created_at"],
        "current": _present(conn, latest),
        "versions": latest["version"],
        "pending_drafts": conn.execute(
            "SELECT COUNT(*) FROM decision_drafts WHERE product_id=? AND status='PENDING'", (product_id,)).fetchone()[0],
        "pending_proposals": conn.execute(
            "SELECT COUNT(*) FROM proposals WHERE product_id=? AND status='PENDING'", (product_id,)).fetchone()[0],
        "chain": verify_chain(conn, product_id),
    }


def get_decision(conn, product_id: int, version: int | None = None) -> dict:
    """Latest approved decision, or a specific historical version."""
    if not conn.execute("SELECT 1 FROM products WHERE id=?", (product_id,)).fetchone():
        raise NotFound("product not found")
    row = latest_version(conn, product_id) if version is None else conn.execute(
        "SELECT * FROM decision_versions WHERE product_id=? AND version=?", (product_id, version)).fetchone()
    if not row:
        raise NotFound(f"version {version} not found")
    return _present(conn, row)


def diff_versions(conn, product_id: int, from_version: int, to_version: int) -> dict:
    a, b = get_decision(conn, product_id, from_version), get_decision(conn, product_id, to_version)
    changes = {f: {"from": a[f], "to": b[f]} for f in DIFF_FIELDS if a[f] != b[f]}
    return {"product_id": product_id, "from_version": from_version, "to_version": to_version,
            "changed_fields": sorted(changes), "changes": changes}


# ---------- create a human draft ----------
def _validate_draft(d: dict) -> None:
    if d["verdict"] not in VERDICTS:
        raise InvalidApproval(f"verdict must be one of {sorted(VERDICTS)}")
    for f in ("decision_text", "rationale", *METRIC_FIELDS):
        if not str(d.get(f, "")).strip():
            raise InvalidApproval(f"{f} khaali nahi ho sakta")
    try:
        s, e = date.fromisoformat(d["window_start"]), date.fromisoformat(d["window_end"])
    except ValueError:
        raise InvalidApproval("window dates ISO format (YYYY-MM-DD) mein do")
    if s > e:
        raise InvalidApproval("window_start, window_end se pehle hona chahiye")
    n, den = d["baseline_numerator"], d["baseline_denominator"]
    if den <= 0 or not (0 <= n <= den):
        raise InvalidApproval("baseline counts galat: 0 <= numerator <= denominator, denominator > 0")
    c = d.get("criteria")
    if c and (c.get("operator") not in OPERATORS or not isinstance(c.get("threshold"), (int, float))):
        raise InvalidApproval(f"criteria mein operator {sorted(OPERATORS)} aur numeric threshold chahiye")


def create_draft(conn, product_id: int, author: str, draft: dict) -> dict:
    """A proposed revision written by a human. Changes nothing until approved."""
    if not author.strip():
        raise InvalidApproval("author ka naam zaroori hai")
    if not conn.execute("SELECT 1 FROM products WHERE id=?", (product_id,)).fetchone():
        raise NotFound("product not found")
    _validate_draft(draft)
    base = latest_version(conn, product_id)
    with conn:
        did = conn.execute(
            """INSERT INTO decision_drafts(product_id, base_version, verdict, decision_text, rationale,
               metric_name, definition, numerator_def, denominator_def, cohort, window_start, window_end,
               baseline_numerator, baseline_denominator, criteria_json, author, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (product_id, base["version"], draft["verdict"], draft["decision_text"], draft["rationale"],
             *[draft[k] for k in METRIC_FIELDS], draft["baseline_numerator"], draft["baseline_denominator"],
             json.dumps(draft["criteria"], sort_keys=True) if draft.get("criteria") else None,
             author.strip(), now()),
        ).lastrowid
    return get_draft(conn, did)


def get_draft(conn, draft_id: int) -> dict:
    r = conn.execute("SELECT * FROM decision_drafts WHERE id=?", (draft_id,)).fetchone()
    if not r:
        raise NotFound("draft not found")
    d = dict(r)
    d["criteria"] = json.loads(d.pop("criteria_json")) if d["criteria_json"] else None
    return d


def list_drafts(conn, product_id: int, status: str | None = None) -> list[dict]:
    q, args = "SELECT id FROM decision_drafts WHERE product_id=?", [product_id]
    if status:
        q, args = q + " AND status=?", args + [status]
    return [get_draft(conn, r["id"]) for r in conn.execute(q + " ORDER BY id", args)]


# ---------- approve / reject: the only write paths for drafts ----------
def approval_gate(conn, draft_id: int) -> dict:
    """Can this draft be approved, given the validation status of its evidence?
      ALLOW                  evidence all VALID, or none attached
      NEEDS_ACKNOWLEDGEMENT  worst status is WARNING: approver must explicitly accept the warnings
      BLOCKED                at least one BLOCKED record: approval refused, no override
    Evidence is append-only, so a BLOCKED record stays; fix it by rejecting and writing a new draft."""
    summary = evval.list_evidence(conn, draft_id)
    overall = summary["overall_status"]
    decision = {"BLOCKED": "BLOCKED", "WARNING": "NEEDS_ACKNOWLEDGEMENT"}.get(overall, "ALLOW")
    flagged = [{"evidence_id": e["id"], "status": e["validation_status"],
                "codes": [i["code"] for i in e["issues"]]}
               for e in summary["evidence"] if e["validation_status"] != evval.VALID]
    return {"draft_id": draft_id, "evidence_status": overall, "decision": decision,
            "counts": summary["counts"], "flagged": flagged,
            "evidence_ids": [e["id"] for e in summary["evidence"]]}


def _refuse(conn, d, approver, reason, gate):
    with conn:
        audit.record(conn, "APPROVAL_REFUSED", d["product_id"], approver.strip(), "draft", d["id"], None,
                     {"reason": reason, "evidence_status": gate["evidence_status"], "flagged": gate["flagged"]})


def approve_draft(conn, draft_id: int, approver: str, confirm: str, acknowledge_warnings: bool = False) -> dict:
    d = get_draft(conn, draft_id)
    if not approver.strip():
        raise InvalidApproval("approver ka naam zaroori hai")
    if d["status"] != "PENDING":
        raise AlreadyDecided(f"draft already {d['status']}")
    latest = latest_version(conn, d["product_id"])
    if latest["version"] != d["base_version"]:
        raise StaleVersion("Decision ka version aage badh chuka hai; naya draft banao.")
    gate = approval_gate(conn, draft_id)
    if gate["decision"] == "BLOCKED":
        _refuse(conn, d, approver, "EVIDENCE_BLOCKED", gate)
        raise EvidenceBlocked("Evidence BLOCKED hai: approval nahi ho sakta. Draft reject karke sahi evidence ke saath naya draft banao.")
    if gate["decision"] == "NEEDS_ACKNOWLEDGEMENT" and not acknowledge_warnings:
        _refuse(conn, d, approver, "WARNINGS_NOT_ACKNOWLEDGED", gate)
        raise WarningsNotAcknowledged("Evidence mein WARNING hai: approve karne ke liye acknowledge_warnings=true se explicitly maano.")
    expected = f"APPROVE v{latest['version'] + 1}"
    if confirm.strip() != expected:
        raise InvalidApproval(f"Explicit approval ke liye confirm mein exactly '{expected}' likho.")

    new = {k: d[k] for k in ("verdict", "decision_text", *METRIC_FIELDS, "baseline_numerator",
                             "baseline_denominator", "criteria")}
    with conn:   # new version + draft status + audit rows in one transaction, or nothing
        _insert_version(conn, d["product_id"], latest["version"] + 1, new,
                        json.loads(latest["evidence_ids_json"]), None, None, approver.strip(),
                        prev_hash=latest["content_hash"],
                        change_summary=describe_change(latest, new, d["rationale"]),
                        draft_evidence_ids=gate["evidence_ids"])
        conn.execute("UPDATE decision_drafts SET status='APPROVED', decided_by=?, decided_at=?, approved_version=? WHERE id=?",
                     (approver.strip(), now(), latest["version"] + 1, draft_id))
        audit.record(conn, "DRAFT_APPROVED", d["product_id"], approver.strip(), "draft", draft_id,
                     latest["version"] + 1,
                     {"evidence_status": gate["evidence_status"], "draft_evidence_ids": gate["evidence_ids"],
                      "warnings_acknowledged": gate["decision"] == "NEEDS_ACKNOWLEDGEMENT" and acknowledge_warnings})
    return {"product_id": d["product_id"], "new_version": latest["version"] + 1}


def reject_draft(conn, draft_id: int, reviewer: str) -> dict:
    d = get_draft(conn, draft_id)
    if not reviewer.strip():
        raise InvalidApproval("reviewer ka naam zaroori hai")
    if d["status"] != "PENDING":
        raise AlreadyDecided(f"draft already {d['status']}")
    with conn:
        conn.execute("UPDATE decision_drafts SET status='REJECTED', decided_by=?, decided_at=? WHERE id=?",
                     (reviewer.strip(), now(), draft_id))
        audit.record(conn, "DRAFT_REJECTED", d["product_id"], reviewer.strip(), "draft", draft_id, None,
                     {"base_version": d["base_version"]})
    return get_draft(conn, draft_id)
