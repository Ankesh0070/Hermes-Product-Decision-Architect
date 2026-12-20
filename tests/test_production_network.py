"""The network boundary: security headers on every answer, who a request really came from (and who it only claims to be
from), plain-http refusal behind a TLS proxy, and the CORS allow-list. Security regressions live here."""
import ipaddress

import pytest
from fastapi.testclient import TestClient

from app.hardening.network import ProxyTrust
from app.hardening.settings import ConfigError, Settings
from hardening_support import Env

PROXY = "10.0.0.5"
EXPECTED_HEADERS = {
    "x-content-type-options": "nosniff", "cache-control": "no-store", "x-frame-options": "DENY",
    "referrer-policy": "no-referrer", "cross-origin-resource-policy": "same-origin",
    "cross-origin-opener-policy": "same-origin",
}


def from_peer(env: Env, peer: str) -> Env:
    """The same app, but its requests now arrive from `peer` (what the socket would report)."""
    env.client = TestClient(env.app, raise_server_exceptions=False, client=(peer, 50000))
    return env


def last_event(env: Env) -> dict:
    return env.events()[-1]


# ------------------------------------------------------------------------------------------------ security headers
@pytest.mark.parametrize("path, role, status", [
    ("/me", "viewer", 200), ("/me", None, 401), ("/nope", "viewer", 404), ("/products/abc", "viewer", 422),
    ("/products", "viewer", 200), ("/health/live", None, 200), ("/health/ready", None, 503)])   # 503: not started
def test_every_answer_carries_the_security_headers(path, role, status):
    r = Env().get(path, role)
    assert r.status_code == status
    for name, value in EXPECTED_HEADERS.items():
        assert r.headers[name] == value, name
    assert r.headers["content-security-policy"] == "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'"
    assert "camera=()" in r.headers["permissions-policy"] and r.headers["x-request-id"]


def test_answers_produced_by_inner_layers_carry_them_too():
    env = Env(max_body_bytes=1024)
    too_big = env.post("/products", "approver", json={"name": "x" * 5000})
    assert too_big.status_code == 413 and too_big.headers["content-security-policy"]
    wrong_type = env.post("/products", "approver", content=b"name=x", headers={"Content-Type": "text/plain"})
    assert wrong_type.status_code == 415 and wrong_type.headers["permissions-policy"]


def test_hsts_is_sent_only_when_it_is_configured_and_with_exactly_that_lifetime():
    assert "strict-transport-security" not in Env().get("/me", "viewer").headers
    assert Env(hsts_seconds=31536000).get("/me", "viewer").headers["strict-transport-security"] == "max-age=31536000"
    refused = Env(hsts_seconds=600).get("/me")
    assert refused.status_code == 401 and refused.headers["strict-transport-security"] == "max-age=600"


def test_the_api_docs_page_is_the_one_thing_the_content_security_policy_does_not_cover():
    env = Env(enable_docs=True)
    docs = env.get("/docs")
    assert docs.status_code == 200 and "content-security-policy" not in docs.headers      # Swagger UI needs its scripts
    assert docs.headers["x-frame-options"] == "DENY"
    assert env.get("/openapi.json").status_code == 200
    assert "content-security-policy" in env.get("/me", "viewer").headers


# ---------------------------------------------------------------------------------- who the client is (proxy trust)
TRUSTED = ProxyTrust(["10.0.0.5", "10.1.0.0/16"])
CLIENT_IP_CASES = [
    # peer,            X-Forwarded-For,                      expected
    ("203.0.113.9", None, "203.0.113.9"),                                     # direct, no header
    ("203.0.113.9", "1.2.3.4", "203.0.113.9"),                                # an UNTRUSTED peer's header is ignored
    ("10.0.0.5", None, "10.0.0.5"),                                           # trusted proxy, nothing forwarded
    ("10.0.0.5", "198.51.100.7", "198.51.100.7"),                             # the normal case
    ("10.0.0.5", "6.6.6.6, 198.51.100.7", "198.51.100.7"),                    # a client-prepended entry is never read
    ("10.0.0.5", "198.51.100.7, 10.1.2.3", "198.51.100.7"),                   # a second trusted proxy in the chain is skipped
    ("10.0.0.5", "10.1.2.3, 10.1.9.9", "10.1.2.3"),                           # every hop is ours: the leftmost is the caller
    ("10.0.0.5", "garbage", "10.0.0.5"),                                      # malformed: believe none of it
    ("10.0.0.5", "198.51.100.7, garbage", "10.0.0.5"),
    ("10.0.0.5", "198.51.100.7, ", "198.51.100.7"),
    ("10.0.0.5", "  198.51.100.7  ", "198.51.100.7"),
    ("::ffff:10.0.0.5", "198.51.100.7", "198.51.100.7"),                      # a dual-stack listener reports IPv4 as IPv4-mapped IPv6
    ("10.0.0.5", "2001:db8::7", "2001:db8::7"),
    ("10.0.0.5", "[2001:db8::7]", "2001:db8::7"),
    ("testclient", "1.2.3.4", "testclient"),                                  # a peer that is not an address is never trusted
]


@pytest.mark.parametrize("peer, forwarded, expected", CLIENT_IP_CASES)
def test_client_ip_resolution(peer, forwarded, expected):
    assert TRUSTED.client_ip(peer, forwarded) == expected


def test_with_no_trusted_proxy_nothing_is_ever_believed():
    nobody = ProxyTrust([])
    assert not nobody and nobody.client_ip("10.0.0.5", "198.51.100.7") == "10.0.0.5"
    assert nobody.says_cleartext("10.0.0.5", "http") is False


@pytest.mark.parametrize("peer, proto, cleartext", [
    ("10.0.0.5", "http", True), ("10.0.0.5", "https", False), ("10.0.0.5", "https, http", True), ("10.0.0.5", "http, https", True),
    ("10.0.0.5", "HTTPS", False), ("10.0.0.5", None, False), ("10.0.0.5", "", False), ("203.0.113.9", "http", False)])
def test_says_cleartext(peer, proto, cleartext):
    assert TRUSTED.says_cleartext(peer, proto) is cleartext


def test_the_recorded_client_address_follows_the_trust_rules_end_to_end():
    behind = from_peer(Env(trusted_proxies=(f"{PROXY}/32",)), PROXY)
    behind.get("/me", headers={"X-Forwarded-For": "6.6.6.6, 198.51.100.7"})              # a failed login, via the proxy
    assert last_event(behind)["client_ip"] == "198.51.100.7"
    direct = from_peer(Env(trusted_proxies=(f"{PROXY}/32",)), "203.0.113.9")
    direct.get("/me", headers={"X-Forwarded-For": "198.51.100.7"})                       # someone claiming to be someone else
    assert last_event(direct)["client_ip"] == "203.0.113.9"
    unconfigured = from_peer(Env(), PROXY)
    unconfigured.get("/me", headers={"X-Forwarded-For": "198.51.100.7"})
    assert last_event(unconfigured)["client_ip"] == PROXY


def test_a_client_cannot_dodge_the_login_throttle_by_inventing_addresses():
    env = from_peer(Env(auth_fail_limit_per_minute=3), "203.0.113.9")                    # no proxy is trusted
    codes = [env.get("/me", headers={"X-Forwarded-For": f"198.51.100.{i}"}).status_code for i in range(1, 7)]
    assert codes[:3] == [401, 401, 401] and codes[3:] == [429, 429, 429]


def test_behind_a_trusted_proxy_one_clients_failures_do_not_lock_out_another():
    env = from_peer(Env(auth_fail_limit_per_minute=3, trusted_proxies=(f"{PROXY}/32",)), PROXY)
    for _ in range(4):
        env.get("/me", headers={"X-Forwarded-For": "198.51.100.7"})
    assert env.get("/me", headers={"X-Forwarded-For": "198.51.100.7"}).status_code == 429     # the noisy client is throttled
    assert env.get("/me", headers={"X-Forwarded-For": "198.51.100.8"}).status_code == 401     # a different one is not
    assert env.get("/me", "viewer", headers={"X-Forwarded-For": "198.51.100.7"}).status_code == 200   # and a valid key always works


# ------------------------------------------------------------------------------------------------ HTTPS required
def https_env(peer=PROXY, **over):
    return from_peer(Env(trusted_proxies=(f"{PROXY}/32",), require_https=True, **over), peer)


def test_a_trusted_proxy_that_forwarded_plain_http_is_refused_and_it_is_recorded():
    env = https_env()
    r = env.get("/me", "viewer", headers={"X-Forwarded-Proto": "http"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "HTTPS_REQUIRED"
    assert r.json()["error"]["request_id"] == r.headers["x-request-id"]
    event = last_event(env)
    assert event["error_code"] == "HTTPS_REQUIRED" and event["event_type"] == "ACCESS_DENIED" and event["status"] == 403


@pytest.mark.parametrize("proto, status", [("https", 200), ("HTTPS", 200), (None, 200), ("http", 403), ("https, http", 403)])
def test_what_the_proxy_says_decides(proto, status):
    headers = {"X-Forwarded-Proto": proto} if proto else {}
    assert https_env().get("/me", "viewer", headers=headers).status_code == status


def test_the_refusal_comes_before_authentication_and_before_any_effect():
    env = https_env()
    r = env.post("/products", "approver", json=env.product_body(), headers={"X-Forwarded-Proto": "http"})
    assert r.status_code == 403 and env.conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0


def test_health_probes_are_exempt_because_the_orchestrator_may_call_them_over_http():
    env = https_env()
    assert env.get("/health/live", headers={"X-Forwarded-Proto": "http"}).status_code == 200
    ready = env.get("/health/ready", headers={"X-Forwarded-Proto": "http"})
    assert ready.status_code == 503 and "HTTPS_REQUIRED" not in ready.text        # "not started" (no lifespan here), not "https required"


def test_a_header_from_an_untrusted_peer_is_ignored_not_obeyed():
    env = https_env(peer="203.0.113.9")
    assert env.get("/me", "viewer", headers={"X-Forwarded-Proto": "http"}).status_code == 200    # it is not the proxy's word


def test_require_https_off_means_the_header_changes_nothing():
    env = from_peer(Env(trusted_proxies=(f"{PROXY}/32",)), PROXY)
    assert env.get("/me", "viewer", headers={"X-Forwarded-Proto": "http"}).status_code == 200


# ------------------------------------------------------------------------------------------------------------ CORS
ORIGIN = "https://hermes.example.com"


def preflight(env: Env, origin=ORIGIN, method="POST", headers="authorization, content-type, idempotency-key"):
    return env.client.request("OPTIONS", "/products", headers={
        "Origin": origin, "Access-Control-Request-Method": method, "Access-Control-Request-Headers": headers})


def test_without_a_configured_origin_there_are_no_cors_headers_at_all():
    env = Env()
    r = env.get("/me", "viewer", headers={"Origin": ORIGIN})
    assert r.status_code == 200 and not [h for h in r.headers if h.startswith("access-control") or h == "vary"]
    assert preflight(env).status_code in (401, 405)                           # nothing is answered on the API's behalf


def test_a_preflight_from_a_listed_origin_is_answered_without_credentials():
    env = Env(cors_allowed_origins=(ORIGIN,))
    r = preflight(env)
    assert r.status_code == 204 and r.content == b""
    assert r.headers["access-control-allow-origin"] == ORIGIN and r.headers["vary"] == "Origin"
    assert r.headers["access-control-allow-methods"] == "GET, POST, OPTIONS"
    assert "idempotency-key" in r.headers["access-control-allow-headers"].lower()
    assert "access-control-allow-credentials" not in r.headers and "*" not in r.headers["access-control-allow-origin"]
    assert r.headers["x-content-type-options"] == "nosniff"                   # still inside the security-header layer


@pytest.mark.parametrize("kwargs", [
    {"origin": "https://evil.example.net"}, {"origin": "http://hermes.example.com"}, {"origin": "https://hermes.example.com.evil.net"},
    {"origin": "null"}, {"method": "DELETE"}, {"method": "PUT"}, {"headers": "x-custom"}, {"headers": "authorization, x-admin"}])
def test_a_preflight_for_anything_not_listed_is_refused_and_recorded(kwargs):
    env = Env(cors_allowed_origins=(ORIGIN,))
    r = preflight(env, **kwargs)
    assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN" and "access-control-allow-origin" not in r.headers
    assert last_event(env)["event_type"] == "ACCESS_DENIED"


def test_a_real_request_from_a_listed_origin_gets_exactly_that_origin_back():
    env = Env(cors_allowed_origins=(ORIGIN, "http://localhost:3000"))
    r = env.get("/me", "viewer", headers={"Origin": ORIGIN})
    assert r.headers["access-control-allow-origin"] == ORIGIN and "Origin" in r.headers["vary"]
    assert "X-Request-ID" in r.headers["access-control-expose-headers"] and "access-control-allow-credentials" not in r.headers
    assert env.get("/me", "viewer", headers={"Origin": "http://localhost:3000"}).headers["access-control-allow-origin"] == "http://localhost:3000"


def test_an_error_answer_to_a_listed_origin_is_readable_by_that_page_too():
    r = Env(cors_allowed_origins=(ORIGIN,)).get("/me", headers={"Origin": ORIGIN})       # no key: 401
    assert r.status_code == 401 and r.headers["access-control-allow-origin"] == ORIGIN


def test_cors_is_not_authorisation_an_unlisted_origin_still_has_to_authenticate():
    env = Env(cors_allowed_origins=(ORIGIN,))
    other = {"Origin": "https://evil.example.net"}
    r = env.get("/me", headers=other)
    assert r.status_code == 401 and "access-control-allow-origin" not in r.headers
    ok = env.get("/me", "viewer", headers=other)
    assert ok.status_code == 200 and "access-control-allow-origin" not in ok.headers and ok.headers["vary"] == "Origin"


@pytest.mark.parametrize("value", ["*", "https://*.example.com", "https://hermes.example.com/app", "ftp://x.example.com",
                                   "hermes.example.com", "https://user:pw@x.example.com", "https://x.example.com?a=1", "https://"])
def test_an_origin_that_is_not_exactly_an_origin_is_refused_at_start_up(value):
    with pytest.raises(ConfigError):
        Settings.from_env({"HERMES_CORS_ALLOWED_ORIGINS": value})


def test_origins_are_normalised_and_deduplicated():
    s = Settings.from_env({"HERMES_CORS_ALLOWED_ORIGINS": "HTTPS://Hermes.Example.com/, https://hermes.example.com , http://[::1]:3000"})
    assert s.cors_allowed_origins == ("https://hermes.example.com", "http://[::1]:3000")


def test_trusted_proxies_are_validated_and_normalised():
    assert Settings.from_env({"HERMES_TRUSTED_PROXIES": "10.0.0.5, 10.1.0.0/16, ::1"}).trusted_proxies == ("10.0.0.5/32", "10.1.0.0/16", "::1/128")
    assert all(ipaddress.ip_network(n) for n in Settings.from_env({"HERMES_TRUSTED_PROXIES": "10.0.0.5"}).trusted_proxies)
    for bad in ("nope", "10.0.0.5/99", "10.0.0.5;10.0.0.6"):
        with pytest.raises(ConfigError):
            Settings.from_env({"HERMES_TRUSTED_PROXIES": bad})


@pytest.mark.parametrize("name, value", [("HERMES_HSTS_SECONDS", "-1"), ("HERMES_HSTS_SECONDS", "99999999"),
                                         ("HERMES_AI_TIMEOUT_SECONDS", "0"), ("HERMES_AI_TIMEOUT_SECONDS", "601"),
                                         ("HERMES_AI_MAX_RETRIES", "6"), ("HERMES_DB_BUSY_TIMEOUT_MS", "99")])
def test_numeric_settings_are_bounded(name, value):
    with pytest.raises(ConfigError):
        Settings.from_env({"HERMES_ENV": "development", name: value}).validate()
