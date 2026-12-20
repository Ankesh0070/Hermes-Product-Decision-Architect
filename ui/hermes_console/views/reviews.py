"""Review queue: what is waiting for a human decision, and the controls to approve, acknowledge warnings or reject.

Rules enforced here before anything is sent (the API enforces them again, and its answer always wins):
  * BLOCKED evidence is explained and cannot be approved; rejecting it is the way forward;
  * WARNING evidence needs an explicit acknowledgement tick, which is sent as acknowledge_warnings=true;
  * the confirmation phrase must be typed by the person (it names the version that will be created);
  * a rejection needs a real reason (the API would accept an empty one, the console does not);
  * the approver / reviewer name is the signed-in person's own name, never a free choice when authentication is on.
"""
import streamlit as st

from .. import auth, components, pages, renderers
from ..format import (REASON_MAX, VERDICTS, approval_phrase, confirm_matches, denied_text, fmt_time, gate_view, md, review_rows,
                      validate_reject_reason)

STATUS_OPTIONS = ("PENDING", "APPROVED", "REJECTED", "ALL")
PAGE_SIZES = (10, 25, 50, 100)
TONE_BOX = {"success": st.success, "warning": st.warning, "error": st.error, "info": st.info}


def render() -> None:
    identity, client, spec = auth.current_identity(), auth.current_client(), pages.spec("reviews")
    components.header(spec)
    if not components.require(identity, spec.permission, "see the review queue"):
        return
    flash = st.session_state.pop("hcw_rev_flash", None)
    if flash:
        st.success(flash)
    products = components.fetch("products", client.products)
    if products is None:
        return
    names = {p["product_id"]: p["name"] for p in products["products"]}

    with st.container(border=True):
        a, b, c, d = st.columns(4)
        status = a.radio("Status", STATUS_OPTIONS, horizontal=True, key="hcw_rev_status")
        validation = b.selectbox("Evidence", [None, "VALID", "WARNING", "BLOCKED"], format_func=lambda v: "Any evidence" if v is None else v, key="hcw_rev_validation")
        product = c.selectbox("Product", [None, *names], format_func=lambda i: "All products" if i is None else names[i], key="hcw_rev_product")
        size = d.selectbox("Page size", PAGE_SIZES, index=1, key="hcw_rev_size")
    params = {"status": None if status == "ALL" else status, "validation_status": validation, "product_id": product, "limit": size,
              "order": "asc" if status == "PENDING" else "desc"}
    cursor = components.pager_cursor("reviews", tuple(sorted((k, str(v)) for k, v in params.items())))
    page = components.fetch("the review queue", client.review_queue, cursor=cursor, **params)
    if page is None:
        return
    counts = page["counts"]
    st.caption(f"Pending **{counts['PENDING']}** · Approved **{counts['APPROVED']}** · Rejected **{counts['REJECTED']}** (all products)")
    items = page["reviews"]
    if not items:
        unfiltered = status == "PENDING" and not validation and not product
        components.empty("The queue is empty: nothing is waiting for a decision." if unfiltered else "No reviews match these filters.",
                         "New evidence appears here when an analyst submits a review." if unfiltered else "Change the status or clear a filter.")
        components.pager("reviews", page, "reviews")
        return
    st.dataframe(review_rows(items), hide_index=True)
    components.pager("reviews", page, "reviews")
    labels = {r["id"]: f"#{r['id']} · {r['product_name']} · {r['validation_status']} · {r['status']}" for r in items}
    chosen = st.selectbox("Open a review", list(labels), format_func=lambda k: labels.get(k, str(k)), key="hcw_rev_open")
    _panel(identity, client, chosen)


def _panel(identity, client, review_id: int) -> None:
    review = components.fetch("the review", client.review, review_id)
    if review is None:
        return
    st.divider()
    st.subheader(f"Review #{review['id']}")
    st.caption(f"Submitted by {md(review['submitted_by'])} · {fmt_time(review['created_at'])} · compared with approved v{review['base_version']} "
               f"· evidence status {review['validation_status']}")
    gate = gate_view(review)
    TONE_BOX[gate.tone](f"**{gate.headline}**")
    for line in gate.why:
        st.markdown(f"- {line}")
    for step in gate.next_steps:
        st.caption(f"→ {step}")
    result = review.get("result") or {}
    tabs = st.tabs(["Evidence & validation", "Metric change", "Contradictions", "Intelligence & confidence"])
    with tabs[0]:
        renderers.evidence_item({**review, "issues": review.get("issues", [])}, heading=f"Review #{review['id']} evidence")
    with tabs[1]:
        renderers.comparison(result)
        renderers.calculation(result.get("calculation") or {})
        if result.get("summary"):
            st.caption(md(result["summary"]))
    with tabs[2]:
        renderers.contradictions(result.get("contradictions") or {})
    with tabs[3]:
        renderers.intelligence(result.get("intelligence"))
    st.markdown("### Decision")
    _decision_area(identity, client, review, gate)


def _decision_area(identity, client, review: dict, gate) -> None:
    if gate.decided:
        st.info(gate.headline)
        if review["status"] == "REJECTED" and identity.can("audit:read"):
            events = components.fetch("the rejection note", client.audit_events, entity_type="review", entity_id=review["id"],
                                      event_type="REVIEW_REJECTED", limit=1)
            if events and events["events"]:
                st.markdown(f"**Reason given:** {md(events['events'][0]['detail'].get('reason')) or '(none recorded)'}")
        return
    if not identity.can("decision:approve"):
        st.info("You can read this review, but you cannot approve or reject it. " + denied_text("decision:approve", identity.role))
        return
    name = identity.actor
    if not name:
        if not identity.auth_disabled:
            st.error("Your API key has no person's name attached, so decisions cannot be recorded under your name. Ask for a named key.")
            return
        name = st.text_input("Your name (recorded with the decision)", key="hcw_rev_name", max_chars=120).strip()
    else:
        st.caption(f"Recorded as **{md(name)}**: decisions are always made under your own name.")
    if not name:
        st.warning("Enter your name to enable the decision buttons.")
        return
    left, right = st.columns(2)
    with left:
        _approve_form(client, review, gate, name)
    with right:
        _reject_form(client, review, name)


def _approve_form(client, review: dict, gate, name: str) -> None:
    rid, base = review["id"], review["base_version"]
    st.markdown("#### Approve")
    if not gate.can_approve:
        st.caption("Approval is not available for this review: see the explanation above. You can reject it with a reason.")
        return
    revision = None
    if gate.needs_revision:
        current = components.fetch("the current decision", client.decision, review["product_id"])
        st.markdown("**Revised decision** (becomes the new version)")
        verdict = st.selectbox("Verdict", VERDICTS, index=VERDICTS.index("REVISED"), key=f"hcw_rev_verdict_{rid}")
        text = st.text_area("Decision text", value=(current or {}).get("decision_text", ""), key=f"hcw_rev_text_{rid}", max_chars=5000)
        rationale = st.text_area("Rationale: why this revision?", key=f"hcw_rev_rationale_{rid}", max_chars=5000)
        criteria = None
        if st.checkbox("Attach a numeric criterion", key=f"hcw_rev_usecrit_{rid}"):
            c1, c2 = st.columns(2)
            criteria = {"operator": c1.selectbox("Operator", [">=", ">", "<=", "<"], key=f"hcw_rev_op_{rid}"),
                        "threshold": float(c2.number_input("Threshold (a rate, e.g. 0.12)", value=0.0, format="%.4f", key=f"hcw_rev_thr_{rid}"))}
        revision = {"verdict": verdict, "decision_text": text.strip(), "rationale": rationale.strip()}
        if criteria:
            revision["criteria"] = criteria
    acknowledged = False
    if gate.needs_acknowledgement:
        acknowledged = st.checkbox("I have read the warnings above and accept them. This is recorded with my name.", key=f"hcw_rev_ack_{rid}")
    phrase = st.text_input(f"To confirm, type exactly: {approval_phrase(base)}", key=f"hcw_rev_confirm_{rid}", max_chars=100)
    if st.button(f"Approve and create v{base + 1}", type="primary", key=f"hcw_rev_approve_{rid}"):
        problems = []
        if not confirm_matches(phrase, base):
            problems.append(f"The confirmation phrase must be exactly `{approval_phrase(base)}`.")
        if gate.needs_acknowledgement and not acknowledged:
            problems.append("This evidence has warnings: tick the acknowledgement to approve.")
        if revision is not None and not (revision["decision_text"] and revision["rationale"]):
            problems.append("A revision needs the decision text and a rationale.")
        if problems:
            for problem in problems:
                st.error(problem)
            return
        body = {"approver": name, "confirm": phrase.strip(), "acknowledge_warnings": acknowledged}
        if revision is not None:
            body["revision"] = revision
        scope = f"approve_{rid}"
        out = components.act("Approving the review", client.approve_review, rid, body, idempotency_key=components.idempotency_key(scope, body))
        if out is not None:
            components.forget_idempotency(scope)
            st.session_state["hcw_rev_flash"] = f"Review #{rid} approved: decision v{out['new_version']} was created and sealed."
            st.rerun()


def _reject_form(client, review: dict, name: str) -> None:
    rid = review["id"]
    st.markdown("#### Reject")
    reason = st.text_area("Reason (required)", key=f"hcw_rev_reason_{rid}", max_chars=REASON_MAX,
                          help="Saved in the audit log with your name. Say what is wrong with the evidence.")
    st.caption("Rejecting is final: a rejected review cannot be reopened. The decision stays as it is.")
    if st.button("Reject review", key=f"hcw_rev_reject_{rid}"):
        valid, cleaned, message = validate_reject_reason(reason)
        if not valid:
            st.error(message)
            return
        scope = f"reject_{rid}"
        body = {"reviewer": name, "reason": cleaned}
        out = components.act("Rejecting the review", client.reject_review, rid, name, cleaned,
                             idempotency_key=components.idempotency_key(scope, body))
        if out is not None:
            components.forget_idempotency(scope)
            st.session_state["hcw_rev_flash"] = f"Review #{rid} rejected. The approved decision is unchanged."
            st.rerun()
