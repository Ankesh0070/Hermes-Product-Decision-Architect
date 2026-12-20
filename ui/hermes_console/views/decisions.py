"""Decision list: every approved decision version, with filters and safe (keyset) pagination."""
from datetime import date, datetime, time, timezone

import streamlit as st

from .. import auth, components, pages
from ..format import VERDICTS, decision_rows

PAGE_SIZES = (10, 25, 50, 100)


def date_range(since, until) -> dict:
    """st.date_input values -> API parameters (whole days, UTC)."""
    out = {}
    if isinstance(since, date):
        out["since"] = datetime.combine(since, time.min, tzinfo=timezone.utc).isoformat(timespec="seconds")
    if isinstance(until, date):
        out["until"] = datetime.combine(until, time.max.replace(microsecond=0), tzinfo=timezone.utc).isoformat(timespec="seconds")
    return out


def render() -> None:
    identity, client, spec = auth.current_identity(), auth.current_client(), pages.spec("decisions")
    components.header(spec)
    if not components.require(identity, spec.permission, "list decisions"):
        return
    products = components.fetch("products", client.products)
    if products is None:
        return
    by_id = {p["product_id"]: p["name"] for p in products["products"]}

    with st.container(border=True):
        a, b, c = st.columns(3)
        product = a.selectbox("Product", [None, *by_id], format_func=lambda i: "All products" if i is None else by_id[i], key="hcw_dec_product")
        verdict = b.selectbox("Verdict", [None, *VERDICTS], format_func=lambda v: "Any verdict" if v is None else v, key="hcw_dec_verdict")
        text = c.text_input("Search text", key="hcw_dec_q", help="Decision text, product name or metric name.", max_chars=100)
        d, e, f, g = st.columns(4)
        approver = d.text_input("Approved by", key="hcw_dec_by", max_chars=120)
        since = e.date_input("Approved since", value=None, key="hcw_dec_since")
        until = f.date_input("Approved until", value=None, key="hcw_dec_until")
        size = g.selectbox("Page size", PAGE_SIZES, index=1, key="hcw_dec_size")
        latest = st.checkbox("Latest version of each product only", key="hcw_dec_latest")

    params = {"product_id": product, "verdict": verdict, "q": text.strip() or None, "approved_by": approver.strip() or None,
              "latest_only": latest or None, "limit": size, **date_range(since, until)}
    if "since" in params and "until" in params and params["since"] > params["until"]:
        st.error("“Approved since” is after “Approved until”: no decision can match.")
        return
    filtered = any(params.get(k) for k in ("product_id", "verdict", "q", "approved_by", "latest_only", "since", "until"))
    cursor = components.pager_cursor("decisions", tuple(sorted((k, str(v)) for k, v in params.items())))
    page = components.fetch("decisions", client.decisions, cursor=cursor, **params)
    if page is None:
        return
    items = page["decisions"]
    if not items:
        components.empty("No decisions match these filters." if filtered else "No decisions yet.",
                         "Clear a filter to widen the search." if filtered else "A decision appears here once a product is created.")
        components.pager("decisions", page, "decisions")
        return
    st.dataframe(decision_rows(items), hide_index=True)
    components.pager("decisions", page, "decisions")

    st.divider()
    labels = {(d["product_id"], d["version"]): f"{d['product_name']} · v{d['version']} · {d['verdict']}" for d in items}
    chosen = st.selectbox("Open a decision from this page", list(labels), format_func=lambda k: labels.get(k, str(k)), key="hcw_dec_open")
    left, right, _ = st.columns([1, 1, 3])
    if left.button("Open detail", key="hcw_dec_go_detail", type="primary"):
        st.session_state["hcw_focus"] = {"product_id": chosen[0], "version": chosen[1]}
        st.switch_page("console_pages/detail.py")
    if right.button("Open timeline", key="hcw_dec_go_timeline"):
        st.session_state["hcw_focus"] = {"product_id": chosen[0], "version": chosen[1]}
        st.switch_page("console_pages/timeline.py")
