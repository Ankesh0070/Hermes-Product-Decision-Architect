"""Operations: health and readiness, metrics, backup status, recent errors. Read-only: there is no restore, delete,
key-management or configuration control here on purpose (those are runbook actions for an administrator's shell)."""
import streamlit as st

from .. import auth, components, pages
from ..client import ApiProblem
from ..format import (DASH, SECURITY_EVENT_TYPES, backup_health, code, duration_text, fmt_time, md, pct, readiness_rows,
                      security_rows, summarize_metrics)

TONE_BOX = {"success": st.success, "warning": st.warning, "error": st.error}


def render() -> None:
    identity, client, spec = auth.current_identity(), auth.current_client(), pages.spec("operations")
    components.header(spec)
    tabs = st.tabs(["Health & readiness", "Metrics", "Backups", "Recent errors"])
    with tabs[0]:
        _health(client)
    with tabs[1]:
        if components.require(identity, "metrics:read", "read the metrics"):
            _metrics(client)
    with tabs[2]:
        if components.require(identity, "metrics:read", "see backup status"):
            _backups(client)
    with tabs[3]:
        if components.require(identity, "security:read", "read the security events"):
            _errors(identity, client)


def _health(client) -> None:
    try:
        with st.spinner("Checking the API…"):
            _, live = client.live()
            status, ready = client.ready()
    except ApiProblem as problem:
        components.show_problem(problem, "check health")
        return
    a, b = st.columns(2)
    a.metric("Liveness", live.get("status", "unknown"), help="The process is up and answering. It checks nothing else.")
    b.metric("Readiness", ready.get("status", "unknown"), help="Start-up checks passed, database and operational store answer, auth is usable, not draining.")
    if status == 200:
        st.success("Ready: the API can take work." + (" It started with degraded integrity checks." if ready.get("integrity") == "degraded" else ""))
    else:
        st.error(f"Not ready ({md(ready.get('status', 'unknown'))}). The failing checks are marked below. See docs/RUNBOOK.md.")
    st.dataframe(readiness_rows(ready), hide_index=True)


def _metrics(client) -> None:
    snapshot = components.fetch("metrics", client.metrics)
    if snapshot is None:
        return
    m = summarize_metrics(snapshot)
    a, b, c, d = st.columns(4)
    a.metric("Requests since start", m["requests_total"])
    b.metric("Error rate (4xx+5xx)", pct(m["error_rate"]) if m["error_rate"] is not None else DASH)
    c.metric("Server errors (5xx)", m["server_errors"])
    d.metric("Uptime", duration_text(m["uptime_seconds"]))
    a, b, c, d = st.columns(4)
    a.metric("In flight", m["in_flight"] if m["in_flight"] is not None else DASH)
    b.metric("Rate-limited", m["rate_limited"])
    c.metric("Idempotent replays", m["replays"])
    d.metric("Build · schema", f"{m['version'] or DASH} · {m['schema_version'] or DASH}")
    st.caption("Counters are per API process and reset when it restarts. Use the Prometheus endpoint for long-term history.")
    if not m["requests_total"]:
        components.empty("No requests have been counted yet.")
        return
    left, right = st.columns(2)
    with left:
        st.markdown("**Errors by code**")
        st.dataframe(m["errors"] or [{"code": "none", "status": "", "count": 0}], hide_index=True)
        st.markdown("**Most-called routes**")
        st.dataframe(m["top_routes"], hide_index=True)
    with right:
        st.markdown("**Slowest routes (p95 upper bound, seconds)**")
        st.dataframe([{"route": s["route"], "requests": s["requests"], "p95 ≤ s": ("> 10" if s["p95_seconds"] == float("inf") else s["p95_seconds"]),
                       "mean s": s["mean_seconds"]} for s in m["slowest_routes"]], hide_index=True)
        st.markdown("**Security events by type**")
        st.dataframe(m["security_events"] or [{"type": "none", "count": 0}], hide_index=True)
    if m["decisions"] or m["validation"]:
        left, right = st.columns(2)
        left.markdown("**Decisions made**")
        left.dataframe(m["decisions"] or [{"kind": "none", "outcome": "", "count": 0}], hide_index=True)
        right.markdown("**Evidence validated**")
        right.dataframe(m["validation"] or [{"source": "none", "status": "", "count": 0}], hide_index=True)


def _backups(client) -> None:
    status = components.fetch("backup status", client.backups)
    if status is None:
        return
    tone, headline = backup_health(status)
    TONE_BOX[tone](headline)
    a, b, c = st.columns(3)
    a.metric("Backups found", status["count"])
    b.metric("Verified", status["verified_count"])
    c.metric("Newest verified", fmt_time(status["newest_verified_at"]))
    if not status["backups"]:
        components.empty("No backups to list.", "Take one from a shell on the server: `python -m app.operations backup` (see docs/OPERATIONS.md).")
    else:
        st.dataframe([{"Backup": b["name"], "Taken": fmt_time(b["created_at"]), "Verified": "✅ yes" if b["verified"] else "❌ NO",
                       "Size": f"{b['size_bytes'] / 1024:.0f} KiB" if b["size_bytes"] else DASH, "Schema": b["schema_version"] or DASH,
                       "Rows": ", ".join(f"{k} {v}" for k, v in (b["counts"] or {}).items()) or DASH} for b in status["backups"]],
                     hide_index=True)
    st.caption("“Verified” is the result recorded when the backup was taken (integrity and hash-chain checks). To re-check a file now, run "
               "`python -m app.operations verify-backup <file>` on the server. This page cannot take, restore or delete backups.")


def _errors(identity, client) -> None:
    a, b = st.columns(2)
    kind = a.selectbox("Event type", [None, *SECURITY_EVENT_TYPES], format_func=lambda v: "All refused or failed requests" if v is None else v, key="hcw_err_type")
    size = b.selectbox("Page size", (25, 50, 100, 200), index=1, key="hcw_err_size")
    cursor = components.pager_cursor("errors", (kind, size))
    page = components.fetch("recent errors", client.security_events, event_type=kind, limit=size, before_id=cursor)
    if page is None:
        return
    events = page["events"]
    if not events:
        components.empty("No refused or failed requests recorded." if not kind else f"No {kind} events recorded.",
                         "A quiet log is good news: denied logins, forbidden actions, bad input and server errors would be listed here.")
        return
    server_errors = sum(1 for e in events if e["event_type"] == "SERVER_ERROR")
    (st.error if server_errors else st.info)(f"{server_errors} server error(s) on this page. Quote the request id to an engineer." if server_errors
                                              else "No server errors on this page: these are requests that were refused or invalid.")
    st.dataframe(security_rows(events), hide_index=True)
    components.pager("errors", {"count": len(events), "limit": size, "has_more": bool(page.get("next_before_id")),
                                "next_cursor": page.get("next_before_id")}, "events")
    labels = {e["id"]: f"{fmt_time(e['created_at'])} · {e['event_type']} · {e.get('error_code') or ''}" for e in events}
    chosen_id = st.selectbox("Event detail", list(labels), format_func=lambda k: labels.get(k, str(k)), key="hcw_err_open")
    chosen = next(e for e in events if e["id"] == chosen_id)
    st.markdown(f"Request ID {code(chosen.get('request_id'))} · client {code(chosen.get('client_ip') or DASH)}")
    st.json(chosen.get("detail") or {})
