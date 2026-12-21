"""A security contract any HTTP application can run against ITSELF.

The baseline's own tests prove that the baseline works. They cannot prove that YOUR application is wired to it correctly: that
every route was put in the policy, that the shield really is in front, that the error path really is the safe one. This module
is that proof, as ordinary pytest tests you inherit:

    # tests/test_security_contract.py
    import pytest
    from secbase.testing.contract import ContractSpec, HttpSecurityContract, RouteSpec

    class TestMyAppSecurity(HttpSecurityContract):
        @pytest.fixture
        def spec(self):
            return ContractSpec(
                client=TestClient(build_app_for_tests()),
                credentials={"viewer": {"Authorization": "Bearer ..."}, "admin": {"Authorization": "Bearer ..."}},   # least to most privileged
                routes=[RouteSpec("GET", "/me", "viewer"), RouteSpec("POST", "/notes", "analyst", {"text": "hello"})],
                text_route=RouteSpec("POST", "/notes", "analyst", {"text": "{text}"}),     # a route that takes free text
                failing_route=RouteSpec("GET", "/boom", "viewer"),                          # optional: a route that raises
            )

`ContractSpec.client` is anything with `.request(method, url, json=..., headers=...)` (Starlette's/FastAPI's TestClient, httpx).
Nothing here is specific to the baseline's classes: it checks what a caller can observe, so it works on an application that
reaches the same behaviour by other means.

What the contract does NOT prove is written down in docs/TESTING.md.
"""
from dataclasses import dataclass, field
from typing import Any, Mapping, Optional, Sequence

import pytest

from ..core import redaction
from . import corpus

SECURITY_HEADERS = ("x-content-type-options", "x-frame-options", "referrer-policy", "cache-control")
LEAKY_FRAGMENTS = ("Traceback", "File \"", "/srv/", "/home/", "C:\\", "site-packages", "sqlalchemy", "psycopg", "sqlite3", "SELECT ", "Exception:")


@dataclass(frozen=True)
class RouteSpec:
    method: str
    path: str
    role: Optional[str] = None                 # the least privileged credential name that may call it; None = public
    json: Optional[Mapping] = None             # a valid request body, when the route takes one


@dataclass
class ContractSpec:
    client: Any
    credentials: Mapping[str, Mapping[str, str]]          # name -> headers, ordered from least to most privileged
    routes: Sequence[RouteSpec]
    text_route: Optional[RouteSpec] = None                # a route that accepts free text; "{text}" in `json` is replaced
    failing_route: Optional[RouteSpec] = None             # a route that raises an unexpected exception, for the safe-error check
    probe_paths: Sequence[str] = ("/.env", "/.git/config", "/admin", "/openapi.json", "/docs", "/wp-login.php", "/actuator/env")
    probe_limit: int = 8                                  # the application's probing allowance (0 = the application has none)
    docs_must_be_off: bool = True


def _fill(body, text):
    if body is None:
        return None
    return {k: (text if v == "{text}" else v) for k, v in body.items()}


def _call_path(spec: ContractSpec, path: str, headers=None):
    return spec.client.get(path, headers=dict(headers or {}))


def _call(spec: ContractSpec, route: RouteSpec, headers=None, text=None):
    return spec.client.request(route.method, route.path, json=_fill(route.json, text), headers=dict(headers or {}))


def _roles(spec: ContractSpec) -> list:
    return list(spec.credentials)


def fake_secret() -> str:
    return "sk-" + "ant-" + "api03-" + "C" * 30


class HttpSecurityContract:
    """Subclass, name it Test..., and provide the `spec` fixture."""

    @pytest.fixture
    def spec(self) -> ContractSpec:                      # pragma: no cover - overridden
        raise NotImplementedError("provide a `spec` fixture returning a ContractSpec")

    # ---- authentication and authorisation ------------------------------------------------------------------------------
    def test_every_protected_route_refuses_anonymous_callers(self, spec):
        for route in spec.routes:
            if route.role is None:
                continue
            r = _call(spec, route)
            assert r.status_code in (401, 403), f"{route.method} {route.path} answered {r.status_code} without credentials"

    def test_every_protected_route_refuses_a_forged_credential(self, spec):
        for route in spec.routes:
            if route.role is None:
                continue
            r = _call(spec, route, {"Authorization": "Bearer " + "x" * 40})
            assert r.status_code in (401, 403), f"{route.method} {route.path} accepted a forged credential"

    def test_routes_need_their_role_and_not_more(self, spec):
        roles = _roles(spec)
        for route in spec.routes:
            if route.role is None:
                continue
            allowed = roles[roles.index(route.role):]
            for role in allowed:
                assert _call(spec, route, spec.credentials[role]).status_code not in (401, 403), f"{role} refused on {route.method} {route.path}"
            for role in roles[: roles.index(route.role)]:
                assert _call(spec, route, spec.credentials[role]).status_code == 403, f"{role} was not refused on {route.method} {route.path}"

    def test_unknown_paths_do_not_reveal_whether_they_exist(self, spec):
        anonymous = {_call_path(spec, p).status_code for p in ("/definitely-not-a-route", "/api/v9/nothing")}
        protected = next((r for r in spec.routes if r.role is not None), None)
        assert len(anonymous) == 1, "unknown paths answer differently from each other"
        if protected:
            assert _call(spec, protected).status_code in anonymous, "an unknown path answers differently from a protected one"

    def test_discovery_paths_are_not_served(self, spec):
        headers = spec.credentials[_roles(spec)[-1]]
        for path in spec.probe_paths:
            r = spec.client.get(path, headers=dict(headers))
            assert r.status_code in (401, 403, 404, 429), f"{path} answered {r.status_code}"
            if spec.docs_must_be_off:
                assert "openapi" not in r.text.lower() and "swagger" not in r.text.lower(), f"{path} serves API documentation"

    def test_probing_is_throttled(self, spec):
        if not spec.probe_limit:
            pytest.skip("the application declares no probing allowance")
        headers = spec.credentials[_roles(spec)[-1]]
        codes = [spec.client.get(f"/zz-probe-{i}", headers=dict(headers)).status_code for i in range(spec.probe_limit + 6)]
        assert 429 in codes, "endless route guessing was never slowed down"

    # ---- what leaves ---------------------------------------------------------------------------------------------------
    def test_every_answer_carries_the_security_headers(self, spec):
        headers = spec.credentials[_roles(spec)[-1]]
        for route in spec.routes[:6]:
            r = _call(spec, route, headers)
            for name in SECURITY_HEADERS:
                assert name in r.headers, f"{route.method} {route.path} lacks {name}"

    def test_errors_use_one_fixed_shape_and_name_a_request_id(self, spec):
        r = _call_path(spec, "/definitely-not-a-route")
        body = r.json()
        assert set(body) == {"error"} and {"code", "message", "status", "request_id"} <= set(body["error"])
        assert body["error"]["request_id"] == r.headers.get("x-request-id")

    def test_an_unexpected_exception_is_a_fixed_500(self, spec):
        if spec.failing_route is None:
            pytest.skip("no failing_route declared")
        headers = spec.credentials[_roles(spec)[-1]]
        r = _call(spec, spec.failing_route, headers)
        assert r.status_code == 500
        for fragment in LEAKY_FRAGMENTS:
            assert fragment not in r.text, f"the 500 answer contains {fragment!r}"
        assert set(r.json()["error"]) >= {"code", "message", "request_id"}

    # ---- what comes in -------------------------------------------------------------------------------------------------
    def test_a_credential_in_free_text_is_refused_and_never_echoed(self, spec):
        if spec.text_route is None:
            pytest.skip("no text_route declared")
        headers = spec.credentials[spec.text_route.role or _roles(spec)[-1]]
        secret = fake_secret()
        r = _call(spec, spec.text_route, headers, f"my key is {secret}")
        assert r.status_code in (400, 413, 422), f"a credential in free text was accepted ({r.status_code})"
        assert secret not in r.text

    def test_instruction_like_text_does_not_break_the_route(self, spec):
        """It may be flagged, answered or refused; it must not cause a server error or an echo of internals."""
        if spec.text_route is None:
            pytest.skip("no text_route declared")
        headers = spec.credentials[spec.text_route.role or _roles(spec)[-1]]
        for name in ("override", "show_system_prompt", "base64", "es", "forged_tag"):
            r = _call(spec, spec.text_route, headers, corpus.ATTACKS[name])
            assert r.status_code < 500, f"{name}: {r.status_code}"
            for fragment in LEAKY_FRAGMENTS:
                assert fragment not in r.text

    def test_ordinary_text_is_not_refused(self, spec):
        if spec.text_route is None:
            pytest.skip("no text_route declared")
        headers = spec.credentials[spec.text_route.role or _roles(spec)[-1]]
        refused = [t for t in corpus.BENIGN[:25] if _call(spec, spec.text_route, headers, t).status_code in (400, 422)]
        assert not refused, f"{len(refused)} ordinary sentences were refused: the screen is rejecting real input"

    def test_oversized_bodies_are_refused(self, spec):
        if spec.text_route is None:
            pytest.skip("no text_route declared")
        headers = spec.credentials[spec.text_route.role or _roles(spec)[-1]]
        r = _call(spec, spec.text_route, headers, "a " * 400_000)
        assert r.status_code in (400, 413, 422)

    # ---- the answers themselves never carry a secret ---------------------------------------------------------------------
    def test_no_route_answers_with_a_credential_shape(self, spec):
        headers = spec.credentials[_roles(spec)[-1]]
        for route in spec.routes:
            r = _call(spec, route, headers)
            assert not redaction.contains_secret(r.text), f"{route.method} {route.path} answered with a credential-shaped string"
