"""Sign-in, sign-out and the signed-in session (Streamlit).

The rules:
  * An operator signs in with THEIR OWN API key. It is typed into a password field inside a form that clears itself,
    sent to the API once (GET /me), and kept only in server-side session memory, inside the client object. It is never
    rendered, logged, put in a URL or written anywhere; signing out (or a 401 from the API) drops it.
  * The key in the HERMES_API_KEY environment variable is NOT used by default: one shared key would make everyone who
    can reach this page act as the same person. Set HERMES_UI_ALLOW_ENV_KEY=true to opt in (single-user development).
  * If the API itself runs without authentication (local development), the operator can continue without a key by
    pressing a button, and the console says so, loudly. It never probes the API on its own: an unauthenticated call
    is a recorded, rate-limited security event, so merely opening the sign-in page must not cause one.
  * What the operator may do comes from the API (GET /me), never from this program.
"""
import os
from typing import Callable, Optional

import streamlit as st

from .client import ApiClient, ApiProblem
from .format import code, md, problem_view
from .identity import Identity

CLIENT_KEY, IDENTITY_KEY, NOTICE_KEY, ENV_TRIED_KEY = "hc_client", "hc_identity", "hc_notice", "hc_env_tried"
DEFAULT_API_URL = "http://127.0.0.1:8000"


def api_base_url() -> str:
    return (os.getenv("HERMES_API_URL") or DEFAULT_API_URL).strip()


def env_key_allowed() -> bool:
    return (os.getenv("HERMES_UI_ALLOW_ENV_KEY") or "").strip().lower() in ("1", "true", "yes", "on")


def default_client_factory(base_url: str, api_key: Optional[str]) -> ApiClient:
    return ApiClient(base_url, api_key)


# Replaceable: the tests point it at the real API running in-process.
client_factory: Callable[[str, Optional[str]], ApiClient] = default_client_factory


def current_identity() -> Optional[Identity]:
    return st.session_state.get(IDENTITY_KEY)


def current_client() -> ApiClient:
    client = st.session_state.get(CLIENT_KEY)
    if client is None:
        raise RuntimeError("not signed in")
    return client


def sign_out(notice: Optional[str] = None) -> None:
    for key in [k for k in st.session_state if k.startswith("hc_") or k.startswith("hcw_")]:
        del st.session_state[key]                      # the key, the identity and every page's working state
    if notice:
        st.session_state[NOTICE_KEY] = notice


def _establish(client: ApiClient) -> Identity:
    identity = Identity.from_me(client.me())           # raises ApiProblem
    st.session_state[CLIENT_KEY], st.session_state[IDENTITY_KEY] = client, identity
    return identity


def sign_in_with_key(api_key: str) -> Identity:
    return _establish(client_factory(api_base_url(), api_key))


def _try_without_key() -> Optional[Identity]:
    """True only when the API says authentication is off. Any other answer means a key is needed."""
    probe = client_factory(api_base_url(), None)
    try:
        identity = Identity.from_me(probe.me())
    except ApiProblem as problem:
        if problem.kind in ("signed_out", "denied"):
            return None
        raise
    if identity.auth_disabled:
        st.session_state[CLIENT_KEY], st.session_state[IDENTITY_KEY] = probe, identity
        return identity
    return None


def _render_sign_in(problem: Optional[ApiProblem], env_key_ignored: bool) -> None:
    st.title("Hermes operator console")
    st.caption("Product decisions you can audit. Sign in with your own API key.")
    notice = st.session_state.pop(NOTICE_KEY, None)
    if notice:
        st.warning(notice)
    if problem is not None:
        _render_sign_in_failure(problem)
    with st.form("hc_signin", clear_on_submit=True):
        key = st.text_input("API key", type="password", key="hcw_signin_key", autocomplete="off",
                            help="Your own key. It is checked by the API, kept only in this session's memory, and never shown again.")
        submitted = st.form_submit_button("Sign in", type="primary")
    if submitted:
        if not key.strip():
            st.error("Enter your API key.")
        else:
            try:
                sign_in_with_key(key.strip())
            except ApiProblem as failure:
                _render_sign_in_failure(failure)
            else:
                st.rerun()
    with st.expander("Local development: the API has authentication switched off"):
        st.caption("Only if the API was started with `HERMES_AUTH_MODE=disabled`. Nobody is identified and everyone is an administrator: never use this on a shared or exposed server.")
        if st.button("Continue without a key", key="hcw_nokey"):
            try:
                identity = _try_without_key()
            except ApiProblem as failure:
                _render_sign_in_failure(failure)
            else:
                if identity is None:
                    st.error("This API requires a key: authentication is on.")
                else:
                    st.rerun()
    if env_key_ignored:
        st.info("`HERMES_API_KEY` is set in this server's environment but is not used: a shared key would make everyone who "
                "opens this page act as the same person. Set `HERMES_UI_ALLOW_ENV_KEY=true` to use it (single-user development only).")
    st.caption(f"API: `{ApiClient(api_base_url()).host}`. Ask your administrator for a key if you do not have one.")


def _render_sign_in_failure(failure: ApiProblem) -> None:
    if failure.kind == "signed_out":
        st.error("That key was not accepted. Check it and try again.")
    else:
        view = problem_view(failure, "sign in")
        (st.error if view.tone == "error" else st.warning)(f"**{view.title}.** {view.body}")
    if failure.request_id:
        st.caption(f"Request ID: `{failure.request_id}`")


def gate() -> Identity:
    """Called by the entry script on every run: returns the signed-in identity, or shows the sign-in screen and stops.
    While signed out this sends the API nothing, except once per session when the operator opted in to the environment key."""
    identity = current_identity()
    if identity is not None:
        return identity
    failure, env_key = None, (os.getenv("HERMES_API_KEY") or "").strip()
    if env_key and env_key_allowed() and not st.session_state.get(ENV_TRIED_KEY):
        st.session_state[ENV_TRIED_KEY] = True                    # one attempt per session: a wrong key must not be retried on every rerun
        try:
            return _establish(client_factory(api_base_url(), env_key))
        except ApiProblem as problem:
            failure = problem
    _render_sign_in(failure, bool(env_key) and not env_key_allowed())
    st.stop()
    raise RuntimeError("unreachable")                            # st.stop() ends the script run


def render_identity_sidebar(identity: Identity) -> None:
    with st.sidebar:
        st.markdown(f"**{md(identity.display_name)}**")
        st.caption(f"Role: {code(identity.role)}")
        if identity.auth_disabled:
            st.error("Authentication is OFF on this API. Local development only: never expose it.")
        with st.expander("What may I do?"):
            st.write(", ".join(f"`{p}`" for p in sorted(identity.permissions)) or "Nothing.")
        if st.button("Sign out", key="hcw_signout"):
            sign_out("You signed out.")
            st.rerun()
