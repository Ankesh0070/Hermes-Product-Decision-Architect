"""Dependency failures, bounded timeouts and safe retries.

The two dependencies that can fail in front of a caller are the database and the AI service. Both must end in a clear,
secret-free 503 that says whether retrying helps, must leave nothing half-written, and must not use up an Idempotency-Key.
The AI client here is the REAL `make_claude_proposer` over a scripted stand-in for the SDK client, so the mapping of the
SDK's own exception types is what is tested, not a re-implementation of it.
"""
import copy
import json
import sqlite3
import threading
from types import SimpleNamespace

import anthropic
import httpx
import pytest
from fastapi.testclient import TestClient

from app import agent
from app.agent import ProposerUnavailable, make_claude_proposer, parse_user_message
from app.api import create_app, get_conn, get_proposer
from app.hardening.errors import ErrorCode
from conftest import DECISION, EVIDENCE, fake_proposer, make_draft
from hardening_support import ACTORS, Env
from ops_support import LogCapture
from test_production_concurrency import APPROVER, Live

REQUEST = httpx.Request("POST", "https://api.anthropic.com/v1/messages")


def status_error(cls, status, text="upstream said no"):
    return cls(text, response=httpx.Response(status, request=REQUEST), body=None)


class Script:
    """A stand-in for anthropic.Anthropic().messages: each call plays the next step (an exception to raise, or a function
    that builds the response), and the last step repeats."""

    def __init__(self, *steps):
        self.steps, self.calls, self.messages = list(steps), 0, self
        self.client = SimpleNamespace(messages=self)

    def parse(self, **kw):
        self.calls += 1
        step = self.steps.pop(0) if len(self.steps) > 1 else self.steps[0]
        if isinstance(step, BaseException):
            raise step
        return step(kw)


def good(kw):
    ev_id = parse_user_message(kw["messages"][0]["content"])["new_evidence"]["id"]      # the model is sent a data block (agent.render_user_message)
    return SimpleNamespace(stop_reason="end_turn", parsed_output=make_draft(action="REVERSE", cited=[ev_id], fact_ev_id=ev_id))


def refusal(kw):
    return SimpleNamespace(stop_reason="refusal", parsed_output=None)


def nothing(kw):
    return SimpleNamespace(stop_reason="max_tokens", parsed_output=None)


def live_with(tmp_path, script, **settings):
    return Live(tmp_path, proposer=make_claude_proposer(client=script.client), **settings)


def analysis_for(live):
    pid = live.ok("POST", "/products", "approver", {"name": "P", "approved_by": APPROVER, "decision": copy.deepcopy(DECISION)})["product_id"]
    ev = live.ok("POST", f"/products/{pid}/evidence", "analyst", copy.deepcopy(EVIDENCE))["evidence_id"]
    return pid, live.ok("POST", f"/evidence/{ev}/analyze", "analyst")["id"]


def proposals(live) -> int:
    conn = sqlite3.connect(live.db_path)
    try:
        return conn.execute("SELECT COUNT(*) FROM proposals").fetchone()[0]
    finally:
        conn.close()


def events_of(live, code):
    r = live.call("GET", "/security-events", "auditor")
    assert r.status_code == 200, r.text
    return [e for e in r.json()["events"] if e["error_code"] == code]


# ================================================================================================ the AI service fails
RETRYABLE = [
    ("timeout", lambda: anthropic.APITimeoutError(request=REQUEST)),
    ("connection", lambda: anthropic.APIConnectionError(message="boom", request=REQUEST)),
    ("http_429", lambda: status_error(anthropic.RateLimitError, 429)),
    ("http_500", lambda: status_error(anthropic.InternalServerError, 500)),
    ("http_529", lambda: status_error(anthropic.APIStatusError, 529, "overloaded")),
]
PERMANENT = [
    ("http_401", lambda: status_error(anthropic.AuthenticationError, 401)),
    ("http_403", lambda: status_error(anthropic.PermissionDeniedError, 403)),
    ("http_400", lambda: status_error(anthropic.BadRequestError, 400)),
]


@pytest.mark.parametrize("reason, make", RETRYABLE, ids=[r for r, _ in RETRYABLE])
def test_a_transient_ai_failure_is_a_503_that_says_retry_and_stores_nothing(tmp_path, reason, make):
    live = live_with(tmp_path, Script(make()))
    _, analysis = analysis_for(live)
    r = live.call("POST", f"/analyses/{analysis}/propose", "analyst")
    body = r.json()
    assert r.status_code == 503 and body["error"]["code"] == ErrorCode.UPSTREAM_UNAVAILABLE.value
    assert r.headers["Retry-After"] == "15" and body["error"]["request_id"] == r.headers["X-Request-ID"]
    assert proposals(live) == 0
    event = events_of(live, "UPSTREAM_UNAVAILABLE")[0]
    assert event["event_type"] == "SERVER_ERROR" and event["detail"] == {"reason": reason} and event["request_id"] == body["error"]["request_id"]


@pytest.mark.parametrize("reason, make", PERMANENT, ids=[r for r, _ in PERMANENT])
def test_a_permanent_ai_failure_is_a_503_that_does_not_invite_a_retry(tmp_path, reason, make):
    live = live_with(tmp_path, Script(make()))
    _, analysis = analysis_for(live)
    r = live.call("POST", f"/analyses/{analysis}/propose", "analyst")
    assert r.status_code == 503 and r.json()["error"]["code"] == "UPSTREAM_UNAVAILABLE" and "Retry-After" not in r.headers
    assert "unlikely to change" in r.json()["error"]["message"] and proposals(live) == 0
    assert events_of(live, "UPSTREAM_UNAVAILABLE")[0]["detail"] == {"reason": reason}


@pytest.mark.parametrize("step, reason", [(refusal, "declined"), (nothing, "no_structured_output")])
def test_a_refusal_or_an_empty_reply_is_not_a_server_crash_and_not_retryable(tmp_path, step, reason):
    live = live_with(tmp_path, Script(step))
    _, analysis = analysis_for(live)
    r = live.call("POST", f"/analyses/{analysis}/propose", "analyst")
    assert r.status_code == 503 and r.json()["error"]["code"] == "UPSTREAM_UNAVAILABLE" and "Retry-After" not in r.headers
    assert events_of(live, "UPSTREAM_UNAVAILABLE")[0]["detail"] == {"reason": reason}
    assert events_of(live, "INTERNAL_ERROR") == []


def test_a_reply_that_does_not_fit_the_schema_is_not_shown_to_the_client_as_a_422_with_the_models_words(tmp_path):
    """pydantic's ValidationError is a ValueError, which the API would otherwise turn into 422 INVALID_INPUT and echo."""
    secret_in_reply = "model-said-" + "x" * 20

    def malformed(kw):
        from app.agent import ProposalDraft
        return ProposalDraft.model_validate({"action": secret_in_reply})
    live = live_with(tmp_path, Script(malformed))
    _, analysis = analysis_for(live)
    r = live.call("POST", f"/analyses/{analysis}/propose", "analyst")
    assert r.status_code == 503 and r.json()["error"]["code"] == "UPSTREAM_UNAVAILABLE" and secret_in_reply not in r.text
    assert events_of(live, "UPSTREAM_UNAVAILABLE")[0]["detail"] == {"reason": "unusable_output"}


def test_nothing_the_provider_says_reaches_the_client_the_logs_or_the_events(tmp_path):
    canary = "sk-" + "ant-api03-" + "Q" * 32
    live = live_with(tmp_path, Script(status_error(anthropic.AuthenticationError, 401, f"invalid x-api-key {canary}")))
    _, analysis = analysis_for(live)
    with LogCapture() as logs:
        r = live.call("POST", f"/analyses/{analysis}/propose", "analyst")
    events = live.call("GET", "/security-events", "auditor").text
    assert r.status_code == 503
    for where in (r.text, "\n".join(logs.lines()), events):
        assert canary not in where and "x-api-key" not in where
    assert any("reason=http_401" in line for line in logs.lines())                         # the operator still learns why


def test_after_a_failure_the_same_request_succeeds_once_the_service_is_back_and_makes_one_proposal(tmp_path):
    script = Script(anthropic.APITimeoutError(request=REQUEST), good)
    live = live_with(tmp_path, script)
    _, analysis = analysis_for(live)
    path = f"/analyses/{analysis}/propose"
    first = live.call("POST", path, "analyst")
    assert first.status_code == 503 and proposals(live) == 0
    second = live.call("POST", path, "analyst")
    assert second.status_code == 200 and proposals(live) == 1 and script.calls == 2


def test_a_failed_ai_call_does_not_use_up_the_idempotency_key_and_the_success_is_replayed_not_repeated(tmp_path):
    script = Script(status_error(anthropic.InternalServerError, 500), good)
    live = live_with(tmp_path, script, require_idempotency_key=True)
    pid = live.client.post("/products", headers={"Authorization": f"Bearer {live.keys['approver']}", "Idempotency-Key": "make-product-0001"},
                           json={"name": "P", "approved_by": APPROVER, "decision": copy.deepcopy(DECISION)}).json()["product_id"]

    def send(path, role, key, body=None):
        return live.client.post(path, headers={"Authorization": f"Bearer {live.keys[role]}", "Idempotency-Key": key}, json=body)
    ev = send(f"/products/{pid}/evidence", "analyst", "evidence-0001", copy.deepcopy(EVIDENCE)).json()["evidence_id"]
    analysis = send(f"/evidence/{ev}/analyze", "analyst", "analyze-0001").json()["id"]
    path = f"/analyses/{analysis}/propose"
    failed = send(path, "analyst", "propose-0001")
    assert failed.status_code == 503 and "Idempotent-Replay" not in failed.headers
    worked = send(path, "analyst", "propose-0001")                                    # same key: it really runs again
    assert worked.status_code == 200 and "Idempotent-Replay" not in worked.headers
    again = send(path, "analyst", "propose-0001")                                     # and now it is replayed, not repeated
    assert again.status_code == 200 and again.headers["Idempotent-Replay"] == "true" and again.content == worked.content
    assert script.calls == 2 and proposals(live) == 1                                 # the model was asked twice in total, never a third time


def test_the_database_is_not_held_while_the_ai_service_is_failing(tmp_path):
    live = live_with(tmp_path, Script(anthropic.APITimeoutError(request=REQUEST)))
    _, analysis = analysis_for(live)
    assert live.call("POST", f"/analyses/{analysis}/propose", "analyst").status_code == 503
    assert live.call("GET", "/products", "viewer").status_code == 200
    assert live.call("GET", "/products", "viewer").status_code == 200


# ============================================================================================ the AI client is bounded
class Recorder:
    def __init__(self):
        self.kwargs = None

    def __call__(self, **kwargs):
        self.kwargs = kwargs
        return SimpleNamespace(messages=SimpleNamespace(parse=lambda **kw: None))


def test_the_proposer_builds_its_client_with_the_configured_timeout_and_retries(monkeypatch):
    seen = Recorder()
    monkeypatch.setattr(agent.anthropic, "Anthropic", seen)
    make_claude_proposer(timeout_seconds=7, max_retries=1)
    assert seen.kwargs == {"timeout": 7.0, "max_retries": 1}
    make_claude_proposer(timeout_seconds=90, max_retries=0)
    assert seen.kwargs == {"timeout": 90.0, "max_retries": 0}                          # zero retries is a real choice, not "unset"
    make_claude_proposer()
    assert seen.kwargs == {}


def test_each_app_builds_its_own_proposer_from_its_own_settings(monkeypatch):
    built = []

    def fake_make(**kwargs):
        built.append(kwargs)
        return fake_proposer(action="REVERSE")
    monkeypatch.setattr("app.api.make_claude_proposer", fake_make)
    for seconds, retries in ((7, 1), (45, 4)):
        env = Env(ai_timeout_seconds=seconds, ai_max_retries=retries)
        del env.app.dependency_overrides[get_proposer]                                 # use the real dependency
        pid = env.make_product()
        ev = env.post(f"/products/{pid}/evidence", "analyst", json=copy.deepcopy(EVIDENCE)).json()["evidence_id"]
        analysis = env.post(f"/evidence/{ev}/analyze", "analyst").json()["id"]
        assert env.post(f"/analyses/{analysis}/propose", "analyst").status_code == 200
        assert env.post(f"/analyses/{analysis}/propose", "analyst").status_code == 200
    assert built == [{"timeout_seconds": 7, "max_retries": 1}, {"timeout_seconds": 45, "max_retries": 4}]   # once per app, not once per process


def test_the_provider_exception_text_is_not_carried_by_the_internal_error():
    exc = agent._unavailable(status_error(anthropic.AuthenticationError, 401, "secret-text"))
    assert isinstance(exc, ProposerUnavailable) and "secret-text" not in str(exc) and exc.reason == "http_401" and exc.retryable is False


# ======================================================================================= the database fails under a request
@pytest.mark.parametrize("message", ["disk I/O error", "database or disk is full", "unable to open database file",
                                     "attempt to write a readonly database"])
def test_a_storage_failure_is_a_503_without_the_sqlite_text(message):
    env = Env(raise_server_exceptions=False)
    secret_path = "C:/very/secret/place/hermes.db"

    def broken():
        raise sqlite3.OperationalError(f"{message} {secret_path}")
    env.app.dependency_overrides[get_conn] = broken
    r = env.get("/products", "viewer")
    assert r.status_code == 503 and r.json()["error"]["code"] == "SERVICE_UNAVAILABLE" and r.headers["Retry-After"] == "5"
    assert message not in r.text and secret_path not in r.text and "OperationalError" not in r.text
    event = next(e for e in env.events() if e["error_code"] == "SERVICE_UNAVAILABLE")
    assert event["detail"] == {"exception": "OperationalError"}


def test_a_damaged_file_is_also_a_503_not_a_bug_report():
    env = Env(raise_server_exceptions=False)

    def broken():
        raise sqlite3.DatabaseError("database disk image is malformed")
    env.app.dependency_overrides[get_conn] = broken
    r = env.get("/products", "viewer")
    assert r.status_code == 503 and "malformed" not in r.text


@pytest.mark.parametrize("exc", [sqlite3.IntegrityError("UNIQUE constraint failed: products.name"),
                                 sqlite3.ProgrammingError("Cannot operate on a closed database."),
                                 sqlite3.InterfaceError("bad parameter")])
def test_a_programming_error_stays_a_500_because_retrying_it_cannot_help(exc):
    env = Env(raise_server_exceptions=False)

    def broken():
        raise exc
    env.app.dependency_overrides[get_conn] = broken
    r = env.get("/products", "viewer")
    assert r.status_code == 500 and r.json()["error"]["code"] == "INTERNAL_ERROR" and str(exc) not in r.text


def test_a_database_failure_on_a_write_does_not_use_up_the_key_and_the_retry_creates_exactly_one_product():
    env = Env(raise_server_exceptions=False, require_idempotency_key=True)
    key = {"Idempotency-Key": "create-product-0001"}

    def broken():
        raise sqlite3.OperationalError("disk I/O error")
    env.app.dependency_overrides[get_conn] = broken
    failed = env.post("/products", "approver", json=env.product_body("Once"), headers=key)
    assert failed.status_code == 503 and "Idempotent-Replay" not in failed.headers
    env.app.dependency_overrides[get_conn] = lambda: env.conn                          # the disk is back
    worked = env.post("/products", "approver", json=env.product_body("Once"), headers=key)
    again = env.post("/products", "approver", json=env.product_body("Once"), headers=key)
    assert worked.status_code == 200 and again.headers["Idempotent-Replay"] == "true" and again.content == worked.content
    assert env.conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 1


# ===================================================================== retries and parallel duplicates, over real HTTP
def keyed_proposal(live):
    """A pending proposal, made through an API that insists on an Idempotency-Key on every POST."""
    def send(path, role, key, body=None):
        r = live.client.post(path, headers={"Authorization": f"Bearer {live.keys[role]}", "Idempotency-Key": key}, json=body)
        assert r.status_code == 200, f"{path}: {r.status_code} {r.text}"
        return r.json()
    pid = send("/products", "approver", "setup-product-1", {"name": "P", "approved_by": APPROVER, "decision": copy.deepcopy(DECISION)})["product_id"]
    ev = send(f"/products/{pid}/evidence", "analyst", "setup-evidence-1", copy.deepcopy(EVIDENCE))["evidence_id"]
    analysis = send(f"/evidence/{ev}/analyze", "analyst", "setup-analysis-1")["id"]
    return pid, send(f"/analyses/{analysis}/propose", "analyst", "setup-propose-1")


def test_sixteen_simultaneous_retries_of_one_approval_make_exactly_one_version(tmp_path):
    live = Live(tmp_path, require_idempotency_key=True)
    pid, proposal = keyed_proposal(live)
    path = f"/proposals/{proposal['id']}/approve"
    results = []

    def attempt():
        r = live.client.post(path, headers={"Authorization": f"Bearer {live.keys['approver']}", "Idempotency-Key": "approve-0000001"},
                             json={"approver": APPROVER, "confirm": "APPROVE v2"})
        results.append(r)
    threads = [threading.Thread(target=attempt) for _ in range(16)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert len(results) == 16
    ok = [r for r in results if r.status_code == 200]
    rest = [r for r in results if r.status_code != 200]
    assert ok and len({r.content for r in ok}) == 1                                    # everyone who was told "approved" was told the same thing
    assert all(r.status_code == 409 and r.json()["error"]["code"] == "IDEMPOTENCY_IN_PROGRESS" and "Retry-After" in r.headers for r in rest)
    conn = sqlite3.connect(live.db_path)
    try:
        assert [v[0] for v in conn.execute("SELECT version FROM decision_versions WHERE product_id=? ORDER BY version", (pid,))] == [1, 2]
    finally:
        conn.close()
    final = live.client.post(path, headers={"Authorization": f"Bearer {live.keys['approver']}", "Idempotency-Key": "approve-0000001"},
                             json={"approver": APPROVER, "confirm": "APPROVE v2"})
    assert final.status_code == 200 and final.headers["Idempotent-Replay"] == "true"


def test_without_a_key_a_retried_approval_is_refused_by_the_domain_not_applied_twice(tmp_path):
    live = Live(tmp_path)
    pid, proposal = live.make_proposal()
    path = f"/proposals/{proposal['id']}/approve"
    body = {"approver": APPROVER, "confirm": "APPROVE v2"}
    assert live.call("POST", path, "approver", body).status_code == 200
    again = live.call("POST", path, "approver", body)
    assert again.status_code == 409 and again.json()["error"]["code"] == "ALREADY_DECIDED"


def test_the_production_gate_refuses_to_run_where_a_retry_could_act_twice():
    from app.hardening import production
    from app.hardening.settings import Settings
    findings = production.assess(Settings(env="production", require_idempotency_key=False), {}, filesystem=False)
    assert any(f.variable == "HERMES_REQUIRE_IDEMPOTENCY_KEY" and f.severity == production.ERROR for f in findings)


# ================================================================== one failure, findable from every side (observability)
@pytest.mark.parametrize("fail", ["database", "ai"])
def test_one_request_id_finds_the_failure_in_the_answer_the_access_log_the_recent_errors_and_the_metrics(fail, tmp_path):
    if fail == "database":
        env = Env(raise_server_exceptions=False)

        def broken():
            raise sqlite3.OperationalError("disk I/O error")
        env.app.dependency_overrides[get_conn] = broken
        with LogCapture() as logs:
            r = env.get("/products", "viewer")
        events, code = env.events(event_type="SERVER_ERROR"), "SERVICE_UNAVAILABLE"
        text = env.get("/metrics", "auditor").text
    else:
        live = live_with(tmp_path, Script(anthropic.APITimeoutError(request=REQUEST)))
        _, analysis = analysis_for(live)
        with LogCapture() as logs:
            r = live.call("POST", f"/analyses/{analysis}/propose", "analyst")
        events = [e for e in live.call("GET", "/security-events", "auditor").json()["events"] if e["event_type"] == "SERVER_ERROR"]
        code, text = "UPSTREAM_UNAVAILABLE", live.call("GET", "/metrics", "auditor").text
    request_id = r.json()["error"]["request_id"]
    assert r.status_code == 503 and r.headers["X-Request-ID"] == request_id and request_id.startswith("req_")
    line = next(rec for rec in logs.access() if rec["request_id"] == request_id)
    assert line["status_code"] == 503 and line["error_code"] == code and line["level"] == "ERROR"
    event = next(e for e in events if e["request_id"] == request_id)
    assert event["error_code"] == code and event["status"] == 503
    assert 'hermes_security_events_total{event_type="SERVER_ERROR"}' in text
