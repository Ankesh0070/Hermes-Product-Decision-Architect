"""Audit-log timeline: who did what, when and under which request id, with filters and keyset paging."""
import json

import streamlit as st

from .. import auth, components, pages
from ..format import AUDIT_ENTITIES, AUDIT_EVENTS, audit_rows, code, fmt_time, md
from .decisions import date_range

PAGE_SIZES = (25, 50, 100, 200)


def render() -> None:
    identity, client, spec = auth.current_identity(), auth.current_client(), pages.spec("audit")
    components.header(spec)
    if not components.require(identity, spec.permission, "read the audit log"):
        return
    products = components.fetch("products", client.products)
    if products is None:
        return
    names = {p["product_id"]: p["name"] for p in products["products"]}
    with st.container(border=True):
        rid = st.text_input("Find by request ID", key="hcw_aud_rid", max_chars=64, placeholder="req_…",
                            help="Every API response carries a request id. This shows every audit event written by that request.")
        a, b, c = st.columns(3)
        product = a.selectbox("Product", [None, *names], format_func=lambda i: "All products" if i is None else names[i], key="hcw_aud_product")
        event = b.selectbox("Event type", [None, *AUDIT_EVENTS], format_func=lambda v: "Any event" if v is None else v, key="hcw_aud_event")
        actor = c.text_input("Actor", key="hcw_aud_actor", max_chars=120)
        d, e, f, g = st.columns(4)
        entity = d.selectbox("Entity", [None, *AUDIT_ENTITIES], format_func=lambda v: "Any entity" if v is None else v, key="hcw_aud_entity")
        entity_id = e.number_input("Entity id", min_value=0, value=0, step=1, key="hcw_aud_entity_id", help="0 means any.")
        since = f.date_input("Since", value=None, key="hcw_aud_since")
        until = g.date_input("Until", value=None, key="hcw_aud_until")
        h, i = st.columns(2)
        newest_first = h.radio("Order", ["Newest first", "Oldest first"], horizontal=True, key="hcw_aud_order") == "Newest first"
        size = i.selectbox("Page size", PAGE_SIZES, index=1, key="hcw_aud_size")
    params = {"request_id": rid.strip() or None, "product_id": product, "event_type": event, "actor": actor.strip() or None,
              "entity_type": entity, "entity_id": int(entity_id) or None, "limit": size, "order": "desc" if newest_first else "asc",
              **date_range(since, until)}
    if params["request_id"] and not (8 <= len(params["request_id"]) <= 64 and params["request_id"].replace("_", "").replace("-", "").replace(".", "").isalnum()):
        st.error("A request id is 8–64 characters of letters, digits, `.`, `_` or `-` (for example `req_ab12…`).")
        return
    if "since" in params and "until" in params and params["since"] > params["until"]:
        st.error("“Since” is after “Until”: no event can match.")
        return
    filtered = any(params.get(k) for k in ("request_id", "product_id", "event_type", "actor", "entity_type", "entity_id", "since", "until"))
    cursor = components.pager_cursor("audit", tuple(sorted((k, str(v)) for k, v in params.items())))
    page = components.fetch("audit events", client.audit_events, cursor=cursor, **params)
    if page is None:
        return
    events = page["events"]
    if not events:
        components.empty("No audit events match these filters." if filtered else "The audit log is empty.",
                         "Clear a filter to widen the search." if filtered else "Events appear here as soon as someone approves, rejects or creates something.")
        components.pager("audit", page, "events")
        return
    st.dataframe(audit_rows(events), hide_index=True)
    components.pager("audit", page, "events")
    st.subheader("Event detail")
    labels = {e["id"]: f"{fmt_time(e['created_at'])} · {e['event_type']} · {e['actor']}" for e in events}
    chosen_id = st.selectbox("Event", list(labels), format_func=lambda k: labels.get(k, str(k)), key="hcw_aud_open")    # ONE widget call: never inside a loop
    chosen = next(e for e in events if e["id"] == chosen_id)
    st.markdown(f"**Request ID** {code(chosen.get('request_id') or 'none (written outside an API request)')}")
    st.markdown(f"**{md(chosen['event_type'])}** by **{md(chosen['actor'])}** on {md(chosen['entity_type'])}"
                + (f" #{chosen['entity_id']}" if chosen.get("entity_id") else "") + (f", product {chosen['product_id']}" if chosen.get("product_id") else "")
                + (f", version v{chosen['version']}" if chosen.get("version") else "") + f" at {fmt_time(chosen['created_at'])}")
    st.code(json.dumps(chosen.get("detail") or {}, indent=2, sort_keys=True, default=str), language="json")
    if chosen.get("request_id"):
        st.caption("Copy the request id into “Find by request ID” to see everything that request wrote.")
