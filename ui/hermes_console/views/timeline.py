"""Immutable version timeline: every approved version of one product, hash-linked, with a compare tool."""
import streamlit as st

from .. import auth, components, pages
from ..format import DASH, fmt_time, link_status, md, short_hash, version_rows


def render() -> None:
    identity, client, spec = auth.current_identity(), auth.current_client(), pages.spec("timeline")
    components.header(spec)
    if not components.require(identity, spec.permission, "see the version timeline"):
        return
    focus = st.session_state.pop("hcw_focus", None)
    if focus:
        st.session_state["hcw_tl_product"] = focus["product_id"]
    products = components.fetch("products", client.products)
    if products is None:
        return
    if not products["products"]:
        components.empty("There are no products yet.", "A timeline appears here once a product has its first decision.")
        return
    names = {p["product_id"]: p["name"] for p in products["products"]}
    if st.session_state.get("hcw_tl_product") not in names:
        st.session_state["hcw_tl_product"] = next(iter(names))
    product = st.selectbox("Product", list(names), format_func=lambda k: names.get(k, str(k)), key="hcw_tl_product")
    history = components.fetch("the history", client.history, product)
    if history is None:
        return
    versions, chain = history["versions"], history["chain"]
    st.info("Versions are append-only. Database triggers refuse any edit or delete, and each version stores a hash of the previous one, "
            "so history cannot be rewritten quietly. This page can only read it.")
    if chain["ok"]:
        st.success(f"Hash chain intact: {chain['versions']} versions verified by the server.")
    else:
        st.error(f"HASH CHAIN BROKEN at v{chain['broken_at_version']}. History was altered outside the application. "
                 "Stop approving changes for this product and follow the incident runbook.")
    local_breaks = [v["version"] for i, v in enumerate(versions) if link_status(versions, i).startswith("⚠")]
    if local_breaks and chain["ok"]:
        st.warning(f"The server says the chain is intact, but the links shown here do not match at v{local_breaks}. Check the audit log.")

    st.dataframe(version_rows(versions), hide_index=True)
    st.subheader("Timeline")
    for index in range(len(versions) - 1, -1, -1):
        v = versions[index]
        with st.container(border=True):
            top, side = st.columns([4, 1])
            top.markdown(f"**v{v['version']} · {md(v['verdict'])}** — {md(v['decision_text'])}")
            side.markdown(f"`{link_status(versions, index)}`")
            st.caption(f"Approved by {md(v['approved_by'])} · {fmt_time(v['approved_at'])} · hash `{short_hash(v['content_hash'])}`"
                       + (f" · from review #{v['review_id']}" if v.get("review_id") else "")
                       + (f" · from AI proposal #{v['proposal_id']}" if v.get("proposal_id") else ""))
            if v.get("change_summary"):
                st.caption(md(v["change_summary"]))
    if len(versions) < 2:
        return
    st.subheader("Compare two versions")
    numbers = [v["version"] for v in versions]
    a, b = st.columns(2)
    start = a.selectbox("From", numbers, index=0, format_func=lambda n: f"v{n}", key="hcw_tl_from")
    end = b.selectbox("To", numbers, index=len(numbers) - 1, format_func=lambda n: f"v{n}", key="hcw_tl_to")
    if start == end:
        st.info("Pick two different versions to compare.")
        return
    diff = components.fetch("the comparison", client.diff, product, start, end)
    if diff is None:
        return
    if not diff["changes"]:
        st.info("These versions are identical in every compared field.")
        return
    st.dataframe([{"Field": f, f"v{start}": _text(c["from"]), f"v{end}": _text(c["to"])} for f, c in diff["changes"].items()], hide_index=True)


def _text(value) -> str:
    if value is None:
        return DASH
    return ", ".join(f"{k} {v}" for k, v in value.items()) if isinstance(value, dict) else str(value)
