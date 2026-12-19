"""Comparability checks: is the new evidence measuring the same thing as the decision baseline?

Strict by design. Text fields are compared after normalising case/whitespace only.
A paraphrase counts as a difference: a human should confirm equivalence and resubmit
with the baseline wording, instead of the system guessing.
"""
from datetime import date

BLOCKING, WARNING = "BLOCKING", "WARNING"
WINDOW_TOLERANCE = 0.20  # window lengths may differ by 20% before we warn


def _norm(s: str) -> str:
    return " ".join(str(s).lower().split())


def _days(start: str, end: str) -> int:
    return (date.fromisoformat(end) - date.fromisoformat(start)).days + 1


def validate_comparability(baseline: dict, evidence: dict) -> dict:
    """baseline/evidence need: metric_name, definition, numerator_def, denominator_def,
    cohort, window_start, window_end. Returns {comparability, issues[]}."""
    issues = []

    for field, label in [
        ("metric_name", "Metric name"),
        ("definition", "Metric definition"),
        ("numerator_def", "Numerator definition"),
        ("denominator_def", "Denominator"),
        ("cohort", "Cohort"),
    ]:
        if _norm(baseline[field]) != _norm(evidence[field]):
            issues.append({
                "code": f"{field.upper()}_MISMATCH",
                "severity": BLOCKING,
                "message": f"{label} alag hai.",
                "baseline": baseline[field],
                "evidence": evidence[field],
            })

    try:
        b_days = _days(baseline["window_start"], baseline["window_end"])
        e_days = _days(evidence["window_start"], evidence["window_end"])
    except ValueError:
        issues.append({"code": "WINDOW_INVALID", "severity": BLOCKING,
                       "message": "Time window ki date format ya order galat hai (ISO YYYY-MM-DD, start <= end)."})
        b_days = e_days = None

    if b_days is not None:
        if b_days <= 0 or e_days <= 0:
            issues.append({"code": "WINDOW_INVALID", "severity": BLOCKING,
                           "message": "Window end start se pehle hai."})
        else:
            if abs(b_days - e_days) / b_days > WINDOW_TOLERANCE:
                issues.append({
                    "code": "WINDOW_LENGTH_DIFFERS", "severity": WARNING,
                    "message": f"Window length alag hai: baseline {b_days} din, evidence {e_days} din.",
                    "baseline": b_days, "evidence": e_days,
                })
            overlap = (min(date.fromisoformat(baseline["window_end"]), date.fromisoformat(evidence["window_end"]))
                       >= max(date.fromisoformat(baseline["window_start"]), date.fromisoformat(evidence["window_start"])))
            if overlap:
                issues.append({
                    "code": "WINDOWS_OVERLAP", "severity": WARNING,
                    "message": "Windows overlap karte hain: dono samples independent nahi, z-test bharosemand nahi.",
                })

    if any(i["severity"] == BLOCKING for i in issues):
        verdict = "NOT_COMPARABLE"
    elif issues:
        verdict = "PARTIAL"
    else:
        verdict = "COMPARABLE"
    return {"comparability": verdict, "issues": issues}
