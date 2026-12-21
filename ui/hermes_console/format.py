"""Pure view-model helpers: numbers, wording, gate explanations, table rows, metrics summary. No Streamlit, no I/O.

Everything the pages decide about *what to say* lives here so it can be tested without a browser.
"""
import re
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Optional

from .client import ApiProblem
from .pages import ROLES_WITH

DASH = "—"
STATUS_BADGE = {"VALID": "🟢 VALID", "WARNING": "🟠 WARNING", "BLOCKED": "🔴 BLOCKED"}
GATE_BADGE = {"ALLOW": "🟢 ALLOW", "NEEDS_ACKNOWLEDGEMENT": "🟠 NEEDS ACKNOWLEDGEMENT", "BLOCKED": "🔴 BLOCKED"}
REVIEW_STATUS_BADGE = {"PENDING": "⏳ PENDING", "APPROVED": "✅ APPROVED", "REJECTED": "⛔ REJECTED"}
VERDICTS = ("GO", "NO_GO", "HOLD", "KEEP", "REVISED", "REVERSED")
AUDIT_EVENTS = ("VERSION_CREATED", "DRAFT_APPROVED", "DRAFT_REJECTED", "PROPOSAL_APPROVED", "PROPOSAL_REJECTED",
                "APPROVAL_REFUSED", "REVIEW_CREATED", "REVIEW_APPROVED", "REVIEW_REJECTED")
AUDIT_ENTITIES = ("decision_version", "draft", "proposal", "review")
SECURITY_EVENT_TYPES = ("ACCESS_DENIED", "ACTION_REJECTED", "AUTH_FAILED", "IDEMPOTENCY_REJECTED", "INPUT_REJECTED",
                        "OUTPUT_FILTERED", "RATE_LIMITED", "REQUEST_REJECTED", "ROUTE_PROBE", "SERVER_ERROR", "SUSPICIOUS_INPUT")
REASON_MIN, REASON_MAX = 5, 2000
BACKUP_FRESH_SECONDS = 26 * 3600            # a daily backup plus slack
BACKUP_STALE_SECONDS = 7 * 86400


# ---------------------------------------------------------------- text that is not ours
# What can turn typed text into something else when it is shown as Markdown: links and images (square brackets), raw HTML and
# autolinks (angle brackets), emphasis (* and a word-edge _), strikethrough, maths and tables, and the escape character itself.
# Block structure (headings, lists, quotes, code fences) needs a line start: md() joins lines and escapes a marker that opens the text.
_BLOCK_START = re.compile(r"^(#{1,6}|[-+=]|(\d+)([.)]))(?=\s|$)")          # a heading, list item, setext rule or numbered item when it opens the text
_INLINE_SPECIAL = re.compile(r"([\\`*\[\]<>~$|]|(?<![A-Za-z0-9])_|_(?![A-Za-z0-9]))")


def md(value) -> str:
    """Text written by a person (or by the model from a person's text), made safe for st.markdown: shown as typed, never
    interpreted. Without this an analyst could put a link, an image (a tracking beacon in the approver's browser) or a heading
    into evidence, and the approver would see it as part of the console. Line breaks become spaces: a new line is the only way
    to start a heading, list, quote or code block."""
    text = " ".join(("" if value is None else str(value)).split())
    text = _INLINE_SPECIAL.sub(r"\\\1", text)
    return _BLOCK_START.sub(lambda m: "\\" + m.group(1) if m.group(2) is None else m.group(2) + "\\" + m.group(3), text)


def code(value) -> str:
    """A Markdown code span the text inside cannot break out of."""
    return "`" + ("" if value is None else str(value)).replace("`", "'") + "`"


# ---------------------------------------------------------------- numbers and times
def pct(rate, digits: int = 1) -> str:
    return DASH if rate is None else f"{float(rate) * 100:.{digits}f}%"


def count_rate(numerator, denominator) -> str:
    if numerator is None or not denominator:
        return DASH
    return f"{pct(numerator / denominator)} ({numerator}/{denominator})"


def signed_pp(value, digits: int = 2) -> str:
    return DASH if value is None else f"{float(value):+.{digits}f} pp"


def short_hash(value: Optional[str], n: int = 12) -> str:
    return DASH if not value else (value[:n] + "…" if len(value) > n else value)


def parse_time(iso: Optional[str]) -> Optional[datetime]:
    if not iso:
        return None
    try:
        moment = datetime.fromisoformat(iso)
    except (TypeError, ValueError):
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def fmt_time(iso: Optional[str]) -> str:
    moment = parse_time(iso)
    return DASH if moment is None else moment.astimezone(timezone.utc).strftime("%Y-%m-%d %H:%M UTC")


def duration_text(seconds) -> str:
    if seconds is None:
        return DASH
    seconds = max(0, int(seconds))
    days, rest = divmod(seconds, 86400)
    hours, rest = divmod(rest, 3600)
    minutes = rest // 60
    if days:
        return f"{days} d {hours} h"
    if hours:
        return f"{hours} h {minutes} min"
    return f"{minutes} min" if minutes else f"{seconds} s"


def truncate(text: Optional[str], n: int = 90) -> str:
    text = " ".join((text or "").split())
    return text if len(text) <= n else text[: n - 1] + "…"


def badge(status: Optional[str]) -> str:
    return STATUS_BADGE.get(status or "", status or DASH)


# ---------------------------------------------------------------- the approval rules, as wording
def approval_phrase(base_version: int) -> str:
    """What the API requires in `confirm`: exactly this text, naming the version that will be created."""
    return f"APPROVE v{int(base_version) + 1}"


def confirm_matches(typed: Optional[str], base_version: int) -> bool:
    return (typed or "").strip() == approval_phrase(base_version)


def validate_reject_reason(reason: Optional[str]) -> tuple:
    """(ok, cleaned, message). A rejection without a real reason is not accepted by the console."""
    cleaned = " ".join((reason or "").split())
    if not cleaned:
        return False, "", "A reason is required to reject. Say what is wrong with the evidence or the proposal."
    if len(cleaned) < REASON_MIN:
        return False, cleaned, f"The reason is too short: write at least {REASON_MIN} characters."
    if len(cleaned) > REASON_MAX:
        return False, cleaned, f"The reason is too long: at most {REASON_MAX} characters."
    return True, cleaned, ""


@dataclass
class GateView:
    tone: str                                   # "success" | "warning" | "error" | "info"
    headline: str
    why: list = field(default_factory=list)
    next_steps: list = field(default_factory=list)
    can_approve: bool = False
    needs_acknowledgement: bool = False
    needs_revision: bool = False
    decided: bool = False


_RECOMMENDATION_TEXT = {
    "NO_CHANGE": "No change is recommended: the evidence agrees with the approved decision.",
    "REVISE_RECOMMENDED": "A revision is recommended: the evidence disagrees with the approved decision.",
    "NEED_MORE_EVIDENCE": "More evidence is needed: this sample is too small to decide on.",
    "FIX_EVIDENCE": "The evidence must be fixed before it can be compared with the decision.",
}


def gate_view(review: dict) -> GateView:
    """What an approver needs to know before acting on a review, mirroring the rules in app/review.py:
    BLOCKED evidence can never be approved; WARNING evidence needs an explicit acknowledgement; only NO_CHANGE and
    REVISE_RECOMMENDED reviews can be approved, and a revision needs the approver's own wording. The API stays the
    authority: if it disagrees with this summary, its answer is shown."""
    result = review.get("result") or {}
    gate = review.get("gate") or result.get("gate")
    recommendation = result.get("recommendation")
    issues = review.get("issues") or result.get("issues") or []
    status = review.get("status")
    if status and status != "PENDING":
        who = review.get("decided_by") or DASH
        return GateView("info", f"Already {status.lower()} by {who} on {fmt_time(review.get('decided_at'))}.", decided=True)
    why = [f"{i.get('severity', '')}: {md(i.get('message', ''))} ({i.get('code', '')})" for i in issues]
    if gate == "BLOCKED":
        return GateView("error", "Blocked: this evidence cannot be approved.",
                        why or ["The evidence failed validation."],
                        ["Reject this review with a reason, then ask the analyst to submit corrected evidence.",
                         "A blocked review never creates a decision version, whatever acknowledgements are given."])
    if recommendation in ("FIX_EVIDENCE", "NEED_MORE_EVIDENCE"):
        return GateView("warning", _RECOMMENDATION_TEXT[recommendation] + " It cannot be approved as it stands.", why,
                        ["Reject this review with a reason, then collect more or better evidence."])
    needs_ack = gate == "NEEDS_ACKNOWLEDGEMENT"
    needs_revision = recommendation == "REVISE_RECOMMENDED"
    steps = []
    if needs_ack:
        steps.append("Read every warning, then tick the acknowledgement. Your acknowledgement is recorded.")
    if needs_revision:
        steps.append("Write the revised decision (verdict, text, rationale): approving creates the new version from it.")
    steps.append(f"Type the confirmation phrase exactly: {approval_phrase(review.get('base_version', 0))}.")
    tone = "warning" if needs_ack else "success"
    headline = "Approvable, with warnings." if needs_ack else "Approvable."
    return GateView(tone, headline, ([_RECOMMENDATION_TEXT[recommendation]] if recommendation in _RECOMMENDATION_TEXT else []) + why,
                    steps, can_approve=True, needs_acknowledgement=needs_ack, needs_revision=needs_revision)


# ---------------------------------------------------------------- errors, as wording
@dataclass
class ProblemView:
    tone: str                                   # "error" | "warning" | "info"
    title: str
    body: str
    request_id: Optional[str] = None
    sign_in_again: bool = False
    retryable: bool = False


_CONFLICT_HINTS = {
    "STALE_VERSION": "Another decision was approved first. Refresh, then review the new baseline.",
    "ALREADY_DECIDED": "Someone has already decided this. Refresh to see the outcome.",
    "EVIDENCE_BLOCKED": "Blocked evidence can never be approved. Reject it with a reason instead.",
    "IDEMPOTENCY_IN_PROGRESS": "The same action is still being processed. Wait a moment, then refresh.",
}


def _details_text(details) -> str:
    if not isinstance(details, list):
        return ""
    parts = []
    for item in details[:5]:
        if isinstance(item, dict):
            where = ".".join(str(x) for x in item.get("loc", []) if x != "body")
            parts.append(f"{where}: {item.get('msg', '')}".strip(": "))
    return "; ".join(parts)


def problem_view(problem: ApiProblem, what: str = "do that") -> ProblemView:
    rid, kind, msg = problem.request_id, problem.kind, md(problem.message)
    if kind == "signed_out":
        return ProblemView("warning", "You are signed out",
                           "The API did not accept your key: it may have been revoked, rotated or mistyped. Sign in again.",
                           rid, sign_in_again=True)
    if kind == "denied":
        if problem.code == "ACTOR_MISMATCH":
            return ProblemView("warning", "Permission denied: the name must be your own",
                               "Decisions are recorded under the signed-in person's own name; you cannot act as someone else.", rid)
        return ProblemView("warning", "Permission denied", f"Your role is not allowed to {what}. {msg}", rid)
    if kind == "not_found":
        return ProblemView("info", "Not found", msg, rid)
    if kind == "invalid":
        extra = md(_details_text(problem.details))
        return ProblemView("error", "The API rejected the request", msg + (f" ({extra})" if extra else ""), rid)
    if kind == "conflict":
        return ProblemView("warning", "This cannot be done right now", f"{msg} {_CONFLICT_HINTS.get(problem.code or '', '')}".strip(), rid)
    if kind == "rate_limited":
        wait = f" Try again in about {problem.retry_after} s." if problem.retry_after else " Try again shortly."
        return ProblemView("warning", "Too many requests", "The API is limiting how fast this can be asked." + wait, rid, retryable=True)
    if kind == "unavailable":
        return ProblemView("error", "The API is not available", f"{msg} Check that the API is running, then try again.",
                           rid, retryable=True)
    if kind == "server":
        return ProblemView("error", "The API had an internal error",
                           "Nothing was changed by this request that you can rely on: check the audit log before retrying. "
                           "Give the request id to an operator.", rid, retryable=True)
    return ProblemView("error", "Unexpected answer from the API", msg, rid)


def denied_text(permission: str, role: str) -> str:
    holders = ROLES_WITH.get(permission)
    asking = f" Roles that have it: {', '.join(holders)}." if holders else ""
    return f"This needs the permission `{permission}`, which your role (`{role}`) does not include.{asking}"


# ---------------------------------------------------------------- table rows
def decision_rows(items: list) -> list:
    return [{"Product": d["product_name"], "Version": f"v{d['version']}" + (" (latest)" if d.get("is_latest") else ""),
             "Verdict": d["verdict"], "Origin": d.get("origin", DASH), "Baseline": pct(d.get("baseline_rate")),
             "Approved by": d["approved_by"], "Approved at": fmt_time(d["approved_at"]), "Decision": truncate(d["decision_text"])}
            for d in items]


def review_rows(items: list) -> list:
    out = []
    for r in items:
        confidence = r.get("confidence") or {}
        out.append({"Review": f"#{r['id']}", "Product": r["product_name"], "Base": f"v{r['base_version']}",
                    "Status": REVIEW_STATUS_BADGE.get(r["status"], r["status"]), "Evidence": badge(r["validation_status"]),
                    "Gate": GATE_BADGE.get(r.get("gate"), r.get("gate") or DASH), "Recommendation": r.get("recommendation") or DASH,
                    "Confidence": (f"{confidence.get('label')} {confidence.get('score'):.0f}" if confidence.get("score") is not None else DASH),
                    "Submitted by": r["submitted_by"], "Created": fmt_time(r["created_at"])})
    return out


def audit_rows(events: list) -> list:
    return [{"Time": fmt_time(e["created_at"]), "Event": e["event_type"], "Actor": e["actor"],
             "Product": e["product_id"], "Entity": f"{e['entity_type']} #{e['entity_id']}" if e.get("entity_id") else e["entity_type"],
             "Version": f"v{e['version']}" if e.get("version") else DASH, "Request ID": e.get("request_id") or DASH}
            for e in events]


def security_rows(events: list) -> list:
    return [{"Time": fmt_time(e["created_at"]), "Type": e["event_type"], "Code": e.get("error_code") or DASH,
             "Status": e.get("status") or DASH, "Request": f"{e.get('method', '')} {e.get('route') or e.get('path') or ''}".strip(),
             "Who": e.get("principal_id") or "anonymous", "Role": e.get("role") or DASH, "Request ID": e.get("request_id") or DASH}
            for e in events]


def version_rows(versions: list) -> list:
    return [{"Version": f"v{v['version']}", "Verdict": v["verdict"], "Approved by": v["approved_by"],
             "Approved at": fmt_time(v["approved_at"]), "Hash": short_hash(v["content_hash"]),
             "Links to previous": link_status(versions, i)} for i, v in enumerate(versions)]


def link_status(versions: list, index: int) -> str:
    """Does version `index` point at the content hash of the one before it? (the chain, checked in the browser too)"""
    if index == 0:
        return "first version" if not versions[0].get("prev_hash") else "⚠ first version has a previous hash"
    return "✓ linked" if versions[index].get("prev_hash") == versions[index - 1].get("content_hash") else "⚠ BROKEN LINK"


# ---------------------------------------------------------------- metrics
def _label_total(series: list, **match) -> float:
    return sum(item["value"] for item in series if all(item["labels"].get(k) == v for k, v in match.items()))


def _p95(histogram: dict) -> Optional[float]:
    count = histogram.get("count") or 0
    if not count:
        return None
    for bound, cumulative in sorted(((float(b), c) for b, c in histogram.get("buckets", {}).items())):
        if cumulative >= 0.95 * count:
            return bound
    return float("inf")


def summarize_metrics(snapshot: dict) -> dict:
    """The few numbers an operator reads first, from GET /metrics?format=json."""
    counters, gauges = snapshot.get("counters", {}), snapshot.get("gauges", {})
    requests_ = counters.get("hermes_http_requests_total", [])
    by_class = {"2xx": 0, "3xx": 0, "4xx": 0, "5xx": 0}
    for item in requests_:
        by_class[f"{str(item['labels'].get('status', '0'))[:1]}xx"] = by_class.get(f"{str(item['labels'].get('status', '0'))[:1]}xx", 0) + item["value"]
    total = sum(by_class.values())
    errors = sorted(({"code": i["labels"].get("error_code", "?"), "status": i["labels"].get("status", "?"), "count": int(i["value"])}
                     for i in counters.get("hermes_http_errors_total", [])), key=lambda e: (-e["count"], e["code"]))
    routes = {}
    for item in requests_:
        key = (item["labels"].get("method", "?"), item["labels"].get("route", "?"))
        routes[key] = routes.get(key, 0) + item["value"]
    slow = []
    for h in snapshot.get("histograms", {}).get("hermes_http_request_duration_seconds", []):
        p95 = _p95(h)
        if p95 is not None:
            slow.append({"route": f"{h['labels'].get('method', '?')} {h['labels'].get('route', '?')}", "requests": h["count"], "p95_seconds": p95,
                         "mean_seconds": round(h["sum"] / h["count"], 4) if h.get("count") else None})
    slow.sort(key=lambda s: (-(s["p95_seconds"] if s["p95_seconds"] != float("inf") else 1e9), s["route"]))

    def gauge(name):
        series = gauges.get(name, [])
        return series[0]["value"] if series else None
    build = (gauges.get("hermes_build_info") or [{"labels": {}}])[0]["labels"]
    return {
        "requests_total": int(total), "by_class": {k: int(v) for k, v in by_class.items()},
        "error_rate": round((by_class["4xx"] + by_class["5xx"]) / total, 4) if total else None,
        "server_errors": int(by_class["5xx"]), "errors": errors,
        "top_routes": [{"route": f"{m} {r}", "requests": int(n)} for (m, r), n in sorted(routes.items(), key=lambda kv: -kv[1])[:10]],
        "slowest_routes": slow[:10], "in_flight": gauge("hermes_http_requests_in_flight"),
        "uptime_seconds": gauge("hermes_process_uptime_seconds"), "version": build.get("version"), "schema_version": build.get("schema_version"),
        "decisions": [{"kind": i["labels"].get("kind", "?"), "outcome": i["labels"].get("outcome", "?"), "count": int(i["value"])}
                      for i in counters.get("hermes_decisions_total", [])],
        "validation": [{"source": i["labels"].get("source", "?"), "status": i["labels"].get("status", "?"), "count": int(i["value"])}
                       for i in counters.get("hermes_evidence_validation_total", [])],
        "rate_limited": int(sum(i["value"] for i in counters.get("hermes_rate_limit_events_total", []))),
        "replays": int(sum(i["value"] for i in counters.get("hermes_idempotent_replays_total", []))),
        "security_events": [{"type": i["labels"].get("event_type", "?"), "count": int(i["value"])} for i in counters.get("hermes_security_events_total", [])],
    }


def readiness_rows(body: dict) -> list:
    return [{"Check": name, "Result": "✅ ok" if result == "ok" else "❌ " + str(result)} for name, result in (body.get("checks") or {}).items()]


def backup_health(status: dict) -> tuple:
    """(tone, headline) for the backup panel, from GET /operations/backups."""
    if not status.get("directory_exists") or not status.get("count"):
        return "error", "No backup found. The decision history has no recovery point."
    age = status.get("newest_verified_age_seconds")
    if age is None:
        return "error", "Backups exist, but none is verified. Do not rely on them until `verify-backup` passes."
    if age <= BACKUP_FRESH_SECONDS:
        return "success", f"Newest verified backup is {duration_text(age)} old."
    if age <= BACKUP_STALE_SECONDS:
        return "warning", f"Newest verified backup is {duration_text(age)} old: older than a day."
    return "error", f"Newest verified backup is {duration_text(age)} old: stale."


def pending_hint(count: int) -> str:
    return "Nothing is waiting for a decision." if not count else f"{count} review{'s' if count != 1 else ''} waiting for a decision."
