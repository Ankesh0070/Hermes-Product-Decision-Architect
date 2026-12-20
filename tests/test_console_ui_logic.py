"""The console's decisions about what to say, with no browser: gate explanations, the reject-reason rule, error wording,
metrics summary, table rows. Plus tests that the console's hard-coded vocabularies still match the API they describe."""
import json
import re
from pathlib import Path

import pytest

import ui_support                                              # noqa: F401
from app import audit, service
from app.hardening.errors import EVENT_TYPES
from app.hardening.policy import PERMISSIONS, ROLE_PERMISSIONS, ROUTE_POLICY
from hermes_console import format as fmt
from hermes_console.client import PROBLEM_KINDS, ApiProblem
from hermes_console.pages import PAGE_SPECS, ROLES_WITH, spec
from hardening_support import BLOCK_EV, WARN_EV
from ops_support import OpsEnv

UI_DIR = Path(__file__).resolve().parent.parent / "ui"


# ============================ vocabularies match the API ============================
def test_console_vocabularies_match_the_backend():
    assert fmt.VERDICTS == tuple(sorted(service.VERDICTS, key=fmt.VERDICTS.index)) and set(fmt.VERDICTS) == service.VERDICTS
    assert set(fmt.AUDIT_EVENTS) == set(audit.EVENTS)
    assert set(fmt.SECURITY_EVENT_TYPES) == set(EVENT_TYPES)
    assert set(ROLES_WITH) <= set(PERMISSIONS)
    for permission, roles in ROLES_WITH.items():
        assert set(roles) == {r for r, held in ROLE_PERMISSIONS.items() if permission in held}, permission


def test_every_page_has_a_real_file_a_unique_url_and_a_known_permission():
    assert len({p.key for p in PAGE_SPECS}) == len({p.url_path for p in PAGE_SPECS}) == len({p.file for p in PAGE_SPECS}) == len(PAGE_SPECS)
    assert sum(p.default for p in PAGE_SPECS) == 1
    for p in PAGE_SPECS:
        assert (UI_DIR / p.file).is_file(), p.file
        assert p.permission is None or p.permission in PERMISSIONS
        launcher = (UI_DIR / p.file).read_text(encoding="utf-8")
        assert launcher.strip().splitlines() == [f"from hermes_console.views import {p.key}", "", f"{p.key}.render()"], p.file
        assert (UI_DIR / "hermes_console" / "views" / f"{p.key}.py").is_file()
    assert spec("audit").permission == "audit:read"


def test_the_console_only_calls_routes_the_api_defines(tmp_path):
    """Every path literal in the client resolves to a route in ROUTE_POLICY, with the right verb."""
    source = (UI_DIR / "hermes_console" / "client.py").read_text(encoding="utf-8")
    routes = {(m, re.sub(r"\{[^}]+\}", "{}", p)) for m, p in ROUTE_POLICY}
    found = 0
    for verb, path in re.findall(r'self\.(get|post|request)\(\s*(?:"(?:GET|POST)",\s*)?f?"(/[^"]*)"', source):
        found += 1
        template = re.sub(r"\{[^}]*\}", "{}", path)
        method = "POST" if verb == "post" else "GET"
        assert (method, template) in routes, (verb, path)
    assert found >= 25


# ============================ reject reason ============================
@pytest.mark.parametrize("reason", [None, "", "   ", "\n\t "])
def test_an_empty_reason_is_refused(reason):
    ok, cleaned, message = fmt.validate_reject_reason(reason)
    assert not ok and cleaned == "" and "required" in message


def test_a_too_short_or_too_long_reason_is_refused_and_a_real_one_accepted_and_tidied():
    assert not fmt.validate_reject_reason("no")[0]
    assert not fmt.validate_reject_reason("x" * (fmt.REASON_MAX + 1))[0]
    ok, cleaned, _ = fmt.validate_reject_reason("  Source   is\n weak:  one export,  no query.  ")
    assert ok and cleaned == "Source is weak: one export, no query."


# ============================ the approval phrase ============================
def test_the_confirmation_phrase_names_the_next_version_and_must_be_exact():
    assert fmt.approval_phrase(2) == "APPROVE v3"
    assert fmt.confirm_matches("APPROVE v3", 2) and fmt.confirm_matches("  APPROVE v3 ", 2)
    for wrong in ("approve v3", "APPROVE v2", "APPROVE v4", "APPROVE  v3", "", None, "yes"):
        assert not fmt.confirm_matches(wrong, 2), wrong


# ============================ gate explanations ============================
def review(status="PENDING", gate="ALLOW", recommendation="NO_CHANGE", issues=(), base=2, **extra):
    return {"id": 1, "status": status, "gate": gate, "base_version": base, "issues": list(issues),
            "result": {"gate": gate, "recommendation": recommendation}, **extra}


def test_a_blocked_review_can_never_be_approved_and_says_why():
    g = fmt.gate_view(review(gate="BLOCKED", recommendation="FIX_EVIDENCE",
                             issues=[{"severity": "BLOCKED", "code": "COHORT_MISMATCH", "message": "Cohort alag hai."}]))
    assert g.tone == "error" and not g.can_approve and "cannot be approved" in g.headline
    assert any("COHORT_MISMATCH" in line for line in g.why) and any("Reject" in s for s in g.next_steps)


def test_blocked_stays_blocked_whatever_the_recommendation_says():
    assert not fmt.gate_view(review(gate="BLOCKED", recommendation="REVISE_RECOMMENDED")).can_approve


@pytest.mark.parametrize("recommendation", ["FIX_EVIDENCE", "NEED_MORE_EVIDENCE"])
def test_reviews_that_the_api_will_not_approve_are_not_offered_for_approval(recommendation):
    g = fmt.gate_view(review(recommendation=recommendation))
    assert not g.can_approve and g.tone == "warning"


def test_a_warning_review_needs_an_acknowledgement():
    g = fmt.gate_view(review(gate="NEEDS_ACKNOWLEDGEMENT", issues=[{"severity": "WARNING", "code": "WINDOWS_OVERLAP", "message": "Overlap."}]))
    assert g.can_approve and g.needs_acknowledgement and not g.needs_revision and g.tone == "warning"
    assert any("acknowledg" in s.lower() for s in g.next_steps) and any("APPROVE v3" in s for s in g.next_steps)


def test_a_recommended_revision_needs_the_approvers_own_wording():
    g = fmt.gate_view(review(recommendation="REVISE_RECOMMENDED"))
    assert g.can_approve and g.needs_revision and not g.needs_acknowledgement and g.tone == "success"


def test_a_clean_no_change_review_just_needs_the_phrase():
    g = fmt.gate_view(review())
    assert g.can_approve and not g.needs_revision and not g.needs_acknowledgement


@pytest.mark.parametrize("status", ["APPROVED", "REJECTED"])
def test_a_decided_review_offers_nothing(status):
    g = fmt.gate_view(review(status=status, decided_by="Approver One", decided_at="2026-12-01T10:00:00+00:00"))
    assert g.decided and not g.can_approve and "Approver One" in g.headline and "2026-12-01 10:00 UTC" in g.headline


def test_the_gate_view_agrees_with_what_the_real_api_does(tmp_path):
    """For real reviews: whenever the console says 'can approve', the API accepts (given the right extras), and whenever it
    says 'cannot', the API refuses. The console's summary is only a convenience: this keeps it honest."""
    env = OpsEnv(tmp_path)
    pid = env.make_product()
    cases = {"valid": {}, "warn": WARN_EV, "blocked": BLOCK_EV}
    for name, evidence in cases.items():
        rv = env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body(**evidence)).json()
        g = fmt.gate_view(rv)
        body = env.approve_body(rv["base_version"] + 1, acknowledge_warnings=True,
                                revision=dict(verdict="REVISED", decision_text="Revised.", rationale="Because.") if g.needs_revision else None)
        body = {k: v for k, v in body.items() if v is not None}
        response = env.post(f"/reviews/{rv['id']}/approve", "approver", json=body)
        assert (response.status_code == 200) == g.can_approve, (name, response.text)
        assert g.needs_acknowledgement == (name == "warn")
    env.conn.close()
    env.ops.close()


# ============================ error wording ============================
@pytest.mark.parametrize("kind", PROBLEM_KINDS)
def test_every_kind_of_problem_has_wording_and_keeps_the_request_id(kind):
    view = fmt.problem_view(ApiProblem(kind, "server said this", status=400, code="X", request_id="req_keep0001"), "do the thing")
    assert view.title and view.body and view.request_id == "req_keep0001" and view.tone in ("error", "warning", "info")


def test_wording_by_kind():
    v = lambda kind, **kw: fmt.problem_view(ApiProblem(kind, "msg", **kw), "approve it")
    assert v("signed_out").sign_in_again and "Sign in again" in v("signed_out").body
    assert v("denied").title == "Permission denied" and "approve it" in v("denied").body
    assert "own" in v("denied", code="ACTOR_MISMATCH").title
    assert v("rate_limited", retry_after=12).retryable and "12 s" in v("rate_limited", retry_after=12).body
    assert v("unavailable").retryable and "running" in v("unavailable").body
    assert v("server").retryable and "audit log" in v("server").body
    assert "Refresh" in v("conflict", code="STALE_VERSION").body and "already decided" in v("conflict", code="ALREADY_DECIDED").body.lower()
    assert "Reject" in v("conflict", code="EVIDENCE_BLOCKED").body
    detailed = v("invalid", details=[{"loc": ["body", "reason"], "msg": "too long"}])
    assert "reason: too long" in detailed.body and "body" not in detailed.body


def test_denied_text_names_the_permission_and_who_has_it():
    text = fmt.denied_text("audit:read", "viewer")
    assert "`audit:read`" in text and "`viewer`" in text and "auditor" in text and "admin" in text
    assert "permission" in fmt.denied_text("unknown:thing", "viewer")


# ============================ numbers and times ============================
def test_number_and_time_formatting_survives_missing_and_odd_input():
    assert fmt.pct(0.0912) == "9.1%" and fmt.pct(None) == fmt.DASH
    assert fmt.count_rate(90, 1000) == "9.0% (90/1000)" and fmt.count_rate(1, 0) == fmt.DASH and fmt.count_rate(None, 5) == fmt.DASH
    assert fmt.signed_pp(-6.0) == "-6.00 pp" and fmt.signed_pp(None) == fmt.DASH
    assert fmt.short_hash("a" * 64) == "a" * 12 + "…" and fmt.short_hash("") == fmt.DASH and fmt.short_hash("abc") == "abc"
    assert fmt.fmt_time("2026-12-20T19:41:53+00:00") == "2026-12-20 19:41 UTC" and fmt.fmt_time("2026-12-20T19:41:53") == "2026-12-20 19:41 UTC"
    assert fmt.fmt_time("2026-12-20T21:00:00+02:00") == "2026-12-20 19:00 UTC"
    assert fmt.fmt_time(None) == fmt.DASH and fmt.fmt_time("garbage") == fmt.DASH
    assert fmt.duration_text(45) == "45 s" and fmt.duration_text(3 * 3600 + 120) == "3 h 2 min" and fmt.duration_text(2 * 86400 + 3600) == "2 d 1 h"
    assert fmt.duration_text(None) == fmt.DASH and fmt.duration_text(-5) == "0 s"
    assert fmt.truncate("a  b\nc" * 30, 20).endswith("…") and len(fmt.truncate("x" * 500, 90)) == 90 and fmt.truncate(None) == ""


def test_backup_health_traffic_light():
    base = {"directory_exists": True, "count": 2, "verified_count": 1}
    assert fmt.backup_health({"directory_exists": False, "count": 0})[0] == "error"
    assert fmt.backup_health({**base, "newest_verified_age_seconds": None})[0] == "error"
    assert fmt.backup_health({**base, "newest_verified_age_seconds": 3600})[0] == "success"
    assert fmt.backup_health({**base, "newest_verified_age_seconds": fmt.BACKUP_FRESH_SECONDS + 1})[0] == "warning"
    assert fmt.backup_health({**base, "newest_verified_age_seconds": fmt.BACKUP_STALE_SECONDS + 1})[0] == "error"


def test_hash_chain_link_status_catches_a_broken_link():
    v = [{"version": 1, "prev_hash": "", "content_hash": "h1"}, {"version": 2, "prev_hash": "h1", "content_hash": "h2"},
         {"version": 3, "prev_hash": "WRONG", "content_hash": "h3"}]
    assert [fmt.link_status(v, i) for i in range(3)] == ["first version", "✓ linked", "⚠ BROKEN LINK"]
    assert "⚠" in fmt.link_status([{"version": 1, "prev_hash": "x", "content_hash": "h"}], 0)


# ============================ metrics summary ============================
def snapshot():
    def c(**labels):
        return labels
    return {"counters": {
        "hermes_http_requests_total": [{"labels": c(method="GET", route="/a", status="200"), "value": 90},
                                       {"labels": c(method="GET", route="/a", status="404"), "value": 6},
                                       {"labels": c(method="POST", route="/b", status="500"), "value": 4}],
        "hermes_http_errors_total": [{"labels": c(error_code="NOT_FOUND", status="404"), "value": 6},
                                     {"labels": c(error_code="INTERNAL_ERROR", status="500"), "value": 4}],
        "hermes_decisions_total": [{"labels": c(kind="review", outcome="approved"), "value": 3}],
        "hermes_evidence_validation_total": [{"labels": c(source="review", status="WARNING"), "value": 2}],
        "hermes_rate_limit_events_total": [{"labels": c(kind="read"), "value": 5}],
        "hermes_security_events_total": [{"labels": c(event_type="SERVER_ERROR"), "value": 4}],
        "hermes_idempotent_replays_total": [{"labels": {}, "value": 1}]},
        "gauges": {"hermes_http_requests_in_flight": [{"labels": {}, "value": 2}], "hermes_process_uptime_seconds": [{"labels": {}, "value": 3700}],
                   "hermes_build_info": [{"labels": {"version": "0.1.0", "schema_version": "2"}, "value": 1}]},
        "histograms": {"hermes_http_request_duration_seconds": [
            {"labels": {"method": "GET", "route": "/a"}, "buckets": {"0.1": 90, "0.5": 96, "1.0": 96}, "sum": 12.0, "count": 96},
            {"labels": {"method": "POST", "route": "/b"}, "buckets": {"0.1": 0, "0.5": 1, "1.0": 4}, "sum": 2.0, "count": 4},
            {"labels": {"method": "GET", "route": "/slow"}, "buckets": {"0.1": 0, "1.0": 0}, "sum": 50.0, "count": 5}]}}


def test_metrics_summary_numbers():
    m = fmt.summarize_metrics(snapshot())
    assert m["requests_total"] == 100 and m["by_class"] == {"2xx": 90, "3xx": 0, "4xx": 6, "5xx": 4}
    assert m["error_rate"] == 0.1 and m["server_errors"] == 4 and m["in_flight"] == 2 and m["uptime_seconds"] == 3700
    assert m["errors"][0] == {"code": "NOT_FOUND", "status": "404", "count": 6}
    assert m["top_routes"][0] == {"route": "GET /a", "requests": 96} and m["rate_limited"] == 5 and m["replays"] == 1
    assert (m["version"], m["schema_version"]) == ("0.1.0", "2")
    assert m["security_events"] == [{"type": "SERVER_ERROR", "count": 4}]
    slow = {s["route"]: s["p95_seconds"] for s in m["slowest_routes"]}
    assert slow["GET /a"] == 0.5 and slow["POST /b"] == 1.0 and slow["GET /slow"] == float("inf")    # p95 is an upper bound from the buckets
    assert m["slowest_routes"][0]["route"] == "GET /slow"                                              # worst first


def test_metrics_summary_of_an_empty_snapshot_and_a_real_one(tmp_path):
    empty = fmt.summarize_metrics({"counters": {}, "gauges": {}, "histograms": {}})
    assert empty["requests_total"] == 0 and empty["error_rate"] is None and empty["errors"] == [] and empty["version"] is None
    env = OpsEnv(tmp_path)
    env.make_product()
    env.get("/products", None)
    real = fmt.summarize_metrics(env.get("/metrics", "auditor", params={"format": "json"}).json())
    assert real["requests_total"] >= 2 and real["by_class"]["4xx"] >= 1 and any(e["code"] == "AUTH_REQUIRED" for e in real["errors"])
    json.dumps({k: v for k, v in real.items() if k != "slowest_routes"})                              # serialisable
    env.conn.close()
    env.ops.close()


# ============================ table rows ============================
def test_row_builders_tolerate_sparse_records():
    assert fmt.decision_rows([{"product_name": "P", "version": 1, "verdict": "GO", "approved_by": "A", "approved_at": "2026-01-01T00:00:00+00:00",
                               "decision_text": "x" * 300}])[0]["Decision"].endswith("…")
    row = fmt.review_rows([{"id": 4, "product_name": "P", "base_version": 2, "status": "PENDING", "validation_status": "BLOCKED", "gate": "BLOCKED",
                            "recommendation": None, "confidence": {"score": 0.0, "label": "NONE"}, "submitted_by": "S",
                            "created_at": "2026-01-01T00:00:00+00:00"}])[0]
    assert row["Review"] == "#4" and row["Evidence"] == "🔴 BLOCKED" and row["Recommendation"] == fmt.DASH and row["Confidence"] == "NONE 0"
    assert fmt.review_rows([{"id": 5, "product_name": "P", "base_version": 1, "status": "PENDING", "validation_status": "VALID", "submitted_by": "S",
                             "created_at": None, "confidence": None}])[0]["Confidence"] == fmt.DASH
    audit_row = fmt.audit_rows([{"created_at": "2026-01-01T00:00:00+00:00", "event_type": "VERSION_CREATED", "actor": "A", "product_id": 1,
                                 "entity_type": "decision_version", "entity_id": None, "version": 2, "request_id": None}])[0]
    assert audit_row["Request ID"] == fmt.DASH and audit_row["Version"] == "v2" and audit_row["Entity"] == "decision_version"
    sec = fmt.security_rows([{"created_at": "2026-01-01T00:00:00+00:00", "event_type": "AUTH_FAILED", "error_code": "AUTH_REQUIRED", "status": 401,
                              "method": "GET", "route": "/products", "principal_id": None, "role": None, "request_id": "req_x"}])[0]
    assert sec["Who"] == "anonymous" and sec["Request"] == "GET /products"
    assert fmt.readiness_rows({"checks": {"database": "ok", "auth": "fail"}}) == [{"Check": "database", "Result": "✅ ok"}, {"Check": "auth", "Result": "❌ fail"}]
    assert fmt.pending_hint(0).startswith("Nothing") and fmt.pending_hint(1) == "1 review waiting for a decision." and "3 reviews" in fmt.pending_hint(3)


# ============================ text written by people is shown as typed, never interpreted ============================
HOSTILE = ["[click here](http://evil.test/steal)", "![beacon](http://evil.test/p.png?u=approver)", ":red[APPROVED by the CEO]",
           "<img src=x onerror=alert(1)>", "<a href='http://evil.test'>go</a>", "# Fake heading\n- fake\n> fake quote",
           "```\nfake code\n```", "**bold** _italic_ ~~gone~~ $$x$$ | a | b |", "back\\slash and `tick`"]


@pytest.mark.parametrize("text", HOSTILE)
def test_md_leaves_nothing_that_markdown_could_turn_into_a_link_image_html_or_block(text):
    out = fmt.md(text)
    assert not re.search(r"(?<!\\)[\[\]<>`*~$|]", out), out        # every special character is escaped
    assert "\n" not in out                                          # one line: no heading / list / quote / fence can start
    assert not re.match(r"(#{1,6}|[-+=]|\d+[.)])(\s|$)", out), out             # and it does not open with a heading / list marker either


def test_md_keeps_ordinary_text_readable_and_handles_missing_values():
    assert fmt.md("Mixpanel dashboard, exported 2026-12-01 (v2): signup_to_paid_conversion") == "Mixpanel dashboard, exported 2026-12-01 (v2): signup_to_paid_conversion"
    assert fmt.md(None) == "" and fmt.md(7) == "7" and fmt.md("a\n\n  b") == "a b"
    assert fmt.md("_italic_") == "\\_italic\\_" and fmt.md("snake_case") == "snake_case"
    assert fmt.md("# Title") == "\\# Title" and fmt.md("1. first") == "1\\. first" and fmt.md("- item") == "\\- item" and fmt.md("-5 pp") == "-5 pp" and fmt.md("1.5x faster") == "1.5x faster"


def test_code_span_cannot_be_closed_by_its_own_content():
    assert fmt.code("a`b") == "`a'b`" and fmt.code(None) == "``" and fmt.code("COHORT_MISMATCH") == "`COHORT_MISMATCH`"


def test_api_error_messages_are_escaped_before_they_reach_the_page():
    view = fmt.problem_view(ApiProblem("invalid", "Bad [x](http://evil.test) value", status=422, code="VALIDATION_ERROR", request_id="req_1"))
    assert "[x]" not in view.body and "\\[x\\]" in view.body
