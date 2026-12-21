"""Dashboard overview: totals, pending work, evidence validation, decision outcomes, confidence, system health."""
import streamlit as st

from .. import auth, components, pages
from ..format import DASH, STATUS_BADGE, md, pending_hint, readiness_rows


def render() -> None:
    identity, client, spec = auth.current_identity(), auth.current_client(), pages.spec("overview")
    components.header(spec)
    if not components.require(identity, spec.permission, "see the overview"):
        return
    data = components.fetch("the overview", client.overview)
    if data is None:
        return
    totals, pending, evidence, decisions, confidence = (data[k] for k in ("totals", "pending", "evidence", "decisions", "confidence"))

    if not totals["products"]:
        components.empty("No decisions have been recorded yet.",
                         "Create the first product and its v1 decision from the Workbench page." if identity.can("product:create")
                         else "Ask someone with the approver role to create the first product.")
    st.subheader("Work waiting")
    a, b, c, d = st.columns(4)
    a.metric("Pending reviews", pending["reviews"])
    b.metric("Pending drafts", pending["drafts"])
    c.metric("Pending AI proposals", pending["proposals"])
    d.metric("Products · versions", f"{totals['products']} · {totals['decision_versions']}", help="Products, and approved decision versions across all of them.")
    st.caption(pending_hint(pending["reviews"]))
    if pending["reviews"]:
        st.page_link("console_pages/reviews.py", label="Open the review queue →")

    st.subheader("Evidence validation")
    cols = st.columns(4)
    for col, status in zip(cols, ("VALID", "WARNING", "BLOCKED")):
        col.metric(STATUS_BADGE[status], evidence[status])
    cols[3].metric("Evidence records", evidence["total"])
    st.caption("Counts every review submission and every piece of draft evidence. BLOCKED evidence can never be approved.")

    st.subheader("Decision outcomes")
    approved, rejected = decisions["approved"], decisions["rejected"]
    a, b, c = st.columns(3)
    a.metric("Approved", approved)
    b.metric("Rejected", rejected)
    c.metric("Approval rate", f"{approved / (approved + rejected) * 100:.0f}%" if approved + rejected else DASH)
    st.dataframe([{"Kind": kind, **counts} for kind, counts in decisions["by_kind"].items()], hide_index=True)

    st.subheader("Confidence")
    labels = confidence["labels"]
    a, b, c, d = st.columns(4)
    a.metric("Average score", f"{confidence['average_score']:.0f} / 100" if confidence["average_score"] is not None else DASH)
    b.metric("High · Medium · Low", f"{labels['HIGH']} · {labels['MEDIUM']} · {labels['LOW']}")
    c.metric("Unassessed", labels["NONE"], help="Reviews with no confidence score: their evidence was blocked, so nothing was computed.")
    d.metric("Lowest score", f"{confidence['lowest_score']:.0f}" if confidence["lowest_score"] is not None else DASH)
    st.caption(f"From the frozen intelligence of {confidence['scored']} scored reviews ({confidence['basis']}). "
               + (f"{confidence['without_intelligence']} older reviews have no score." if confidence["without_intelligence"] else ""))

    st.subheader("System health")
    try:
        status, body = client.ready()
    except Exception as problem:                                    # noqa: BLE001 - health must never break the dashboard
        st.warning(f"Readiness could not be read: {md(getattr(problem, 'message', 'the API did not answer'))}")
        return
    if status == 200:
        st.success(f"API is **{md(body.get('status', 'ready'))}**." + (" Started with degraded integrity checks." if body.get("integrity") == "degraded" else ""))
    else:
        st.error(f"API is **{md(body.get('status', 'not ready'))}**: it is not accepting work reliably. See Operations.")
    st.dataframe(readiness_rows(body), hide_index=True)
    st.caption(f"Generated {data['generated_at']} (server clock).")
