"""Evidence Validation Engine: evidence linked to a decision draft, checked against that draft.

The draft states what is being claimed (metric definition, denominator, cohort, window).
Evidence offered in support must be about the same thing. Pure code, no LLM.

Statuses
  VALID    no issues
  WARNING  usable, but a human should look (only warnings)
  BLOCKED  not usable as support (at least one blocking issue)

Blocked evidence is still stored, flagged with its reasons. Nothing is dropped silently.
"""
import json
from datetime import date

from .db import now
from .service import METRIC_FIELDS, AlreadyDecided, Conflict, NotFound
from .validation import BLOCKING, WARNING, _norm

VALID, WARN, BLOCKED = "VALID", "WARNING", "BLOCKED"
_REQUIRED = [*METRIC_FIELDS, "numerator", "denominator", "source"]
_DEFINITION_FIELDS = [("metric_name", "Metric name"), ("definition", "Metric definition"),
                      ("numerator_def", "Numerator definition")]


def _issue(code, severity, message, **extra):
    return {"code": code, "severity": severity, "message": message, **extra}


def _parse_window(w: dict):
    try:
        s, e = date.fromisoformat(w["window_start"]), date.fromisoformat(w["window_end"])
    except (ValueError, TypeError):
        return None
    return (s, e) if s <= e else None


WINDOW_TOLERANCE = 0.20   # same tolerance validation.py uses for window length


def validate_evidence(draft: dict, ev: dict, window_mode: str = "match") -> dict:
    """draft needs the METRIC_FIELDS; ev needs those plus numerator, denominator, source.
    Returns {status, issues[]}.

    window_mode "match":     evidence must cover the reference window (evidence supporting a draft).
    window_mode "successor": evidence is a NEW period measured against an approved decision, so a
                             different window is expected; only unusable windows are flagged."""
    issues = []

    if not str(ev.get("source") or "").strip():
        issues.append(_issue("MISSING_SOURCE", BLOCKING,
                             "Source nahi diya: evidence kahan se aaya, ye pata hona zaroori hai."))

    bad = [label for f, label in _DEFINITION_FIELDS if _norm(draft[f]) != _norm(ev[f])]
    if bad:
        issues.append(_issue("METRIC_DEFINITION_MISMATCH", BLOCKING,
                             "Metric definition draft se alag hai: " + ", ".join(bad) + ".", fields=bad))

    if _norm(draft["denominator_def"]) != _norm(ev["denominator_def"]):
        issues.append(_issue("DENOMINATOR_MISMATCH", BLOCKING, "Denominator draft se alag hai.",
                             expected=draft["denominator_def"], actual=ev["denominator_def"]))

    if _norm(draft["cohort"]) != _norm(ev["cohort"]):
        issues.append(_issue("COHORT_MISMATCH", BLOCKING, "Cohort draft se alag hai.",
                             expected=draft["cohort"], actual=ev["cohort"]))

    n, d = ev["numerator"], ev["denominator"]
    if not (isinstance(n, int) and isinstance(d, int)) or n < 0 or d <= 0 or n > d:
        issues.append(_issue("INVALID_COUNTS", BLOCKING,
                             "Counts galat hain: 0 <= numerator <= denominator aur denominator > 0 chahiye.",
                             numerator=n, denominator=d))

    dw, ew = _parse_window(draft), _parse_window(ev)
    if ew is None:
        issues.append(_issue("WINDOW_INVALID", BLOCKING,
                             "Evidence ki time window galat hai (ISO YYYY-MM-DD, start <= end chahiye)."))
    elif dw is not None and window_mode == "successor":
        issues.extend(_successor_window_issues(dw, ew))
    elif dw is not None and ew != dw:
        expected, actual = f"{dw[0]}..{dw[1]}", f"{ew[0]}..{ew[1]}"
        if ew[1] < dw[0] or ew[0] > dw[1]:
            issues.append(_issue("TIME_WINDOW_MISMATCH", BLOCKING,
                                 "Evidence ki window draft ki window se bilkul alag period ki hai.",
                                 expected=expected, actual=actual))
        else:
            issues.append(_issue("TIME_WINDOW_PARTIAL", WARNING,
                                 "Evidence ki window draft ki window se match nahi karti (sirf partial overlap).",
                                 expected=expected, actual=actual))

    if any(i["severity"] == BLOCKING for i in issues):
        status = BLOCKED
    elif issues:
        status = WARN
    else:
        status = VALID
    return {"status": status, "issues": issues}


def _successor_window_issues(dw, ew) -> list:
    out = []
    b_days, e_days = (dw[1] - dw[0]).days + 1, (ew[1] - ew[0]).days + 1
    if ew[0] <= dw[1] and ew[1] >= dw[0]:
        out.append(_issue("WINDOWS_OVERLAP", WARNING,
                          "Evidence ki window baseline se overlap karti hai: samples independent nahi, z-test bharosemand nahi."))
    elif ew[1] < dw[0]:
        out.append(_issue("WINDOW_BEFORE_BASELINE", WARNING,
                          "Evidence baseline se purane period ki hai, 'naya' evidence nahi."))
    if abs(b_days - e_days) / b_days > WINDOW_TOLERANCE:
        out.append(_issue("WINDOW_LENGTH_DIFFERS", WARNING,
                          f"Window length alag hai: baseline {b_days} din, evidence {e_days} din.",
                          baseline=b_days, evidence=e_days))
    return out


# ---------- persistence ----------
def _present(r) -> dict:
    d = dict(r)
    d["issues"] = json.loads(d.pop("issues_json"))
    return d


def add_evidence(conn, draft_id: int, ev: dict) -> dict:
    """Attach evidence to a PENDING draft. Validates, stores (even if BLOCKED), returns the record."""
    draft = conn.execute("SELECT * FROM decision_drafts WHERE id=?", (draft_id,)).fetchone()
    if not draft:
        raise NotFound("draft not found")
    if draft["status"] != "PENDING":
        raise AlreadyDecided(f"draft already {draft['status']}; evidence sirf PENDING draft par lag sakta hai")
    missing = [k for k in _REQUIRED if k not in ev]
    if missing:
        raise ValueError("missing fields: " + ", ".join(missing))
    result = validate_evidence(dict(draft), ev)
    with conn:
        eid = conn.execute(
            """INSERT INTO draft_evidence(draft_id, product_id, source, metric_name, definition, numerator_def,
               denominator_def, cohort, window_start, window_end, numerator, denominator, notes,
               validation_status, issues_json, created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (draft_id, draft["product_id"], str(ev["source"]).strip(), *[ev[k] for k in METRIC_FIELDS],
             ev["numerator"], ev["denominator"], ev.get("notes", ""), result["status"],
             json.dumps(result["issues"]), now()),
        ).lastrowid
    return get_evidence(conn, eid)


def get_evidence(conn, evidence_id: int) -> dict:
    r = conn.execute("SELECT * FROM draft_evidence WHERE id=?", (evidence_id,)).fetchone()
    if not r:
        raise NotFound("evidence not found")
    return _present(r)


def list_evidence(conn, draft_id: int) -> dict:
    """All evidence for a draft plus a roll-up. Overall = worst status; None if no evidence yet."""
    if not conn.execute("SELECT 1 FROM decision_drafts WHERE id=?", (draft_id,)).fetchone():
        raise NotFound("draft not found")
    items = [_present(r) for r in conn.execute(
        "SELECT * FROM draft_evidence WHERE draft_id=? ORDER BY id", (draft_id,))]
    counts = {s: sum(1 for i in items if i["validation_status"] == s) for s in (VALID, WARN, BLOCKED)}
    overall = BLOCKED if counts[BLOCKED] else WARN if counts[WARN] else VALID if items else None
    return {"draft_id": draft_id, "overall_status": overall, "counts": counts, "evidence": items}
