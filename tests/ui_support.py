"""Helpers for the operator-console tests.

The console is driven exactly as a browser session would drive it (Streamlit's AppTest runs the real entry script and
pages), but its HTTP client is pointed at the REAL API running in-process, so a UI test exercises UI + API + database
together. Nothing is mocked except the network hop.
"""
import sys
from pathlib import Path

UI_DIR = Path(__file__).resolve().parent.parent / "ui"
sys.path.insert(0, str(UI_DIR))

import pytest                                              # noqa: E402
from streamlit.testing.v1 import AppTest                   # noqa: E402

from hermes_console import auth                            # noqa: E402
from hermes_console.client import ApiClient               # noqa: E402
from ops_support import OpsEnv                             # noqa: E402

ENTRY = str(UI_DIR / "streamlit_app.py")
PAGE_FILES = {name: f"console_pages/{name}.py" for name in
              ("overview", "reviews", "decisions", "detail", "timeline", "audit", "operations", "workbench")}


class ConsoleEnv(OpsEnv):
    """The API (with a key for every role) plus a way to open the console as one of those roles."""

    def __init__(self, tmp_path, monkeypatch, serving: bool = True, **overrides):
        super().__init__(tmp_path, **overrides)
        self.monkeypatch = monkeypatch
        self.calls: list = []                              # every (method, path, params) the console sent, in order
        self.forced = None                                 # set with force(): the API "answers" this to every request
        self.forced_methods = None                         # ...or only to these HTTP methods
        env = self
        if serving:
            self.client.__enter__()                        # run the app's start-up checks, so /health/ready says "ready"
        self.serving = serving

        class RecordingHttp:
            def request(self, method, url, **kw):
                kw.pop("timeout", None)                    # the in-process test client has no network to time out
                env.calls.append((method, "/" + url.split("://", 1)[-1].split("/", 1)[-1], dict(kw.get("params") or {})))
                if env.forced is not None and (env.forced_methods is None or method in env.forced_methods):
                    if isinstance(env.forced, Exception):
                        raise env.forced
                    return env.forced
                return env.client.request(method, url, **kw)
        self.http = RecordingHttp()
        monkeypatch.setenv("HERMES_API_URL", "http://hermes.test")
        for name in ("HERMES_API_KEY", "HERMES_UI_ALLOW_ENV_KEY"):
            monkeypatch.setenv(name, "")                    # a developer's own .env must never leak into a test
        monkeypatch.setattr(auth, "client_factory", lambda url, key: ApiClient(url, key, http=self.http))

    def force(self, status: int, code: str = "INTERNAL_ERROR", message: str = "forced failure", request_id: str = "req_forced00001", methods=None):
        """From now on every request the console sends (or only those with these HTTP methods) is answered with this error
        (or, given an exception, raises it)."""
        self.forced_methods = set(methods) if methods else None
        if isinstance(status, Exception):
            self.forced = status
            return

        class Forced:
            status_code, headers = status, {"Retry-After": "9"}

            def json(self):
                return {"error": {"code": code, "message": message, "request_id": request_id, "status": status}}
        self.forced = Forced()

    def unforce(self):
        self.forced, self.forced_methods = None, None

    def close(self):
        if self.serving:
            self.client.__exit__(None, None, None)
        self.conn.close()
        self.ops.close()

    def paths(self) -> list:
        return [path for _, path, _ in self.calls]

    def new_app(self, timeout: int = 60) -> AppTest:
        return AppTest.from_file(ENTRY, default_timeout=timeout)

    def sign_in(self, role: str, page: str = None, timeout: int = 60) -> AppTest:
        at = AppTest.from_file(ENTRY, default_timeout=timeout).run()
        assert not at.exception, [e.value for e in at.exception]
        at.text_input(key="hcw_signin_key").set_value(self.keys[role])
        at.button[0].click().run()
        assert not at.exception, [e.value for e in at.exception]
        if page:
            at.switch_page(PAGE_FILES[page]).run()
            assert not at.exception, [e.value for e in at.exception]
        return at


def texts(at: AppTest) -> str:
    """Everything the user can read on the page, as one string (for 'must not contain the API key' style checks)."""
    parts = []
    for group in (at.markdown, at.caption, at.title, at.header, at.subheader, at.text, at.error, at.warning, at.success, at.info,
                  at.metric, at.code, at.json):
        for element in group:
            parts.append(str(getattr(element, "value", "")))
            parts.append(str(getattr(element, "label", "")))
    for frame in at.dataframe:
        parts.append(frame.value.to_string())
    return "\n".join(parts)


def metric(at: AppTest, label: str) -> str:
    """The value of the st.metric with this label (the page must show exactly one)."""
    found = [m.value for m in at.metric if m.label == label]
    assert len(found) == 1, f"{label!r}: {[m.label for m in at.metric]}"
    return found[0]


def pick(widget, label: str):
    """Select an option of a selectbox by the text the user sees."""
    return widget.select_index(list(widget.options).index(label))


def visit(at: AppTest, page: str) -> AppTest:
    at.switch_page(PAGE_FILES[page]).run()
    assert not at.exception, [e.value for e in at.exception]
    return at


def frame(at: AppTest, index: int = 0):
    return at.dataframe[index].value


def button(at: AppTest, key: str):
    return next(b for b in at.button if b.key == key)


def has_button(at: AppTest, key: str) -> bool:
    return any(b.key == key for b in at.button)


def is_password(widget) -> bool:
    """Is this st.text_input a masked (password) field?"""
    from streamlit.proto.TextInput_pb2 import TextInput
    return widget.proto.type == TextInput.PASSWORD
