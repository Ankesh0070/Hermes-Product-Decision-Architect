"""Decision detail: metadata, evidence and validation, metric changes, contradictions, intelligence and confidence."""
import streamlit as st

from .. import auth, components, pages, renderers
from ..format import DASH, fmt_time, md, pct

MAX_EVIDENCE_SHOWN = 20


def choose(client, key_product: str, key_version: str):
    """Product + version pickers. A decision list or timeline can pre-select one through the `hcw_focus` hand-off."""
    focus = st.session_state.pop("hcw_focus", None)
    if focus:
        st.session_state[key_product], st.session_state[key_version] = focus["product_id"], focus["version"]
    products = components.fetch("products", client.products)
    if products is None:
        return None
    if not products["products"]:
        components.empty("There are no products yet.", "A product appears here once its first decision is created.")
        return None
    names = {p["product_id"]: p["name"] for p in products["products"]}
    latest = {p["product_id"]: p["latest_version"] for p in products["products"]}
    if st.session_state.get(key_product) not in names:
        st.session_state[key_product] = next(iter(names))
    product = st.selectbox("Product", list(names), format_func=lambda k: names.get(k, str(k)), key=key_product)
    if st.session_state.get(key_version) not in range(1, latest[product] + 1):
        st.session_state[key_version] = latest[product]
    version = st.selectbox("Version", list(range(latest[product], 0, -1)), format_func=lambda v: f"v{v}" + (" (latest)" if v == latest[product] else ""),
                           key=key_version)
    return product, version, names[product]


def _evidence_tab(client, decision: dict) -> None:
    origin = decision.get("origin")
    if origin == "BOOTSTRAP":
        st.info("This is the founding decision. It has no evidence attached: its baseline is the starting point later evidence is compared with.")
    elif origin == "HUMAN_DRAFT":
        ids = decision.get("draft_evidence_ids", [])
        st.caption(f"Approved from a human draft with {len(ids)} piece{'s' if len(ids) != 1 else ''} of evidence.")
        for evidence_id in ids[:MAX_EVIDENCE_SHOWN]:
            item = components.fetch(f"evidence #{evidence_id}", client.draft_evidence_item, evidence_id)
            if item is not None:
                with st.container(border=True):
                    renderers.evidence_item(item, heading=f"Evidence #{evidence_id}")
        if len(ids) > MAX_EVIDENCE_SHOWN:
            st.caption(f"…and {len(ids) - MAX_EVIDENCE_SHOWN} more not shown.")
    elif origin == "REVIEW":
        review = components.fetch("the review", client.review, decision["review_id"])
        if review is not None:
            renderers.evidence_item({**review, "issues": review.get("issues", [])}, heading=f"Review #{review['id']} evidence")
            renderers.comparison(review.get("result") or {})
    else:
        pr = components.fetch("the proposal", client.proposal, decision["proposal_id"])
        if pr is not None:
            st.caption(f"Approved from AI proposal #{pr['id']} on evidence {decision.get('evidence_ids') or DASH}.")
            renderers.proposal(pr)


def _changes_tab(client, decision: dict, review) -> None:
    version, pid = decision["version"], decision["product_id"]
    if version == 1:
        st.info("This is the first version: there is nothing earlier to compare it with.")
    else:
        diff = components.fetch("the changes", client.diff, pid, version - 1, version)
        if diff is not None:
            if not diff["changes"]:
                st.info(f"v{version} changed nothing against v{version - 1} (it re-confirmed the decision).")
            else:
                st.dataframe([{"Field": f, "v%d" % (version - 1): _show(c["from"]), "v%d" % version: _show(c["to"])} for f, c in diff["changes"].items()],
                             hide_index=True)
    if review is not None:
        st.markdown("**Measured change that led to this version**")
        renderers.calculation((review.get("result") or {}).get("calculation") or {})


def _show(value) -> str:
    if value is None:
        return DASH
    if isinstance(value, dict):
        return ", ".join(f"{k} {v}" for k, v in value.items())
    return str(value)


def render() -> None:
    identity, client, spec = auth.current_identity(), auth.current_client(), pages.spec("detail")
    components.header(spec)
    if not components.require(identity, spec.permission, "view decisions"):
        return
    picked = choose(client, "hcw_detail_product", "hcw_detail_version")
    if picked is None:
        return
    product, version, name = picked
    decision = components.fetch("the decision", client.decision, product, version)
    history = components.fetch("the history", client.history, product)
    if decision is None or history is None:
        return
    chain = history["chain"]
    st.markdown(f"### {md(name)} · v{decision['version']}")
    (st.success if chain["ok"] else st.error)(
        f"Hash chain intact across {chain['versions']} versions." if chain["ok"]
        else f"HASH CHAIN BROKEN at v{chain['broken_at_version']}: history was altered. Do not rely on this product until it is investigated.")

    review = None
    if decision.get("origin") == "REVIEW":
        review = components.fetch("the review", client.review, decision["review_id"])

    tabs = st.tabs(["Decision", "Evidence & validation", "Metric changes", "Contradictions", "Intelligence"])
    with tabs[0]:
        renderers.decision_summary(decision)
    with tabs[1]:
        _evidence_tab(client, decision)
    with tabs[2]:
        _changes_tab(client, decision, review)
    with tabs[3]:
        if review is not None:
            renderers.contradictions((review.get("result") or {}).get("contradictions") or {})
        elif decision.get("origin") == "AI_PROPOSAL":
            pr = components.fetch("the proposal", client.proposal, decision["proposal_id"])
            if pr is not None:
                renderers.contradictions(pr["proposal"].get("contradictions") or {})
        else:
            st.info("Contradiction checks run when new evidence is compared with a decision. This version came from "
                    f"{'a human draft' if decision.get('origin') == 'HUMAN_DRAFT' else 'the founding decision'}, so there is none to show.")
    with tabs[4]:
        if not components.require(identity, "intelligence:read", "see the intelligence"):
            return
        if review is not None:
            st.markdown("**Frozen with the review that led to this version**")
            renderers.intelligence((review.get("result") or {}).get("intelligence"))
        trend = components.fetch("the trend", client.trend, product)
        if trend is not None:
            st.markdown("**Trend across every measurement of this product (live)**")
            if not trend.get("n_points"):
                st.info("Not enough measurements for a trend yet.")
            else:
                st.markdown(f"{trend['direction']} over {trend['n_points']} measurements" + ("" if trend.get("reliable") else " · ⚠ not reliable"))
                st.dataframe([{"Measurement": p["label"], "Window": f"{p['window'][0]} → {p['window'][1]}", "Rate": pct(p["rate"]), "n": p["n"]}
                              for p in trend["points"]], hide_index=True)
                if trend.get("note"):
                    st.caption(trend["note"])
