"""Workbench: the original console's two write flows, now permission-aware.
  1. create a product with its v1 decision (POST /products)
  2. submit new evidence -> analysis -> AI proposal -> approve or reject it (the proposal flow)
Decision history moved to the Version timeline page; the review queue is the preferred way to act on new evidence."""
import streamlit as st

from .. import auth, components, pages, renderers
from ..format import VERDICTS, approval_phrase, denied_text, md


def _who(identity, key: str):
    """The name a decision is recorded under: the signed-in person's own, or typed in when the API runs without auth."""
    if identity.actor:
        st.caption(f"Recorded as **{md(identity.actor)}**.")
        return identity.actor
    if identity.auth_disabled:
        return st.text_input("Your name", key=key, max_chars=120).strip() or None
    st.error("Your API key has no person's name attached, so this cannot be recorded under your name.")
    return None


def render() -> None:
    identity, client, spec = auth.current_identity(), auth.current_client(), pages.spec("workbench")
    components.header(spec)
    tab_new, tab_ev = st.tabs(["1. New product + decision v1", "2. New evidence → AI proposal"])
    with tab_new:
        if components.require(identity, "product:create", "create a product"):
            _new_product(identity, client)
    with tab_ev:
        if components.require(identity, "evidence:write", "submit evidence"):
            _evidence_flow(identity, client)


def _new_product(identity, client) -> None:
    who = _who(identity, "hcw_wb_creator")
    with st.form("hcw_wb_new_product"):
        name = st.text_input("Product name", max_chars=200)
        c1, c2 = st.columns(2)
        verdict = c1.selectbox("Verdict", ["GO", "NO_GO", "HOLD"])
        text = c2.text_area("Decision text", max_chars=5000)
        metric = st.text_input("Metric name", "signup_to_paid_conversion", max_chars=200)
        definition = st.text_input("Metric definition", max_chars=2000)
        num_def = st.text_input("Numerator definition", max_chars=2000)
        den_def = st.text_input("Denominator definition", max_chars=2000)
        cohort = st.text_input("Cohort", max_chars=500)
        d1, d2 = st.columns(2)
        ws, we = d1.text_input("Window start (YYYY-MM-DD)"), d2.text_input("Window end (YYYY-MM-DD)")
        n1, n2 = st.columns(2)
        bn, bd = n1.number_input("Baseline numerator", 0, step=1), n2.number_input("Baseline denominator", 1, step=1)
        use_c = st.checkbox("Add a numeric criterion")
        op = st.selectbox("Operator", [">=", ">", "<=", "<"])
        th = st.number_input("Threshold (a rate, e.g. 0.12)", value=0.0, format="%.4f")
        go = st.form_submit_button("Create v1", type="primary")
    if go:
        if not who:
            st.error("Enter your name first.")
            return
        body = {"name": name, "approved_by": who, "decision": {
            "verdict": verdict, "decision_text": text, "metric_name": metric, "definition": definition, "numerator_def": num_def,
            "denominator_def": den_def, "cohort": cohort, "window_start": ws, "window_end": we, "baseline_numerator": int(bn),
            "baseline_denominator": int(bd), "criteria": {"operator": op, "threshold": th} if use_c else None}}
        out = components.act("Creating the product", client.create_product, body, idempotency_key=components.idempotency_key("new_product", body))
        if out is not None:
            components.forget_idempotency("new_product")
            st.success(f"Product {out['product_id']} created with version {out['version']}.")


def _evidence_flow(identity, client) -> None:
    products = components.fetch("products", client.products)
    if products is None:
        return
    names = {p["product_id"]: p["name"] for p in products["products"]}
    if not names:
        components.empty("There are no products yet.", "Create one in the first tab.")
        return
    if not identity.can("proposal:write"):
        components.denied(identity, "proposal:write", "ask the model for a proposal")
        return
    st.caption("This sends the evidence's numbers to the language model once, to draft a proposal. Nothing changes until a person approves it.")
    with st.form("hcw_wb_evidence"):
        pid = st.selectbox("Product", list(names), format_func=lambda k: names.get(k, str(k)))
        metric, definition = st.text_input("Metric name"), st.text_input("Metric definition")
        num_def, den_def, cohort = st.text_input("Numerator definition"), st.text_input("Denominator definition"), st.text_input("Cohort")
        d1, d2 = st.columns(2)
        ws, we = d1.text_input("Window start"), d2.text_input("Window end")
        n1, n2 = st.columns(2)
        num, den = n1.number_input("Numerator", 0, step=1), n2.number_input("Denominator", 1, step=1)
        source, notes = st.text_input("Source (dashboard / query / report)"), st.text_area("Notes")
        go = st.form_submit_button("Submit, analyze and propose", type="primary")
    if go:
        evidence = components.act("Submitting the evidence", client.submit_evidence, pid, {
            "metric_name": metric, "definition": definition, "numerator_def": num_def, "denominator_def": den_def, "cohort": cohort,
            "window_start": ws, "window_end": we, "numerator": int(num), "denominator": int(den), "source": source, "notes": notes})
        analysis = evidence and components.act("Analysing the evidence", client.analyze, evidence["evidence_id"])
        proposal = analysis and components.act("Asking the model for a proposal", client.propose, analysis["id"])
        if proposal:
            st.session_state["hcw_wb_proposal"] = proposal
    proposal = st.session_state.get("hcw_wb_proposal")
    if not proposal:
        return
    renderers.proposal(proposal)
    st.divider()
    if not identity.can("decision:approve"):
        st.info("You can submit evidence and read the proposal, but approving or rejecting it " + denied_text("decision:approve", identity.role))
        return
    who = _who(identity, "hcw_wb_decider")
    phrase = st.text_input(f"To approve, type exactly: {approval_phrase(proposal['base_version'])}", key="hcw_wb_confirm")
    a, b = st.columns(2)
    if a.button("Approve", disabled=proposal["action"] == "NEED_MORE_EVIDENCE" or not who, key="hcw_wb_approve"):
        out = components.act("Approving the proposal", client.approve_proposal, proposal["id"], who, phrase.strip())
        if out is not None:
            st.success(f"Version {out['new_version']} saved (immutable).")
            del st.session_state["hcw_wb_proposal"]
    if b.button("Reject", disabled=not who, key="hcw_wb_reject"):
        if components.act("Rejecting the proposal", client.reject_proposal, proposal["id"], who) is not None:
            st.info("Proposal rejected. The decision is unchanged.")
            del st.session_state["hcw_wb_proposal"]
