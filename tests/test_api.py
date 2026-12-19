import copy

import pytest
from fastapi.testclient import TestClient

from app.api import app, get_conn, get_proposer
from conftest import DECISION, EVIDENCE, fake_proposer


@pytest.fixture
def client(conn):
    app.dependency_overrides[get_conn] = lambda: conn
    app.dependency_overrides[get_proposer] = lambda: fake_proposer(action="REVERSE")
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_full_flow_over_http(client):
    body = {"name": "Pricing", "approved_by": "Reviewer", "decision": {
        **{k: v for k, v in DECISION.items()}, "verdict": "GO"}}
    pid = client.post("/products", json=body).json()["product_id"]

    ev = client.post(f"/products/{pid}/evidence", json=EVIDENCE).json()["evidence_id"]
    an = client.post(f"/evidence/{ev}/analyze").json()
    assert an["comparability"] == "COMPARABLE"

    pr = client.post(f"/analyses/{an['id']}/propose").json()
    assert pr["status"] == "PENDING" and pr["action"] == "REVERSE"
    assert len(client.get(f"/products/{pid}/decisions").json()["versions"]) == 1   # nothing written yet

    r = client.post(f"/proposals/{pr['id']}/approve", json={"approver": "Reviewer", "confirm": "yes"})
    assert r.status_code == 422
    r = client.post(f"/proposals/{pr['id']}/approve", json={"approver": "Reviewer", "confirm": "APPROVE v2"})
    assert r.status_code == 200 and r.json()["new_version"] == 2
    r = client.post(f"/proposals/{pr['id']}/approve", json={"approver": "Reviewer", "confirm": "APPROVE v3"})
    assert r.status_code == 409

    h = client.get(f"/products/{pid}/decisions").json()
    assert len(h["versions"]) == 2 and h["chain"]["ok"] is True


def test_not_found_and_validation_errors(client):
    assert client.post("/evidence/999/analyze").status_code == 404
    assert client.post("/products/999/evidence", json=EVIDENCE).status_code == 404
    bad = copy.deepcopy(EVIDENCE)
    bad["denominator"] = 0
    assert client.post("/products/1/evidence", json=bad).status_code == 422
