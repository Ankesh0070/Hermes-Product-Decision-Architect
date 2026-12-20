"""Shared renderers (Streamlit): the same evidence / calculation / contradictions / intelligence blocks are used by the
decision detail page, the review queue and the workbench, so a number is always shown the same way."""
import streamlit as st

from .format import DASH, badge, code, count_rate, fmt_time, md, pct, short_hash, signed_pp

SEVERITY_ICON = {"BLOCKED": "🔴", "HIGH": "🔴", "WARNING": "🟠", "MEDIUM": "🟠", "LOW": "🟡", "INFO": "ℹ️", "NONE": "🟢"}


def issues(items: list, empty_text: str = "No validation issues.") -> None:
    if not items:
        st.caption(empty_text)
        return
    for item in items:
        icon = SEVERITY_ICON.get(item.get("severity", ""), "•")
        st.markdown(f"{icon} **{item.get('severity', '')}** · {md(item.get('message', ''))} {code(item.get('code', ''))}")


def decision_summary(decision: dict) -> None:
    left, right = st.columns([1, 2])
    with left:
        st.metric("Verdict", decision["verdict"])
        st.caption(f"v{decision['version']} · origin: {decision.get('origin', DASH)}")
        st.caption(f"Approved by **{md(decision['approved_by'])}** · {fmt_time(decision['approved_at'])}")
    with right:
        st.markdown(f"**Decision.** {md(decision['decision_text'])}")
        st.markdown(f"**Metric.** {code(decision['metric_name'])} — {md(decision['definition'])}")
        st.markdown(f"**Cohort.** {md(decision['cohort'])} · **Window** {md(decision['window_start'])} → {md(decision['window_end'])}")
        st.markdown(f"**Baseline.** {count_rate(decision['baseline_numerator'], decision['baseline_denominator'])}")
        criteria = decision.get("criteria")
        st.markdown("**Criterion.** " + (f"rate {criteria['operator']} {criteria['threshold']:.4g}" if criteria else "none saved: no pass/fail check"))
    if decision.get("change_summary"):
        st.markdown(f"**What changed.** {md(decision['change_summary'])}")
    with st.expander("Integrity"):
        st.markdown(f"Content hash `{decision['content_hash']}`")
        st.markdown(f"Previous hash `{decision['prev_hash'] or DASH}`")
        st.caption("Each version stores a hash of its content and the previous version's hash. Editing history breaks the chain.")


def evidence_item(item: dict, heading: str = "Evidence") -> None:
    """One evidence record: a draft-evidence row, or the evidence carried by a review."""
    st.markdown(f"**{heading}** · {badge(item.get('validation_status'))}")
    st.markdown(f"Source: {md(item.get('source')) or '⚠ none given'} · Cohort: {md(item.get('cohort', DASH))} · "
                f"Window {md(item.get('window_start', DASH))} → {md(item.get('window_end', DASH))}")
    st.markdown(f"Result: **{count_rate(item.get('numerator'), item.get('denominator'))}** · metric {code(item.get('metric_name', DASH))}")
    if item.get("notes"):
        st.caption(f"Notes: {md(item['notes'])}")
    issues(item.get("issues", []))


def comparison(result: dict) -> None:
    c = (result or {}).get("comparison")
    if not c:
        st.caption("No comparison: the evidence was not comparable.")
        return
    base, ev = c["baseline"], c["evidence"]
    st.table([{"": f"Approved decision v{base['version']} ({base['verdict']})", "Rate": pct(base["rate"]),
               "Count": f"{base['numerator']}/{base['denominator']}", "Window": f"{base['window'][0]} → {base['window'][1]}"},
              {"": "New evidence", "Rate": pct(ev["rate"]), "Count": f"{ev['numerator']}/{ev['denominator']}",
               "Window": f"{ev['window'][0]} → {ev['window'][1]}"}])


def calculation(calc: dict) -> None:
    if not calc:
        st.caption("No calculation was run (the evidence was blocked).")
        return
    a, b, c, d = st.columns(4)
    a.metric("Baseline rate", pct(calc["baseline_rate"]))
    b.metric("Evidence rate", pct(calc["evidence_rate"]))
    c.metric("Change", signed_pp(calc["absolute_change_pp"]), f"{calc['relative_change_pct']:+.1f}% relative", delta_color="off")
    d.metric("p-value", f"{calc['p_value']:.3g}", "significant" if calc["significant"] else "not significant", delta_color="off")
    low, high = calc["ci95_diff_pp"]
    st.caption(f"95% CI of the difference: {low:+.2f} to {high:+.2f} pp · z = {calc['z']:.2f} · direction: {calc['direction']} · "
               f"n = {calc['baseline_n']} → {calc['evidence_n']}" + (" · ⚠ small sample" if calc.get("small_sample") else ""))


def contradictions(block: dict) -> None:
    items = (block or {}).get("items", [])
    if block and block.get("reliable") is False:
        st.warning("The contradiction check is marked unreliable for this evidence.")
    if not items:
        st.success("No contradictions found between the evidence and the approved decision.")
        return
    for item in items:
        icon = SEVERITY_ICON.get(item.get("severity", ""), "•")
        st.markdown(f"{icon} **{item.get('severity', '')}** · {md(item.get('message', ''))} {code(item.get('code', ''))}")


def intelligence(intel: dict) -> None:
    if not intel:
        st.info("This review pre-dates the intelligence layer: no confidence score or recommendation was stored.")
        return
    conf, sev, rec = intel["confidence"], intel["severity"], intel["executive_recommendation"]
    a, b, c = st.columns(3)
    a.metric("Confidence", f"{conf['score']:.0f} / 100", conf["label"], delta_color="off")
    b.metric("Severity", sev["level"])
    c.metric("Recommended action", rec["action"], rec["urgency"], delta_color="off")
    st.progress(min(max(conf["score"] / 100, 0.0), 1.0), text=f"Confidence ({conf['method']}): {conf['label']}")
    st.markdown(f"**{md(rec['headline'])}**")
    for line in conf.get("explanation", []):
        st.caption("• " + md(line))
    if sev.get("drivers") or sev.get("reason"):
        st.markdown("**Why this severity.** " + md("; ".join(map(str, sev.get("drivers", []))) or str(sev.get("reason"))))
    findings = intel.get("findings", [])
    if findings:
        st.markdown("**Findings**")
        for f in findings:
            st.markdown(f"{SEVERITY_ICON.get(f.get('severity', ''), '•')} {md(f.get('message', ''))} {code(f.get('code', ''))} · _{md(f.get('source', ''))}_")
    trend = intel.get("trend") or {}
    if trend.get("n_points"):
        st.markdown(f"**Trend** · {trend['direction']} over {trend['n_points']} measurements" +
                    ("" if trend.get("reliable") else " · ⚠ not reliable"))
        st.dataframe([{"Measurement": p["label"], "Window": f"{p['window'][0]} → {p['window'][1]}", "Rate": pct(p["rate"]), "n": p["n"]}
                      for p in trend["points"]], hide_index=True)
        if trend.get("note"):
            st.caption(md(trend["note"]))
    why = rec.get("rationale", {})
    for title, key in (("Facts", "facts"), ("Calculations", "calculations"), ("Assumptions", "assumptions"), ("Caveats", "caveats")):
        if why.get(key):
            with st.expander(title):
                for line in why[key]:
                    st.markdown(f"- {md(line)}")
    if rec.get("next_steps"):
        st.markdown("**Next steps**")
        for step in rec["next_steps"]:
            st.markdown(f"- {md(step)}")
    if rec.get("requires_human_approval", True):
        st.caption("A human must approve any change: this recommendation never changes a decision by itself.")


def review_body(review: dict) -> None:
    """Everything known about a review's evidence: status, comparison, change, contradictions, intelligence."""
    result = review.get("result") or {}
    evidence_item({**review, "issues": review.get("issues", [])}, heading=f"Review #{review['id']} evidence")
    st.markdown("**Comparison with the approved decision**")
    comparison(result)
    calculation(result.get("calculation") or {})
    st.markdown("**Contradictions**")
    contradictions(result.get("contradictions") or {})
    st.markdown("**Decision intelligence**")
    intelligence(result.get("intelligence"))


def version_chip(version: dict) -> str:
    return f"v{version['version']} · {version['verdict']} · {short_hash(version['content_hash'], 10)}"


def proposal(pr: dict) -> None:
    """An AI proposal (POST /analyses/{id}/propose), as the original console showed it."""
    p = pr["proposal"]
    st.subheader(f"Verdict: {p['action']}")
    st.markdown(f"**{md(p['verdict_line'])}**")
    if p.get("light_humour"):
        st.caption(md(p["light_humour"]))
    for note in p.get("guardrail_notes", []):
        st.warning(md(note))
    c1, c2, c3 = st.columns(3)
    with c1:
        st.markdown("##### Facts")
        for f in p.get("facts", []):
            st.markdown(f"- {md(f['text'])}  _(evidence #{f['evidence_id']})_" if f.get("evidence_id") else f"- {md(f['text'])}  _(decision)_")
    with c2:
        st.markdown("##### Calculations (engine)")
        for c in p.get("calculations", []):
            st.markdown(f"- **{md(c['label'])}**: {md(c['value'])}")
    with c3:
        st.markdown("##### Assumptions")
        for a in p.get("assumptions", []):
            st.markdown(f"- {md(a)}")
    st.markdown(f"**Comparability:** {md(p.get('comparability', DASH))}")
    for i in p.get("issues", []):
        st.markdown(f"- {md('[' + str(i['severity']) + ']')} {md(i['message'])}")
    for c in (p.get("contradictions") or {}).get("items", []):
        st.markdown(f"- Contradiction {md('[' + str(c['severity']) + ']')}: {md(c['message'])}")
    st.markdown("**Rationale:** " + md(p.get("rationale", "")))
    if p.get("revised_decision_text"):
        st.info(md(p["revised_decision_text"]))
    if p.get("open_questions"):
        st.markdown("**Open questions:** " + md("; ".join(p["open_questions"])))
