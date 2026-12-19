"""End to end, the way production runs it: keys from a file, auth enforced, idempotency key mandatory, default rate limits."""
import copy
import json
import uuid

import pytest
from fastapi.testclient import TestClient

from app.api import create_app, get_conn, get_proposer
from app.db import connect, verify_chain
from app.hardening.auth import generate_key, hash_key
from app.hardening.settings import Settings
from conftest import EVIDENCE, fake_proposer
from hardening_support import ACTORS, BLOCK_EV, REVISION, ROLES, WARN_EV, Env


class Prod:
    """Built from environment-style settings and a key file on disk: the same path `uvicorn app.api:app` takes."""

    def __init__(self, tmp_path):
        self.keys = {r: generate_key() for r in ROLES}
        entries = [{"id": f"{r}-1", "actor": ACTORS[r], "role": r, "sha256": hash_key(k)} for r, k in self.keys.items()]
        key_file = tmp_path / "api_keys.json"
        key_file.write_text(json.dumps({"keys": entries}), encoding="utf-8")
        self.settings = Settings.from_env({
            "HERMES_API_KEYS_FILE": str(key_file), "HERMES_REQUIRE_IDEMPOTENCY_KEY": "true",
            "HERMES_OPS_DB_PATH": str(tmp_path / "ops.db")}).validate()
        assert (self.settings.env, self.settings.auth_mode) == ("production", "enforced")      # nothing was loosened
        self.app = create_app(self.settings)
        self.conn = connect(str(tmp_path / "hermes.db"))
        self.app.dependency_overrides[get_conn] = lambda: self.conn
        self.app.dependency_overrides[get_proposer] = lambda: fake_proposer(action="REVERSE")
        self.client = TestClient(self.app)

    def call(self, method, path, role, body=None, **params):
        headers = {"Authorization": f"Bearer {self.keys[role]}"}
        if method == "POST":
            headers["Idempotency-Key"] = uuid.uuid4().hex
        return self.client.request(method, path, headers=headers, json=body, params=params or None)

    def ok(self, method, path, role, body=None, **params):
        r = self.call(method, path, role, body, **params)
        assert r.status_code < 300, f"{method} {path} as {role}: {r.status_code} {r.text}"
        return r.json()


@pytest.fixture
def prod(tmp_path):
    p = Prod(tmp_path)
    with p.client:                                      # the lifespan runs: the server refuses to start if keys were missing
        yield p
    p.app.state.ops.close()


def decide_body(role, version, **extra):
    return {"approver": ACTORS[role], "confirm": f"APPROVE v{version}", **extra}


def test_the_whole_draft_lifecycle_across_roles(prod):
    pid = prod.ok("POST", "/products", "approver", {"name": "Checkout", "approved_by": ACTORS["approver"], "decision": _decision()})["product_id"]
    draft = prod.ok("POST", f"/products/{pid}/drafts", "analyst", _draft(ACTORS["analyst"]))["id"]
    prod.ok("POST", f"/drafts/{draft}/evidence", "analyst", _evidence())
    gate = prod.ok("GET", f"/drafts/{draft}/gate", "viewer")
    assert gate["decision"] == "ALLOW"

    assert prod.call("POST", f"/drafts/{draft}/approve", "analyst", decide_body("analyst", 2)).status_code == 403   # may prepare, not decide
    assert prod.call("POST", f"/drafts/{draft}/approve", "approver", decide_body("admin", 2)).status_code == 403    # not as someone else
    assert prod.ok("POST", f"/drafts/{draft}/approve", "approver", decide_body("approver", 2))["new_version"] == 2

    assert prod.ok("GET", f"/products/{pid}/decision", "viewer")["version"] == 2
    assert prod.call("GET", f"/products/{pid}/audit-log", "approver").status_code == 403         # approvers do not read their own trail
    log = prod.ok("GET", f"/products/{pid}/audit-log", "auditor")["events"]
    assert [e["event_type"] for e in log] == ["VERSION_CREATED", "VERSION_CREATED", "DRAFT_APPROVED"]
    assert all(e["request_id"] for e in log)                                                    # every API-made event is traceable
    assert len({e["request_id"] for e in log[:2]}) == 2 and log[1]["request_id"] == log[2]["request_id"]
    assert prod.ok("GET", f"/products/{pid}/audit-check", "auditor")["ok"] is True
    assert verify_chain(prod.conn, pid)["ok"] is True


def test_the_review_lifecycle_with_warning_and_blocked_paths(prod):
    pid = prod.ok("POST", "/products", "approver", {"name": "Reviews", "approved_by": ACTORS["approver"], "decision": _decision()})["product_id"]

    blocked = prod.ok("POST", f"/products/{pid}/reviews", "analyst", _review(**BLOCK_EV))
    assert blocked["gate"] == "BLOCKED"
    refused = prod.call("POST", f"/reviews/{blocked['id']}/approve", "approver",
                        decide_body("approver", 2, acknowledge_warnings=True, revision=REVISION))
    assert refused.status_code == 409 and refused.json()["error"]["code"] == "EVIDENCE_BLOCKED"
    assert prod.ok("POST", f"/reviews/{blocked['id']}/reject", "approver", {"reviewer": ACTORS["approver"], "reason": "galat cohort"})["status"] == "REJECTED"

    warned = prod.ok("POST", f"/products/{pid}/reviews", "analyst", _review(**WARN_EV))
    assert warned["gate"] == "NEEDS_ACKNOWLEDGEMENT"
    needs = prod.call("POST", f"/reviews/{warned['id']}/approve", "approver", decide_body("approver", 2, revision=REVISION))
    assert needs.status_code == 422 and needs.json()["error"]["code"] == "WARNINGS_NOT_ACKNOWLEDGED"
    done = prod.ok("POST", f"/reviews/{warned['id']}/approve", "approver", decide_body("approver", 2, acknowledge_warnings=True, revision=REVISION))
    assert done["new_version"] == 2

    intel = prod.ok("GET", f"/reviews/{warned['id']}/intelligence", "viewer")
    assert intel and prod.ok("GET", f"/products/{pid}/trend", "viewer") is not None
    assert prod.ok("GET", f"/products/{pid}/audit-check", "auditor")["ok"] is True


def test_the_ai_proposal_lifecycle(prod):
    pid = prod.ok("POST", "/products", "approver", {"name": "Proposals", "approved_by": ACTORS["approver"], "decision": _decision()})["product_id"]
    evidence = prod.ok("POST", f"/products/{pid}/evidence", "analyst", copy.deepcopy(EVIDENCE))["evidence_id"]
    assert prod.call("POST", f"/evidence/{evidence}/analyze", "viewer").status_code == 403
    analysis = prod.ok("POST", f"/evidence/{evidence}/analyze", "analyst")["id"]
    assert prod.call("POST", f"/analyses/{analysis}/propose", "viewer").status_code == 403           # calling Claude costs money: not for viewers
    proposal = prod.ok("POST", f"/analyses/{analysis}/propose", "analyst")["id"]
    assert prod.ok("POST", f"/proposals/{proposal}/approve", "approver", decide_body("approver", 2))["new_version"] == 2
    assert prod.ok("GET", f"/products/{pid}/audit-check", "auditor")["ok"] is True


def test_every_denial_along_the_way_is_in_the_security_log_and_nothing_else_is(prod):
    pid = prod.ok("POST", "/products", "approver", {"name": "Denials", "approved_by": ACTORS["approver"], "decision": _decision()})["product_id"]
    draft = prod.ok("POST", f"/products/{pid}/drafts", "analyst", _draft(ACTORS["analyst"]))["id"]
    before = len(prod.ok("GET", "/security-events", "auditor", limit=500)["events"])
    prod.client.get("/products")                                                                   # no key
    prod.call("POST", f"/drafts/{draft}/approve", "analyst", decide_body("analyst", 2))             # wrong role
    prod.call("POST", f"/drafts/{draft}/approve", "approver", decide_body("approver", 7))          # wrong phrase
    prod.client.post("/products", headers={"Authorization": f"Bearer {prod.keys['approver']}"}, json={})   # no Idempotency-Key
    events = prod.ok("GET", "/security-events", "auditor", limit=500)["events"]
    new = events[: len(events) - before]
    assert [e["error_code"] for e in reversed(new)] == ["AUTH_REQUIRED", "FORBIDDEN", "INVALID_APPROVAL", "IDEMPOTENCY_KEY_REQUIRED"]
    assert all(e["request_id"].startswith("req_") for e in new)


def test_a_retried_approval_after_a_network_failure_is_safe(prod):
    pid = prod.ok("POST", "/products", "approver", {"name": "Retry", "approved_by": ACTORS["approver"], "decision": _decision()})["product_id"]
    draft = prod.ok("POST", f"/products/{pid}/drafts", "analyst", _draft(ACTORS["analyst"]))["id"]
    headers = {"Authorization": f"Bearer {prod.keys['approver']}", "Idempotency-Key": "retry-after-timeout-1"}
    body = decide_body("approver", 2)
    first = prod.client.post(f"/drafts/{draft}/approve", json=body, headers=headers)
    second = prod.client.post(f"/drafts/{draft}/approve", json=body, headers=headers)             # the client never saw the first answer
    third = prod.client.post(f"/drafts/{draft}/approve", json=body, headers=headers)
    assert first.status_code == second.status_code == third.status_code == 200 and second.content == first.content
    versions = prod.ok("GET", f"/products/{pid}/decisions", "viewer")["versions"]
    assert [v["version"] for v in versions] == [1, 2]                                              # one approval, not three


def test_the_default_rate_limits_are_on_in_production_settings(prod):
    s = prod.settings
    assert (s.rate_limit_per_minute, s.rate_limit_writes_per_minute, s.auth_fail_limit_per_minute) == (120, 30, 10)
    codes = [prod.client.get("/products", headers={"Authorization": "Bearer hpk_" + "q" * 43}).status_code for _ in range(12)]
    assert codes[:10] == [401] * 10 and set(codes[10:]) == {429}                                   # a guesser is stopped after 10 tries
    assert prod.call("GET", "/products", "viewer").status_code == 200                              # a real key is not


def test_secrets_never_appear_in_any_response_or_stored_record(prod):
    pid = prod.ok("POST", "/products", "approver", {"name": "Leaks", "approved_by": ACTORS["approver"], "decision": _decision()})["product_id"]
    prod.client.get("/products", headers={"Authorization": "Bearer " + prod.keys["viewer"] + "x"})
    seen = json.dumps(prod.ok("GET", "/security-events", "auditor", limit=500)) + json.dumps(prod.ok("GET", f"/products/{pid}/audit-log", "auditor"))
    seen += json.dumps([dict(r) for r in prod.app.state.ops._db().execute("SELECT * FROM idempotency_keys")], default=str)
    for key in prod.keys.values():
        assert key not in seen and hash_key(key) not in seen


def test_an_unauthenticated_world_sees_only_health(prod):
    probes = ["/products", "/products/1/decision", "/security-events", "/me", "/docs", "/openapi.json", "/nothing"]
    assert [prod.client.get(p).status_code for p in probes] == [401, 401, 401, 401, 401, 401, 401]
    assert prod.client.get("/health").json() == {"ok": True}


# ---------- fixtures for bodies ----------
def _decision():
    from conftest import DECISION
    return copy.deepcopy(DECISION)


def _draft(author):
    from test_evidence_validation import DRAFT
    return {**copy.deepcopy(DRAFT), "author": author}


def _evidence(**over):
    from test_evidence_validation import GOOD
    return {**copy.deepcopy(GOOD), **over}


def _review(**over):
    return {**copy.deepcopy(EVIDENCE), "submitted_by": ACTORS["analyst"], **over}
