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
  * A session ends by itself: after HERMES_UI_SESSION_IDLE_MINUTES without a click (default 30) and after
    HERMES_UI_SESSION_MAX_HOURS however busy (default 8). Both are checked on every run of every page, and a session
    whose clock cannot be read is treated as expired (fail closed). Streamlit only runs code when the browser sends
    something, so an idle tab keeps its key in server memory until the next click or until the tab closes; the next
    click is refused and the key dropped. A reverse proxy that authenticates people first is the stronger control.
  * With HERMES_ENV=production the two development conveniences do not exist: "continue without a key" is not offered
    and HERMES_API_KEY from the environment is never used, whatever HERMES_UI_ALLOW_ENV_KEY says.
"""
import os
import time
from typing import Callable, Optional

import streamlit as st

from .client import ApiClient, ApiProblem
from .format import code, md, problem_view
from .identity import Identity

CLIENT_KEY, IDENTITY_KEY, NOTICE_KEY, ENV_TRIED_KEY = "hc_client", "hc_identity", "hc_notice", "hc_env_tried"
STARTED_KEY, ACTIVE_KEY = "hc_session_started", "hc_session_active"       # clock readings; "hc_" so sign_out clears them
DEFAULT_API_URL = "http://127.0.0.1:8000"
DEFAULT_IDLE_MINUTES, DEFAULT_MAX_HOURS = 30, 8
IDLE_MINUTES_RANGE, MAX_HOURS_RANGE = (1, 1440), (1, 168)

# Replaceable: monotonic time cannot jump backwards (or be set forwards) the way the wall clock can; the tests drive it.
clock: Callable[[], float] = time.monotonic


def production_mode() -> bool:
    """Same default as the API: anything but an explicit development/test environment is production."""
    return (os.getenv("HERMES_ENV") or "production").strip().lower() == "production"


def _bounded_int(name: str, default: int, bounds: tuple) -> int:
    try:
        value = int((os.getenv(name) or "").strip())
    except ValueError:
        return default
    return value if bounds[0] <= value <= bounds[1] else default


def session_limits() -> tuple:
    """(idle seconds, maximum seconds). A missing, malformed or out-of-range setting means the default: a typo must not
    be able to switch the limit off."""
    return (_bounded_int("HERMES_UI_SESSION_IDLE_MINUTES", DEFAULT_IDLE_MINUTES, IDLE_MINUTES_RANGE) * 60,
            _bounded_int("HERMES_UI_SESSION_MAX_HOURS", DEFAULT_MAX_HOURS, MAX_HOURS_RANGE) * 3600)


def session_expired() -> Optional[str]:
    """Why the current session must end (a sentence for the person), or None while it may continue."""
    started, active = st.session_state.get(STARTED_KEY), st.session_state.get(ACTIVE_KEY)
    if not isinstance(started, (int, float)) or not isinstance(active, (int, float)):
        return "Your session could not be verified, so it was ended. Sign in again."
    idle, longest = session_limits()
    now = clock()
    if now < started or now < active:
        return "Your session could not be verified, so it was ended. Sign in again."
    if now - started >= longest:
        return f"Your session reached its maximum length of {longest // 3600} hours. Sign in again."
    if now - active >= idle:
        return f"You were signed out after {idle // 60} minutes without activity. Sign in again."
    return None


def _start_session() -> None:
    now = clock()
    st.session_state[STARTED_KEY] = st.session_state[ACTIVE_KEY] = now


def api_base_url() -> str:
    return (os.getenv("HERMES_API_URL") or DEFAULT_API_URL).strip()


def env_key_allowed() -> bool:
    if production_mode():
        return False                      # a shared key would make every visitor the same person: never in production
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
    _start_session()
    return identity


def sign_in_with_key(api_key: str) -> Identity:
    return _establish(client_factory(api_base_url(), api_key))


def _try_without_key() -> Optional[Identity]:
    """True only when the API says authentication is off. Any other answer means a key is needed. Never in production."""
    if production_mode():
        return None
    probe = client_factory(api_base_url(), None)
    try:
        identity = Identity.from_me(probe.me())
    except ApiProblem as problem:
        if problem.kind in ("signed_out", "denied"):
            return None
        raise
    if identity.auth_disabled:
        st.session_state[CLIENT_KEY], st.session_state[IDENTITY_KEY] = probe, identity
        _start_session()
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
    if not production_mode():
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
    if env_key_ignored and production_mode():
        st.info("`HERMES_API_KEY` is set in this server's environment but is never used in production: a shared key would "
                "make everyone who opens this page act as the same person.")
    elif env_key_ignored:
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
        reason = session_expired()
        if reason is None:
            st.session_state[ACTIVE_KEY] = clock()                 # this run is activity: the idle period starts again
            return identity
        sign_out(reason)                                           # the key is dropped now, not when the tab closes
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
        idle, longest = session_limits()
        st.caption(f"Signs out after {idle // 60} min idle or {longest // 3600} h.")
        with st.expander("What may I do?"):
            st.write(", ".join(f"`{p}`" for p in sorted(identity.permissions)) or "Nothing.")
        if st.button("Sign out", key="hcw_signout"):
            sign_out("You signed out.")
            st.rerun()
