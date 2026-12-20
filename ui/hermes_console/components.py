"""Reusable states and widgets (Streamlit): loading, empty, error, permission-denied, and keyset paging."""
import json
from typing import Any, Callable, Optional

import streamlit as st

from . import auth
from .client import ApiProblem, new_idempotency_key
from .format import denied_text, problem_view
from .identity import Identity
from .pages import PageSpec


def header(spec: PageSpec) -> None:
    st.title(f"{spec.icon} {spec.title}")
    st.caption(spec.blurb)


def show_problem(problem: ApiProblem, what: str) -> None:
    """One place that turns an API failure into something an operator can act on."""
    view = problem_view(problem, what)
    if view.sign_in_again:
        auth.sign_out("Your session ended: the API no longer accepts your key. Sign in again.")
        st.rerun()
    box = {"error": st.error, "warning": st.warning, "info": st.info}[view.tone]
    box(f"**{view.title}.** {view.body}")
    if view.request_id:
        st.caption(f"Request ID: `{view.request_id}`")
    if view.retryable:
        st.caption("Press **R** or use the menu's Rerun to try again.")


def fetch(label: str, call: Callable[..., Any], *args, what: Optional[str] = None, **kwargs) -> Any:
    """Run an API call with a loading indicator. Returns the answer, or None after showing why there is none."""
    try:
        with st.spinner(f"Loading {label}…"):
            return call(*args, **kwargs)
    except ApiProblem as problem:
        show_problem(problem, what or f"load {label}")
        return None


def act(label: str, call: Callable[..., Any], *args, **kwargs) -> Any:
    """Run an API action (a write) with a progress indicator. Returns the answer, or None after showing why not."""
    try:
        with st.spinner(f"{label}…"):
            return call(*args, **kwargs)
    except ApiProblem as problem:
        show_problem(problem, label[:1].lower() + label[1:])
        return None


def denied(identity: Identity, permission: str, what: str) -> None:
    st.warning(f"**Permission denied.** You cannot {what}. {denied_text(permission, identity.role)}")


def require(identity: Identity, permission: Optional[str], what: str) -> bool:
    """True when allowed; otherwise shows the permission-denied state and returns False (the page then stops)."""
    if identity.can(permission):
        return True
    denied(identity, permission, what)
    return False


def empty(title: str, hint: str = "") -> None:
    st.info(f"**{title}**" + (f"\n\n{hint}" if hint else ""))


# ---------------------------------------------------------------- keyset pager
def pager_cursor(key: str, signature) -> Optional[int]:
    """The cursor for the page to show now. A change of filters (signature) starts again from the first page."""
    state = st.session_state.setdefault(f"hcw_pager_{key}", {"sig": signature, "stack": [None]})
    if state["sig"] != signature:
        state.update(sig=signature, stack=[None])
    return state["stack"][-1]


def _go(key: str, forward: bool, cursor: Optional[int]) -> None:
    stack = st.session_state[f"hcw_pager_{key}"]["stack"]
    if forward:
        stack.append(cursor)
    elif len(stack) > 1:
        stack.pop()


def pager(key: str, page: dict, noun: str = "rows") -> None:
    """Previous / Next for a keyset-paged answer (has_more, next_cursor)."""
    state = st.session_state[f"hcw_pager_{key}"]
    first_page = len(state["stack"]) == 1
    left, middle, right = st.columns([1, 2, 1])
    left.button("← Previous", key=f"hcw_{key}_prev", disabled=first_page, on_click=_go, args=(key, False, None))
    middle.caption(f"Page {len(state['stack'])} · {page.get('count', 0)} {noun} shown (page size {page.get('limit')})")
    right.button("Next →", key=f"hcw_{key}_next", disabled=not page.get("has_more"), on_click=_go,
                 args=(key, True, page.get("next_cursor")))


# ---------------------------------------------------------------- idempotency keys for writes
def idempotency_key(scope: str, body: dict) -> str:
    """One key per (action, exact request). A retry of the same request after a timeout reuses it, so the API replays
    the first answer instead of acting twice; a changed request gets a fresh key."""
    fingerprint = json.dumps(body, sort_keys=True, default=str)
    held = st.session_state.get(f"hcw_idem_{scope}")
    if not held or held[0] != fingerprint:
        held = (fingerprint, new_idempotency_key())
        st.session_state[f"hcw_idem_{scope}"] = held
    return held[1]


def forget_idempotency(scope: str) -> None:
    st.session_state.pop(f"hcw_idem_{scope}", None)
