"""Workflow + guardrails. The ONLY module that writes decision_versions."""
import json
import sqlite3

from . import audit, config
from .agent import ProposalDraft, ProposerUnavailable, build_context
from .calculations import compute_change
from .contradictions import detect_contradictions
from .db import compute_hash, latest_version, now
from .hardening import context as request_context
from .hardening import outputguard, promptdefense, redaction
from .validation import validate_comparability

METRIC_FIELDS = ["metric_name", "definition", "numerator_def", "denominator_def", "cohort", "window_start", "window_end"]
VERDICTS = {"GO", "NO_GO", "HOLD", "KEEP", "REVISED", "REVERSED"}


class NotFound(Exception): ...
class Conflict(Exception): ...            # base version moved / proposal already decided
class InvalidApproval(Exception): ...     # wrong confirm phrase, missing approver, not approvable
class ProposalRejected(Exception): ...    # LLM output failed a guardrail (e.g. invented evidence id)
class EvidenceBlocked(Conflict): ...      # draft has BLOCKED evidence: approval refused (409)
class AlreadyDecided(Conflict): ...       # draft / review / proposal was already approved or rejected
class StaleVersion(Conflict): ...         # the decision moved on since this draft / review / analysis was made
class WarningsNotAcknowledged(InvalidApproval): ...   # WARNING evidence needs explicit acknowledgement (422)


# ---------- products & decisions ----------
def _rate(n, d) -> str:
    return f"{n / d:.1%} ({n}/{d})"


def describe_change(prev, new: dict, reason: str = "") -> str:
    """Plain-text summary of what a new version changes. Generated from the data, never by the LLM."""
    if prev is None:
        text = f"Initial decision: {new['verdict']}, baseline {_rate(new['baseline_numerator'], new['baseline_denominator'])}"
    else:
        parts = []
        if prev["verdict"] != new["verdict"]:
            parts.append(f"verdict {prev['verdict']} -> {new['verdict']}")
        if prev["decision_text"] != new["decision_text"]:
            parts.append("decision text updated")
        if (prev["baseline_numerator"], prev["baseline_denominator"]) != (new["baseline_numerator"], new["baseline_denominator"]):
            parts.append(f"baseline {_rate(prev['baseline_numerator'], prev['baseline_denominator'])}"
                         f" -> {_rate(new['baseline_numerator'], new['baseline_denominator'])}")
        if (prev["window_start"], prev["window_end"]) != (new["window_start"], new["window_end"]):
            parts.append(f"window {prev['window_start']}..{prev['window_end']} -> {new['window_start']}..{new['window_end']}")
        defs = [f for f in METRIC_FIELDS[:5] if prev[f] != new[f]]
        if defs:
            parts.append("metric definition changed: " + ", ".join(defs))
        old_c = json.loads(prev["criteria_json"]) if prev["criteria_json"] else None
        if old_c != (new.get("criteria") or None):
            parts.append(f"criteria {old_c} -> {new.get('criteria')}")
        text = "; ".join(parts) or "no field changes"
    return text + (f". Reason: {reason.strip()}" if reason.strip() else "")


def create_product_with_decision(conn, name: str, decision: dict, approved_by: str) -> dict:
    """Bootstrap version 1. A human states the initial decision; it is stored as approved by them."""
    if not approved_by.strip():
        raise InvalidApproval("approved_by is required")
    if decision["verdict"] not in VERDICTS:
        raise InvalidApproval(f"verdict must be one of {sorted(VERDICTS)}")
    try:
        with conn:
            pid = conn.execute("INSERT INTO products(name, created_at) VALUES (?,?)", (name, now())).lastrowid
            _insert_version(conn, pid, 1, decision, [], None, None, approved_by, prev_hash="",
                            change_summary=describe_change(None, decision))
    except sqlite3.IntegrityError as e:
        if "products.name" in str(e):
            raise Conflict("a product with this name already exists") from None
        raise
    return {"product_id": pid, "version": 1}


def _insert_version(conn, product_id, version, d, evidence_ids, analysis_id, proposal_id, approved_by, prev_hash,
                    change_summary="", draft_evidence_ids=(), review_id=None):
    rec = {
        "product_id": product_id, "version": version, "verdict": d["verdict"],
        "decision_text": d["decision_text"],
        **{k: d[k] for k in METRIC_FIELDS},
        "baseline_numerator": d["baseline_numerator"], "baseline_denominator": d["baseline_denominator"],
        "criteria_json": json.dumps(d["criteria"], sort_keys=True) if d.get("criteria") else None,
        "evidence_ids_json": json.dumps(sorted(evidence_ids)),
        "draft_evidence_ids_json": json.dumps(sorted(draft_evidence_ids)),
        "change_summary": change_summary,
        "review_id": review_id,
        "analysis_id": analysis_id, "proposal_id": proposal_id,
        "approved_by": approved_by, "approved_at": now(), "prev_hash": prev_hash,
    }
    rec["content_hash"] = compute_hash(rec)
    cols = ",".join(rec)
    conn.execute(f"INSERT INTO decision_versions({cols}) VALUES ({','.join('?' * len(rec))})", list(rec.values()))
    audit.record(conn, "VERSION_CREATED", product_id, approved_by, "decision_version", None, version,
                 {"change_summary": change_summary, "evidence_ids": sorted(evidence_ids),
                  "draft_evidence_ids": sorted(draft_evidence_ids), "review_id": review_id,
                  "content_hash": rec["content_hash"]})
    return rec


# ---------- evidence ----------
def submit_evidence(conn, product_id: int, ev: dict) -> int:
    if not conn.execute("SELECT 1 FROM products WHERE id=?", (product_id,)).fetchone():
        raise NotFound("product not found")
    with conn:
        return conn.execute(
            """INSERT INTO evidence(product_id, metric_name, definition, numerator_def, denominator_def, cohort,
               window_start, window_end, numerator, denominator, source, notes, created_at)
               VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (product_id, *[ev[k] for k in METRIC_FIELDS], ev["numerator"], ev["denominator"],
             ev["source"], ev.get("notes", ""), now()),
        ).lastrowid


# ---------- analysis (deterministic) ----------
def analyze(conn, evidence_id: int) -> dict:
    ev = conn.execute("SELECT * FROM evidence WHERE id=?", (evidence_id,)).fetchone()
    if not ev:
        raise NotFound("evidence not found")
    base = latest_version(conn, ev["product_id"])
    check = validate_comparability(dict(base), dict(ev))
    calc = compute_change(base["baseline_numerator"], base["baseline_denominator"],
                          ev["numerator"], ev["denominator"], config.MIN_N)
    contra = detect_contradictions(dict(base), calc, check["comparability"])
    with conn:
        aid = conn.execute(
            """INSERT INTO analyses(product_id, evidence_id, base_version_id, comparability, issues_json,
               calc_json, contradictions_json, created_at) VALUES (?,?,?,?,?,?,?,?)""",
            (ev["product_id"], evidence_id, base["id"], check["comparability"], json.dumps(check["issues"]),
             json.dumps(calc), json.dumps(contra), now()),
        ).lastrowid
    return get_analysis(conn, aid)


def get_analysis(conn, analysis_id: int) -> dict:
    r = conn.execute("SELECT * FROM analyses WHERE id=?", (analysis_id,)).fetchone()
    if not r:
        raise NotFound("analysis not found")
    return {
        "id": r["id"], "product_id": r["product_id"], "evidence_id": r["evidence_id"],
        "base_version_id": r["base_version_id"], "comparability": r["comparability"],
        "issues": json.loads(r["issues_json"]), "calc": json.loads(r["calc_json"]),
        "contradictions": json.loads(r["contradictions_json"]), "created_at": r["created_at"],
    }


# ---------- proposal (LLM + guardrails) ----------
def apply_guardrails(draft: ProposalDraft, analysis: dict, allowed_evidence_ids: set[int]) -> tuple[dict, list[str]]:
    """Returns (final proposal dict, notes). Raises ProposalRejected for invented evidence."""
    notes = []
    cited = set(draft.evidence_ids_cited) | {f.evidence_id for f in draft.facts if f.evidence_id is not None}
    bad = cited - allowed_evidence_ids
    if bad:
        raise ProposalRejected(f"Claude ne aise evidence ids cite kiye jo exist nahi karte: {sorted(bad)}")

    action = draft.action
    calc, contra = analysis["calc"], analysis["contradictions"]
    high = [c for c in contra["items"] if c["severity"] == "HIGH"]

    def force(reason: str):
        nonlocal action
        if action != "NEED_MORE_EVIDENCE":
            notes.append(f"Action {action} se NEED_MORE_EVIDENCE kiya gaya: {reason}")
            action = "NEED_MORE_EVIDENCE"

    if analysis["comparability"] == "NOT_COMPARABLE":
        force("evidence comparable nahi hai (definition/cohort/denominator/window mismatch).")
    if calc["small_sample"]:
        force(f"sample chhota hai (min n {calc['min_n']} se kam).")
    if action in ("REVISE", "REVERSE") and not calc["significant"]:
        force("change statistically significant nahi hai.")
    if action == "KEEP" and contra["reliable"] and high:
        force("reliable HIGH contradiction maujood hai, KEEP safe nahi.")
    if action in ("REVISE", "REVERSE") and not draft.revised_decision_text.strip():
        raise ProposalRejected("REVISE/REVERSE ke liye revised_decision_text khaali hai.")

    humour = draft.light_humour if (action == "KEEP" and not high) else ""
    if draft.light_humour and not humour:
        notes.append("Humour hata diya gaya: stakes low nahi hain.")

    calcs = [
        {"label": "Baseline rate", "value": f"{calc['baseline_rate']:.4f} (n={calc['baseline_n']})"},
        {"label": "Evidence rate", "value": f"{calc['evidence_rate']:.4f} (n={calc['evidence_n']})"},
        {"label": "Absolute change", "value": f"{calc['absolute_change_pp']:+.2f} pp"},
        {"label": "Relative change", "value": "n/a" if calc["relative_change_pct"] is None else f"{calc['relative_change_pct']:+.1f}%"},
        {"label": "95% CI of difference", "value": f"[{calc['ci95_diff_pp'][0]:+.2f}, {calc['ci95_diff_pp'][1]:+.2f}] pp"},
        {"label": "p-value (two-proportion z-test)", "value": f"{calc['p_value']:.4f}"},
    ]
    final = {
        "action": action,
        "model_action": draft.action,
        "verdict_line": draft.verdict_line,
        "revised_decision_text": draft.revised_decision_text if action in ("REVISE", "REVERSE", "KEEP") else "",
        "rationale": draft.rationale,
        "facts": [f.model_dump() for f in draft.facts],
        "assumptions": draft.assumptions,
        "calculations": calcs,                       # from the engine, never from Claude
        "open_questions": draft.open_questions,
        "evidence_ids_cited": sorted(cited),
        "light_humour": humour,
        "comparability": analysis["comparability"],
        "issues": analysis["issues"],
        "contradictions": contra,
        "guardrail_notes": notes,
    }
    return final, notes


def _defend_input(context: dict) -> tuple:
    """What the model is allowed to see (docs/CONFIDENTIALITY.md). Secret-shaped text is replaced; text that looks like an
    instruction to an assistant is replaced by a fixed placeholder; invisible characters are removed from the rest. The
    stored evidence is untouched: only this copy, sent to the model, is changed. Returns (context, screening report)."""
    secret_kinds = redaction.find_secrets_in_obj(context)
    if secret_kinds:
        context = redaction.redact_obj(context)
    context, findings = promptdefense.quarantine_context(context)
    withheld = sorted({f.path for f in findings if any(c in promptdefense.INSTRUCTION_LIKE for c in f.categories)})
    report = {"withheld_fields": withheld, "secrets_redacted": bool(secret_kinds)}
    if findings or secret_kinds:
        request_context.notice(
            "SUSPICIOUS_INPUT", stage="proposal", fields=sorted({f.path for f in findings})[:20],
            categories=sorted({c for f in findings for c in f.categories}), encoded=any(f.encoded for f in findings),
            withheld=len(withheld), secret_shapes=secret_kinds)
    return context, report


def propose(conn, analysis_id: int, propose_fn, model: str | None = None) -> dict:
    analysis = get_analysis(conn, analysis_id)
    base = conn.execute("SELECT * FROM decision_versions WHERE id=?", (analysis["base_version_id"],)).fetchone()
    latest = latest_version(conn, analysis["product_id"])
    if latest["id"] != base["id"]:
        raise StaleVersion("Analysis purane decision version par bana tha; naya analysis chalao.")
    ev = conn.execute("SELECT * FROM evidence WHERE id=?", (analysis["evidence_id"],)).fetchone()

    safe_context, screening = _defend_input(build_context(dict(base), dict(ev), analysis))
    draft = propose_fn(safe_context)
    try:                                                  # the model's answer is data too: checked before anything is stored
        clean, cleaned = outputguard.inspect(draft.model_dump())
    except outputguard.OutputWithheld as exc:
        request_context.notice("OUTPUT_FILTERED", action="withheld", kinds=list(exc.kinds), fields=list(exc.fields))
        raise ProposerUnavailable("output_withheld", False) from None
    draft = ProposalDraft.model_validate(clean)
    if cleaned:
        request_context.notice("OUTPUT_FILTERED", action="cleaned", kinds=cleaned)
    final, _ = apply_guardrails(draft, analysis, {ev["id"]})
    if screening["withheld_fields"]:
        final["guardrail_notes"].append(
            "Kuch text instruction jaisa lag raha tha, isliye wo AI ko nahi bheja gaya (fields: "
            + ", ".join(screening["withheld_fields"]) + "). Baaki analysis normal hai.")
    if screening["secrets_redacted"]:
        final["guardrail_notes"].append("Evidence mein secret jaisa text tha; AI ko bhejne se pehle hata diya gaya.")
    if cleaned:
        final["guardrail_notes"].append("AI ke jawab se hidden characters / links / markup hata diye gaye.")
    if screening["withheld_fields"] or screening["secrets_redacted"]:
        final["input_screening"] = screening
    with conn:
        pid = conn.execute(
            """INSERT INTO proposals(product_id, analysis_id, base_version, action, proposal_json, model, created_at)
               VALUES (?,?,?,?,?,?,?)""",
            (analysis["product_id"], analysis_id, base["version"], final["action"],
             json.dumps(final, ensure_ascii=False), model or config.MODEL, now()),
        ).lastrowid
    return get_proposal(conn, pid)


def get_proposal(conn, proposal_id: int) -> dict:
    r = conn.execute("SELECT * FROM proposals WHERE id=?", (proposal_id,)).fetchone()
    if not r:
        raise NotFound("proposal not found")
    d = dict(r)
    d["proposal"] = json.loads(d.pop("proposal_json"))
    return d


# ---------- approval: the only write path to decision_versions ----------
def approve(conn, proposal_id: int, approver: str, confirm: str) -> dict:
    p = get_proposal(conn, proposal_id)
    if not approver.strip():
        raise InvalidApproval("approver ka naam zaroori hai")
    if p["status"] != "PENDING":
        raise AlreadyDecided(f"proposal already {p['status']}")
    if p["action"] == "NEED_MORE_EVIDENCE":
        raise InvalidApproval("NEED_MORE_EVIDENCE approve nahi hota; naya evidence lao ya reject karo.")
    latest = latest_version(conn, p["product_id"])
    if latest["version"] != p["base_version"]:
        raise StaleVersion("Decision ka version aage badh chuka hai; naya analysis aur proposal banao.")
    expected = f"APPROVE v{latest['version'] + 1}"
    if confirm.strip() != expected:
        raise InvalidApproval(f"Explicit approval ke liye confirm mein exactly '{expected}' likho.")

    analysis = get_analysis(conn, p["analysis_id"])
    ev = dict(conn.execute("SELECT * FROM evidence WHERE id=?", (analysis["evidence_id"],)).fetchone())
    prop = p["proposal"]
    verdict = {"KEEP": latest["verdict"], "REVISE": "REVISED", "REVERSE": "REVERSED"}[p["action"]]
    new = {
        "verdict": verdict,
        "decision_text": prop["revised_decision_text"] if p["action"] != "KEEP" else latest["decision_text"],
        **{k: ev[k] for k in METRIC_FIELDS},          # decision now rests on the newest evidence
        "baseline_numerator": ev["numerator"], "baseline_denominator": ev["denominator"],
        "criteria": json.loads(latest["criteria_json"]) if latest["criteria_json"] else None,
    }
    evidence_ids = json.loads(latest["evidence_ids_json"]) + [ev["id"]]
    with conn:   # one transaction: new version + proposal status, or nothing
        _insert_version(conn, p["product_id"], latest["version"] + 1, new, evidence_ids,
                        p["analysis_id"], proposal_id, approver.strip(), prev_hash=latest["content_hash"],
                        change_summary=describe_change(latest, new, prop["rationale"]))
        conn.execute("UPDATE proposals SET status='APPROVED', decided_by=?, decided_at=? WHERE id=?",
                     (approver.strip(), now(), proposal_id))
        audit.record(conn, "PROPOSAL_APPROVED", p["product_id"], approver.strip(), "proposal", proposal_id,
                     latest["version"] + 1, {"action": p["action"], "evidence_id": ev["id"]})
    return {"product_id": p["product_id"], "new_version": latest["version"] + 1}


def reject(conn, proposal_id: int, reviewer: str) -> dict:
    p = get_proposal(conn, proposal_id)
    if not reviewer.strip():
        raise InvalidApproval("reviewer ka naam zaroori hai")
    if p["status"] != "PENDING":
        raise AlreadyDecided(f"proposal already {p['status']}")
    with conn:
        conn.execute("UPDATE proposals SET status='REJECTED', decided_by=?, decided_at=? WHERE id=?",
                     (reviewer.strip(), now(), proposal_id))
        audit.record(conn, "PROPOSAL_REJECTED", p["product_id"], reviewer.strip(), "proposal", proposal_id,
                     None, {"action": p["action"]})
    return get_proposal(conn, proposal_id)


def history(conn, product_id: int) -> list[dict]:
    return [dict(r) for r in conn.execute(
        "SELECT * FROM decision_versions WHERE product_id=? ORDER BY version", (product_id,))]
