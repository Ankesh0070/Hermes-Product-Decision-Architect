"""Shared builders for the hardening tests.

Every test gets its own app from create_app(Settings(...)) with auth enforced and a fresh in-memory database,
so nothing depends on the environment or on other tests. API keys are generated at run time: no key literal
(or digest of one) is ever committed.
"""
import copy
import json
from typing import Optional

from fastapi.testclient import TestClient

from app.api import create_app, get_conn, get_proposer
from app.db import connect
from app.hardening.auth import generate_key, hash_key
from app.hardening.settings import Settings
from conftest import DECISION, EVIDENCE, fake_proposer
from test_evidence_validation import DRAFT, GOOD

ROLES = ("viewer", "analyst", "approver", "auditor", "admin")
ACTORS = {r: f"{r.title()} One" for r in ROLES}
WARN_EV = {"window_start": "2026-11-10"}               # partial window overlap -> WARNING
BLOCK_EV = {"cohort": "enterprise accounts"}           # cohort mismatch -> BLOCKED
REVISION = dict(verdict="REVERSED", decision_text="Rollout roko aur pricing dobara dekho.",
                rationale="Conversion 15% se 9% gira, criterion fail.")


class Env:
    """One secure app + client + database, with a key for every role."""

    def __init__(self, rate_limiter=None, raise_server_exceptions=True, extra_keys=(), **overrides):
        self.keys = {role: generate_key() for role in ROLES}
        entries = [{"id": f"{role}-1", "actor": ACTORS[role], "role": role, "sha256": hash_key(key)}
                   for role, key in self.keys.items()] + list(extra_keys)
        settings = dict(env="test", auth_mode="enforced", api_keys_json=json.dumps(entries), ops_db_path=":memory:",
                        rate_limit_per_minute=0, rate_limit_writes_per_minute=0, auth_fail_limit_per_minute=0, probe_limit_per_minute=0)
        settings.update(overrides)
        self.settings = Settings(**settings)
        self.app = create_app(self.settings, rate_limiter=rate_limiter)
        self.conn = connect(":memory:")
        self.app.dependency_overrides[get_conn] = lambda: self.conn
        self.app.dependency_overrides[get_proposer] = lambda: fake_proposer(action="REVERSE")
        self.client = TestClient(self.app, raise_server_exceptions=raise_server_exceptions)
        self.ops = self.app.state.ops

    # ---- requests ----
    def headers(self, role: Optional[str], **extra) -> dict:
        h = {"Authorization": f"Bearer {self.keys[role]}"} if role else {}
        h.update(extra)
        return h

    def request(self, method: str, path: str, role: Optional[str] = None, headers: Optional[dict] = None, **kw):
        return self.client.request(method, path, headers=self.headers(role, **(headers or {})), **kw)

    def get(self, path, role=None, **kw):
        return self.request("GET", path, role, **kw)

    def post(self, path, role=None, **kw):
        return self.request("POST", path, role, **kw)

    # ---- security events, oldest first ----
    def events(self, **params) -> list:
        r = self.get("/security-events", "auditor", params={"limit": 500, **params})
        assert r.status_code == 200, r.text
        return list(reversed(r.json()["events"]))

    # ---- domain helpers (each acts as the role that is allowed to) ----
    def product_body(self, name="Pricing", approved_by=None):
        return {"name": name, "approved_by": approved_by or ACTORS["approver"], "decision": copy.deepcopy(DECISION)}

    def make_product(self, name="Pricing") -> int:
        r = self.post("/products", "approver", json=self.product_body(name))
        assert r.status_code == 200, r.text
        return r.json()["product_id"]

    def draft_body(self, **over):
        return {**copy.deepcopy(DRAFT), "author": ACTORS["analyst"], **over}

    def make_draft(self, product_id: int) -> int:
        r = self.post(f"/products/{product_id}/drafts", "analyst", json=self.draft_body())
        assert r.status_code == 200, r.text
        return r.json()["id"]

    def add_draft_evidence(self, draft_id: int, **over) -> dict:
        r = self.post(f"/drafts/{draft_id}/evidence", "analyst", json={**copy.deepcopy(GOOD), **over})
        assert r.status_code == 201, r.text
        return r.json()

    def review_body(self, **over):
        return {**copy.deepcopy(EVIDENCE), "submitted_by": ACTORS["analyst"], **over}

    def approve_body(self, version: int, **extra):
        return {"approver": ACTORS["approver"], "confirm": f"APPROVE v{version}", **extra}
