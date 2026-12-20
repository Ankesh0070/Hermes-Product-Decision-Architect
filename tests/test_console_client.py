"""The console's API client: error classification, key handling, idempotency, and fidelity to the real API.

The first half uses a fake transport so every failure shape can be produced on demand. The second half runs the client
against the real application in-process and checks that each method it offers hits a route that really exists.
"""
import copy
import pickle

import pytest
import requests

import ui_support                                              # noqa: F401  (puts ui/ on sys.path)
from hermes_console.client import (KIND_BY_STATUS, PROBLEM_KINDS, ApiClient, ApiProblem, new_idempotency_key)
from hermes_console.identity import Identity
from hardening_support import Env
from ops_support import OpsEnv

SECRET = "hpk_" + "a" * 8 + "-fake-key-for-tests"


class FakeResponse:
    def __init__(self, status=200, body=None, headers=None, raw=None):
        self.status_code, self._body, self.headers, self._raw = status, body, headers or {}, raw

    def json(self):
        if self._raw is not None:
            raise ValueError("not json")
        return self._body


class FakeHttp:
    """Records every request; answers with the queued response (or raises the queued exception)."""

    def __init__(self, *queue):
        self.queue, self.sent = list(queue), []

    def request(self, method, url, **kw):
        self.sent.append({"method": method, "url": url, **kw})
        nxt = self.queue.pop(0) if self.queue else FakeResponse(200, {})
        if isinstance(nxt, Exception):
            raise nxt
        return nxt


def client(*queue, key=SECRET):
    http = FakeHttp(*queue)
    return ApiClient("http://api.test/", key, http=http), http


def envelope(code, message, status, request_id="req_abc12345", details=None):
    error = {"code": code, "message": message, "request_id": request_id, "status": status}
    if details:
        error["details"] = details
    return {"error": error, "detail": message}


# ============================ error classification ============================
@pytest.mark.parametrize("status, kind", sorted(KIND_BY_STATUS.items()))
def test_every_known_status_maps_to_a_kind(status, kind):
    c, _ = client(FakeResponse(status, envelope("X", "m", status)))
    with pytest.raises(ApiProblem) as caught:
        c.get("/x")
    assert caught.value.kind == kind == KIND_BY_STATUS[status] and caught.value.status == status


@pytest.mark.parametrize("status, kind", [(500, "server"), (502, "server"), (504, "server"), (418, "unexpected"), (302, "unexpected")])
def test_other_statuses(status, kind):
    c, _ = client(FakeResponse(status, {}))
    with pytest.raises(ApiProblem) as caught:
        c.get("/x")
    assert caught.value.kind == kind and caught.value.kind in PROBLEM_KINDS


def test_the_apis_error_envelope_is_carried_over():
    c, _ = client(FakeResponse(409, envelope("STALE_VERSION", "Decision ka version aage badh chuka hai.", 409, "req_stale0001"),
                               headers={"Retry-After": "7"}))
    with pytest.raises(ApiProblem) as caught:
        c.post("/reviews/1/approve", {})
    p = caught.value
    assert (p.kind, p.code, p.request_id, p.retry_after) == ("conflict", "STALE_VERSION", "req_stale0001", 7)
    assert "aage badh" in p.message


def test_validation_details_survive():
    details = [{"loc": ["body", "reason"], "msg": "too long", "type": "string_too_long"}]
    c, _ = client(FakeResponse(422, envelope("VALIDATION_ERROR", "Request validation failed.", 422, details=details)))
    with pytest.raises(ApiProblem) as caught:
        c.get("/x")
    assert caught.value.details == details


def test_request_id_falls_back_to_the_response_header():
    c, _ = client(FakeResponse(500, {"unexpected": "shape"}, headers={"X-Request-ID": "req_header0001"}))
    with pytest.raises(ApiProblem) as caught:
        c.get("/x")
    assert caught.value.request_id == "req_header0001" and "HTTP 500" in caught.value.message


def test_a_non_json_error_page_is_never_echoed():
    c, _ = client(FakeResponse(502, raw="<html>secret internal stack trace</html>"))
    with pytest.raises(ApiProblem) as caught:
        c.get("/x")
    assert "secret internal" not in caught.value.message and caught.value.kind == "server"


def test_a_non_json_success_is_unexpected():
    c, _ = client(FakeResponse(200, raw="<html>proxy</html>"))
    with pytest.raises(ApiProblem) as caught:
        c.get("/x")
    assert caught.value.kind == "unexpected"


@pytest.mark.parametrize("raised, code", [(requests.Timeout("slow"), "TIMEOUT"), (requests.ConnectionError("refused"), "UNREACHABLE"),
                                          (requests.exceptions.SSLError("tls"), "UNREACHABLE")])
def test_network_failures_are_unavailable_without_internal_detail(raised, code):
    c, _ = client(raised)
    with pytest.raises(ApiProblem) as caught:
        c.get("/x")
    assert caught.value.kind == "unavailable" and caught.value.code == code and "refused" not in caught.value.message


def test_the_ready_probe_returns_a_503_as_an_answer():
    c, _ = client(FakeResponse(503, {"status": "not_ready", "checks": {"database": "fail"}}))
    status, body = c.ready()
    assert status == 503 and body["checks"]["database"] == "fail"
    c, _ = client(FakeResponse(500, {}))
    with pytest.raises(ApiProblem):
        c.ready()


# ============================ the key ============================
def test_the_key_is_sent_as_a_bearer_token_and_only_there():
    c, http = client(FakeResponse(200, {"ok": 1}))
    c.get("/products", limit=3)
    sent = http.sent[0]
    assert sent["headers"]["Authorization"] == f"Bearer {SECRET}"
    assert SECRET not in sent["url"] and SECRET not in str(sent["params"]) and sent["json"] is None


def test_a_client_without_a_key_sends_no_authorization():
    c, http = client(FakeResponse(200, {}), key=None)
    c.me()
    assert "Authorization" not in http.sent[0]["headers"] and not c.has_key


def test_public_endpoints_are_called_without_the_key():
    c, http = client(FakeResponse(200, {"status": "alive"}), FakeResponse(200, {"status": "ready", "checks": {}}))
    c.live()
    c.ready()
    assert all("Authorization" not in s["headers"] for s in http.sent)


def test_the_key_never_appears_in_repr_str_or_errors():
    c, _ = client(FakeResponse(401, envelope("AUTH_INVALID", f"bad key {SECRET}", 401)))
    assert SECRET not in repr(c) and SECRET not in str(c) and "key=set" in repr(c)
    with pytest.raises(ApiProblem) as caught:
        c.me()
    assert SECRET not in caught.value.message and SECRET not in repr(caught.value) and "[hidden]" in caught.value.message


def test_a_client_cannot_be_serialised_with_its_key():
    c, _ = client()
    with pytest.raises(TypeError):
        pickle.dumps(c)
    with pytest.raises(TypeError):
        copy.deepcopy(c)


# ============================ request shaping ============================
def test_post_always_carries_an_idempotency_key_and_get_never_does():
    c, http = client(FakeResponse(200, {}), FakeResponse(200, {}), FakeResponse(200, {}))
    c.get("/products")
    c.post("/products", {"a": 1})
    c.post("/products", {"a": 1}, idempotency_key="my-own-key-0001")
    assert "Idempotency-Key" not in http.sent[0]["headers"]
    first, second = http.sent[1]["headers"]["Idempotency-Key"], http.sent[2]["headers"]["Idempotency-Key"]
    assert first.startswith("console-") and 8 <= len(first) <= 128 and second == "my-own-key-0001"
    assert new_idempotency_key() != new_idempotency_key()


def test_empty_and_none_filters_are_dropped_and_booleans_are_json_style():
    c, http = client(FakeResponse(200, {}))
    c.decisions(q="", verdict=None, latest_only=True, product_id=3, cursor=None)
    assert http.sent[0]["params"] == {"latest_only": "true", "product_id": 3}


def test_base_url_is_joined_cleanly_and_host_has_no_scheme():
    c, http = client(FakeResponse(200, {}))
    c.get("/health")
    assert http.sent[0]["url"] == "http://api.test/health" and c.host == "api.test"


def test_the_model_call_gets_a_long_timeout_and_everything_else_a_short_one():
    c, http = client(FakeResponse(200, {}), FakeResponse(200, {}))
    c.propose(1)
    c.overview()
    assert http.sent[0]["timeout"] >= 120 > http.sent[1]["timeout"]


# ============================ identity ============================
def test_identity_is_built_only_from_the_apis_answer():
    me = {"id": "admin-1", "actor": "Admin One", "role": "admin", "permissions": ["audit:read", "decision:read"], "auth_mode": "enforced"}
    who = Identity.from_me(me)
    assert who.can("audit:read") and not who.can("decision:approve") and who.can(None) and who.display_name == "Admin One"
    assert Identity.from_me({**me, "actor": None, "auth_mode": "disabled"}).display_name.startswith("Local development")
    for broken in ({}, {"id": "x"}, None, {**me, "permissions": 5}):
        with pytest.raises(ApiProblem) as caught:
            Identity.from_me(broken)
        assert caught.value.kind == "unexpected"


# ============================ against the real API ============================
@pytest.fixture
def live(tmp_path):
    env = OpsEnv(tmp_path)
    env.client.__enter__()
    pid = env.make_product()
    draft = env.make_draft(pid)
    env.add_draft_evidence(draft)
    env.post(f"/drafts/{draft}/approve", "approver", json=env.approve_body(2))
    review = env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body(window_start="2026-12-01", window_end="2026-12-30")).json()

    class Http:
        def request(self, method, url, **kw):
            kw.pop("timeout", None)
            return env.client.request(method, url, **kw)
    env.pid, env.review_id = pid, review["id"]
    env.api = lambda role: ApiClient("http://hermes.test", env.keys[role], http=Http())
    yield env
    env.client.__exit__(None, None, None)
    env.conn.close()
    env.ops.close()


def test_every_read_method_hits_a_route_that_exists_and_returns_json(live):
    c, pid = live.api("admin"), live.pid
    calls = [c.me, c.live, c.ready, c.overview, c.decisions, c.review_queue, c.backups, c.products, c.metrics, c.audit_events,
             c.security_events, lambda: c.product(pid), lambda: c.decision(pid), lambda: c.decision(pid, 2), lambda: c.history(pid),
             lambda: c.diff(pid, 1, 2), lambda: c.trend(pid), lambda: c.audit_check(pid), lambda: c.review(live.review_id),
             lambda: c.draft_evidence_item(1)]
    for call in calls:
        result = call()
        assert result is not None, call


def test_the_client_and_the_real_api_agree_on_who_i_am_and_what_i_may_do(live):
    for role in ("viewer", "auditor", "approver"):
        who = Identity.from_me(live.api(role).me())
        assert who.role == role and who.can("decision:read")
        assert who.can("audit:read") == (role == "auditor") and who.can("decision:approve") == (role == "approver")


def test_a_wrong_key_is_signed_out_and_a_forbidden_call_is_denied(live):
    with pytest.raises(ApiProblem) as caught:
        ApiClient("http://hermes.test", "hpk_" + "0" * 40, http=live.api("viewer")._http).me()
    assert caught.value.kind == "signed_out" and caught.value.request_id.startswith("req_") and caught.value.code in ("AUTH_INVALID", "AUTH_REQUIRED")
    with pytest.raises(ApiProblem) as caught:
        live.api("viewer").audit_events()
    assert caught.value.kind == "denied" and caught.value.code == "FORBIDDEN"
    with pytest.raises(ApiProblem) as caught:
        live.api("viewer").review(999)
    assert caught.value.kind == "not_found" and caught.value.code == "NOT_FOUND"


def test_approve_and_reject_methods_work_end_to_end_and_replay_safely(live):
    approver = live.api("approver")
    review = approver.review(live.review_id)
    body = {"approver": "Approver One", "confirm": f"APPROVE v{review['base_version'] + 1}", "acknowledge_warnings": False}
    first = approver.approve_review(live.review_id, body, idempotency_key="console-retry-0001")
    again = approver.approve_review(live.review_id, body, idempotency_key="console-retry-0001")      # a retry after a timeout
    assert first == again and first["new_version"] == 3
    assert live.conn.execute("SELECT COUNT(*) FROM decision_versions").fetchone()[0] == 3        # acted once, not twice
    other = live.post(f"/products/{live.pid}/reviews", "analyst", json=live.review_body(window_start="2026-12-01", window_end="2026-12-30")).json()
    assert approver.reject_review(other["id"], "Approver One", "Source is weak.")["status"] == "REJECTED"
