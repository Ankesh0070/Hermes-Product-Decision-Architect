"""Simple UI. Run the API first:  uvicorn app.api:app --reload
Then:  streamlit run ui/streamlit_app.py"""
import os

import requests
import streamlit as st
from dotenv import load_dotenv

load_dotenv()
API = os.getenv("HERMES_API_URL", "http://127.0.0.1:8000")

st.set_page_config(page_title="Hermes Product Decision Architect", layout="wide")
st.title("Hermes Product Decision Architect")


API_KEY = os.getenv("HERMES_API_KEY", "")   # the API enforces authentication by default (docs/SECURITY.md)


def call(method: str, path: str, **kw):
    headers = dict(kw.pop("headers", {}))
    if API_KEY:
        headers["Authorization"] = f"Bearer {API_KEY}"
    r = requests.request(method, f"{API}{path}", timeout=300, headers=headers, **kw)
    if r.status_code >= 400:
        try:
            body = r.json()
            err = body.get("error") or {}
            msg = f"{err.get('code', r.status_code)}: {err.get('message') or body.get('detail', r.text)}"
            if err.get("request_id"):
                msg += f"  (request id: {err['request_id']})"
        except ValueError:
            msg = f"{r.status_code}: {r.text[:300]}"
        if r.status_code in (401, 403) and not API_KEY:
            msg += "  - set HERMES_API_KEY in .env to a key created with app.hardening.keytool"
        st.error(msg)
        return None
    return r.json()


pid = st.sidebar.number_input("Product ID", min_value=1, step=1, value=1)
tab_new, tab_ev, tab_hist = st.tabs(["1. Naya product + decision v1", "2. Naya evidence -> proposal", "3. Decision history"])

with tab_new:
    with st.form("new_product"):
        name = st.text_input("Product name")
        by = st.text_input("Approved by")
        c1, c2 = st.columns(2)
        verdict = c1.selectbox("Verdict", ["GO", "NO_GO", "HOLD"])
        text = c2.text_area("Decision text")
        metric = st.text_input("Metric name", "signup_to_paid_conversion")
        definition = st.text_input("Metric definition")
        num_def = st.text_input("Numerator definition")
        den_def = st.text_input("Denominator definition")
        cohort = st.text_input("Cohort")
        d1, d2 = st.columns(2)
        ws, we = d1.text_input("Window start (YYYY-MM-DD)"), d2.text_input("Window end (YYYY-MM-DD)")
        n1, n2 = st.columns(2)
        bn, bd = n1.number_input("Baseline numerator", 0, step=1), n2.number_input("Baseline denominator", 1, step=1)
        use_c = st.checkbox("Numeric criterion add karo")
        op = st.selectbox("Operator", [">=", ">", "<=", "<"])
        th = st.number_input("Threshold (rate, e.g. 0.12)", value=0.0, format="%.4f")
        if st.form_submit_button("Create v1"):
            body = {"name": name, "approved_by": by, "decision": {
                "verdict": verdict, "decision_text": text, "metric_name": metric, "definition": definition,
                "numerator_def": num_def, "denominator_def": den_def, "cohort": cohort,
                "window_start": ws, "window_end": we, "baseline_numerator": int(bn), "baseline_denominator": int(bd),
                "criteria": {"operator": op, "threshold": th} if use_c else None}}
            out = call("POST", "/products", json=body)
            if out:
                st.success(f"Product {out['product_id']} bana, version {out['version']}.")

with tab_ev:
    with st.form("evidence"):
        metric = st.text_input("Metric name")
        definition = st.text_input("Metric definition")
        num_def = st.text_input("Numerator definition")
        den_def = st.text_input("Denominator definition")
        cohort = st.text_input("Cohort")
        d1, d2 = st.columns(2)
        ws, we = d1.text_input("Window start"), d2.text_input("Window end")
        n1, n2 = st.columns(2)
        num, den = n1.number_input("Numerator", 0, step=1), n2.number_input("Denominator", 1, step=1)
        source, notes = st.text_input("Source (dashboard/query/report)"), st.text_area("Notes")
        go = st.form_submit_button("Submit, analyze aur proposal banao")
    if go:
        ev = call("POST", f"/products/{pid}/evidence", json={
            "metric_name": metric, "definition": definition, "numerator_def": num_def, "denominator_def": den_def,
            "cohort": cohort, "window_start": ws, "window_end": we, "numerator": int(num), "denominator": int(den),
            "source": source, "notes": notes})
        an = ev and call("POST", f"/evidence/{ev['evidence_id']}/analyze")
        pr = an and call("POST", f"/analyses/{an['id']}/propose")
        if pr:
            st.session_state["proposal"] = pr

    pr = st.session_state.get("proposal")
    if pr:
        p = pr["proposal"]
        st.header(f"Verdict: {p['action']}")
        st.subheader(p["verdict_line"])
        if p["light_humour"]:
            st.caption(p["light_humour"])
        for n in p["guardrail_notes"]:
            st.warning(n)
        c1, c2, c3 = st.columns(3)
        with c1:
            st.markdown("### Facts")
            for f in p["facts"]:
                st.write(f"- {f['text']}  _(evidence #{f['evidence_id']})_" if f["evidence_id"] else f"- {f['text']}  _(decision)_")
        with c2:
            st.markdown("### Calculations (engine)")
            for c in p["calculations"]:
                st.write(f"- **{c['label']}**: {c['value']}")
        with c3:
            st.markdown("### Assumptions")
            for a in p["assumptions"]:
                st.write(f"- {a}")
        st.markdown(f"**Comparability:** {p['comparability']}")
        for i in p["issues"]:
            st.write(f"- [{i['severity']}] {i['message']}")
        for c in p["contradictions"]["items"]:
            st.write(f"- Contradiction [{c['severity']}]: {c['message']}")
        st.markdown("**Rationale:** " + p["rationale"])
        if p["revised_decision_text"]:
            st.info(p["revised_decision_text"])
        if p["open_questions"]:
            st.markdown("**Open questions:** " + "; ".join(p["open_questions"]))

        st.divider()
        who = st.text_input("Tumhara naam", key="who")
        nxt = pr["base_version"] + 1
        phrase = st.text_input(f"Approve karne ke liye type karo: APPROVE v{nxt}")
        a, b = st.columns(2)
        if a.button("Approve", disabled=pr["action"] == "NEED_MORE_EVIDENCE"):
            out = call("POST", f"/proposals/{pr['id']}/approve", json={"approver": who, "confirm": phrase})
            if out:
                st.success(f"Version {out['new_version']} save ho gaya (immutable).")
                del st.session_state["proposal"]
        if b.button("Reject"):
            if call("POST", f"/proposals/{pr['id']}/reject", json={"reviewer": who}):
                st.info("Proposal reject hua. Decision unchanged.")
                del st.session_state["proposal"]

with tab_hist:
    if st.button("History load karo"):
        h = call("GET", f"/products/{pid}/decisions")
        if h:
            st.write("Hash chain:", "OK" if h["chain"]["ok"] else f"TUTA v{h['chain']['broken_at_version']}")
            for v in h["versions"]:
                with st.expander(f"v{v['version']} | {v['verdict']} | {v['approved_by']} | {v['approved_at']}"):
                    st.write(v["decision_text"])
                    st.code(v["content_hash"])
