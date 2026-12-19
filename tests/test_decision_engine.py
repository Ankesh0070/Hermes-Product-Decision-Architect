"""Decision engine: creating, reading, versioning and approving product decisions."""
import copy
import sqlite3

import pytest
from fastapi.testclient import TestClient

from app import decision_engine as engine
from app import service
from app.api import app, get_conn
from app.db import verify_chain
from conftest import BASELINE, DECISION, run_pipeline

REVISED = dict(
    BASELINE,
    verdict="REVISED",
    decision_text="Discount 10% par rakho, sirf annual plan par.",
    rationale="Q4 mein conversion gira, discount kam karke dekhte hain.",
    baseline_numerator=90,
    baseline_denominator=1000,
    window_start="2026-11-01",
    window_end="2026-11-30",
    criteria={"operator": ">=", "threshold": 0.10},
)


def draft(**over):
    d = copy.deepcopy(REVISED)
    d.update(over)
    return d


def versions(conn, pid):
    return conn.execute("SELECT COUNT(*) FROM decision_versions WHERE product_id=?", (pid,)).fetchone()[0]


# ======================= CREATE =======================
def test_create_draft_is_pending_and_changes_nothing(conn, product):
    d = engine.create_draft(conn, product, "Asha", draft())
    assert d["status"] == "PENDING" and d["base_version"] == 1 and d["author"] == "Asha"
    assert d["criteria"] == {"operator": ">=", "threshold": 0.10}
    assert versions(conn, product) == 1                      # nothing approved yet
    assert engine.get_decision(conn, product)["version"] == 1


def test_create_draft_unknown_product(conn):
    with pytest.raises(service.NotFound):
        engine.create_draft(conn, 999, "Asha", draft())


@pytest.mark.parametrize("over", [
    {"verdict": "MAYBE"},
    {"decision_text": "  "},
    {"rationale": ""},
    {"cohort": ""},
    {"window_start": "2026-12-01", "window_end": "2026-11-01"},
    {"window_start": "junk"},
    {"baseline_denominator": 0},
    {"baseline_numerator": 2000},
    {"baseline_numerator": -1},
    {"criteria": {"operator": "=>", "threshold": 0.1}},
    {"criteria": {"operator": ">=", "threshold": "high"}},
])
def test_create_draft_validation(conn, product, over):
    with pytest.raises(service.InvalidApproval):
        engine.create_draft(conn, product, "Asha", draft(**over))
    assert engine.list_drafts(conn, product) == []


def test_create_draft_needs_author(conn, product):
    with pytest.raises(service.InvalidApproval):
        engine.create_draft(conn, product, "  ", draft())


# ======================= READ =======================
def test_list_and_get_product(conn, product):
    engine.create_draft(conn, product, "Asha", draft())
    _, _, _ = run_pipeline(conn, product)          # leaves one PENDING AI proposal
    assert engine.list_products(conn) == [{
        "product_id": product, "name": "Pricing", "created_at": engine.list_products(conn)[0]["created_at"],
        "latest_version": 1, "latest_verdict": "GO"}]
    p = engine.get_product(conn, product)
    assert p["versions"] == 1 and p["pending_drafts"] == 1 and p["pending_proposals"] == 1
    assert p["current"]["baseline_rate"] == pytest.approx(0.15)
    assert p["chain"]["ok"] is True


def test_get_product_missing(conn):
    with pytest.raises(service.NotFound):
        engine.get_product(conn, 5)


def test_get_decision_latest_and_specific(conn, product):
    d = engine.create_draft(conn, product, "Asha", draft())
    engine.approve_draft(conn, d["id"], "Boss", "APPROVE v2")
    assert engine.get_decision(conn, product)["version"] == 2
    v1 = engine.get_decision(conn, product, 1)
    assert v1["verdict"] == "GO" and v1["criteria"] == {"operator": ">=", "threshold": 0.12}
    assert v1["evidence_ids"] == [] and v1["origin"] == "BOOTSTRAP"


def test_get_decision_missing_version(conn, product):
    with pytest.raises(service.NotFound):
        engine.get_decision(conn, product, 7)
    with pytest.raises(service.NotFound):
        engine.get_decision(conn, 99)


def test_origin_distinguishes_bootstrap_draft_and_ai(conn, product):
    d = engine.create_draft(conn, product, "Asha", draft())
    engine.approve_draft(conn, d["id"], "Boss", "APPROVE v2")
    _, _, p = run_pipeline(conn, product, evidence=dict(
        BASELINE, window_start="2026-12-01", window_end="2026-12-30", numerator=40, denominator=1000,
        source="dashboard"), action="REVERSE")
    service.approve(conn, p["id"], "Boss", "APPROVE v3")
    assert [engine.get_decision(conn, product, v)["origin"] for v in (1, 2, 3)] == \
        ["BOOTSTRAP", "HUMAN_DRAFT", "AI_PROPOSAL"]


# ======================= VERSIONING =======================
def test_approved_draft_becomes_next_immutable_version(conn, product):
    d = engine.create_draft(conn, product, "Asha", draft())
    out = engine.approve_draft(conn, d["id"], "Boss", "APPROVE v2")
    assert out == {"product_id": product, "new_version": 2}
    v1, v2 = service.history(conn, product)
    assert v1["decision_text"] == DECISION["decision_text"]               # v1 untouched
    assert v2["version"] == 2 and v2["verdict"] == "REVISED" and v2["approved_by"] == "Boss"
    assert v2["decision_text"] == REVISED["decision_text"]
    assert v2["prev_hash"] == v1["content_hash"]
    assert v2["analysis_id"] is None and v2["proposal_id"] is None
    assert verify_chain(conn, product) == {"ok": True, "broken_at_version": None, "versions": 2}
    done = engine.get_draft(conn, d["id"])
    assert done["status"] == "APPROVED" and done["approved_version"] == 2 and done["decided_by"] == "Boss"


def test_evidence_ids_carry_forward(conn, product):
    _, _, p = run_pipeline(conn, product)
    service.approve(conn, p["id"], "Boss", "APPROVE v2")
    d = engine.create_draft(conn, product, "Asha", draft(window_start="2026-12-01", window_end="2026-12-30"))
    engine.approve_draft(conn, d["id"], "Boss", "APPROVE v3")
    assert engine.get_decision(conn, product, 3)["evidence_ids"] == engine.get_decision(conn, product, 2)["evidence_ids"] != []


def test_three_versions_chain(conn, product):
    for n in (2, 3, 4):
        d = engine.create_draft(conn, product, "Asha", draft(decision_text=f"revision {n}"))
        engine.approve_draft(conn, d["id"], "Boss", f"APPROVE v{n}")
    assert [v["version"] for v in service.history(conn, product)] == [1, 2, 3, 4]
    assert verify_chain(conn, product)["ok"]


def test_diff_versions(conn, product):
    d = engine.create_draft(conn, product, "Asha", draft())
    engine.approve_draft(conn, d["id"], "Boss", "APPROVE v2")
    r = engine.diff_versions(conn, product, 1, 2)
    assert {"verdict", "decision_text", "baseline_numerator", "window_start", "window_end", "criteria"} <= set(r["changed_fields"])
    assert r["changes"]["verdict"] == {"from": "GO", "to": "REVISED"}
    assert "cohort" not in r["changes"] and "metric_name" not in r["changes"]
    assert engine.diff_versions(conn, product, 2, 2)["changed_fields"] == []


def test_diff_missing_version(conn, product):
    with pytest.raises(service.NotFound):
        engine.diff_versions(conn, product, 1, 9)


# ======================= APPROVE / REJECT =======================
@pytest.mark.parametrize("confirm", ["", "yes", "approve v2", "APPROVE v3", "APPROVE"])
def test_wrong_confirm_never_writes(conn, product, confirm):
    d = engine.create_draft(conn, product, "Asha", draft())
    with pytest.raises(service.InvalidApproval):
        engine.approve_draft(conn, d["id"], "Boss", confirm)
    assert versions(conn, product) == 1 and engine.get_draft(conn, d["id"])["status"] == "PENDING"


def test_approver_required(conn, product):
    d = engine.create_draft(conn, product, "Asha", draft())
    with pytest.raises(service.InvalidApproval):
        engine.approve_draft(conn, d["id"], " ", "APPROVE v2")
    assert versions(conn, product) == 1


def test_double_approve_conflicts(conn, product):
    d = engine.create_draft(conn, product, "Asha", draft())
    engine.approve_draft(conn, d["id"], "Boss", "APPROVE v2")
    with pytest.raises(service.Conflict):
        engine.approve_draft(conn, d["id"], "Boss", "APPROVE v3")
    assert versions(conn, product) == 2


def test_stale_draft_conflicts(conn, product):
    d1 = engine.create_draft(conn, product, "Asha", draft(decision_text="A"))
    d2 = engine.create_draft(conn, product, "Ravi", draft(decision_text="B"))
    engine.approve_draft(conn, d1["id"], "Boss", "APPROVE v2")
    with pytest.raises(service.Conflict):
        engine.approve_draft(conn, d2["id"], "Boss", "APPROVE v3")
    assert engine.get_decision(conn, product)["decision_text"] == "A"


def test_ai_proposal_approval_makes_human_draft_stale(conn, product):
    d = engine.create_draft(conn, product, "Asha", draft())
    _, _, p = run_pipeline(conn, product)
    service.approve(conn, p["id"], "Boss", "APPROVE v2")
    with pytest.raises(service.Conflict):
        engine.approve_draft(conn, d["id"], "Boss", "APPROVE v3")


def test_reject_keeps_decision_and_blocks_later_approve(conn, product):
    d = engine.create_draft(conn, product, "Asha", draft())
    r = engine.reject_draft(conn, d["id"], "Boss")
    assert r["status"] == "REJECTED" and versions(conn, product) == 1
    with pytest.raises(service.Conflict):
        engine.approve_draft(conn, d["id"], "Boss", "APPROVE v2")
    with pytest.raises(service.Conflict):
        engine.reject_draft(conn, d["id"], "Boss")


def test_list_drafts_filter(conn, product):
    a = engine.create_draft(conn, product, "Asha", draft())
    engine.create_draft(conn, product, "Ravi", draft())
    engine.reject_draft(conn, a["id"], "Boss")
    assert len(engine.list_drafts(conn, product)) == 2
    assert [d["id"] for d in engine.list_drafts(conn, product, "REJECTED")] == [a["id"]]
    assert len(engine.list_drafts(conn, product, "PENDING")) == 1


# ======================= DB-LEVEL FREEZE =======================
def test_draft_content_frozen_and_status_moves_once(conn, product):
    d = engine.create_draft(conn, product, "Asha", draft())
    for sql in ("UPDATE decision_drafts SET decision_text='hacked' WHERE id=?",
                "UPDATE decision_drafts SET verdict='GO' WHERE id=?",
                "UPDATE decision_drafts SET baseline_numerator=1 WHERE id=?",
                "UPDATE decision_drafts SET status='PENDING' WHERE id=?",
                "UPDATE decision_drafts SET author='Mallory' WHERE id=?"):
        with pytest.raises(sqlite3.DatabaseError):
            conn.execute(sql, (d["id"],))
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("DELETE FROM decision_drafts")
    engine.reject_draft(conn, d["id"], "Boss")
    with pytest.raises(sqlite3.DatabaseError):
        conn.execute("UPDATE decision_drafts SET status='APPROVED' WHERE id=?", (d["id"],))


# ======================= HTTP =======================
@pytest.fixture
def client(conn):
    app.dependency_overrides[get_conn] = lambda: conn
    yield TestClient(app)
    app.dependency_overrides.clear()


def test_http_create_read_version_approve(client):
    body = {"name": "Pricing", "approved_by": "Boss", "decision": {**DECISION}}
    pid = client.post("/products", json=body).json()["product_id"]

    assert [p["name"] for p in client.get("/products").json()["products"]] == ["Pricing"]
    assert client.get(f"/products/{pid}/decision").json()["version"] == 1

    dr = client.post(f"/products/{pid}/drafts", json={**REVISED, "author": "Asha"}).json()
    assert dr["status"] == "PENDING"
    assert client.get(f"/products/{pid}/drafts?status=PENDING").json()["drafts"][0]["id"] == dr["id"]
    assert client.get(f"/drafts/{dr['id']}").json()["author"] == "Asha"
    assert client.get(f"/products/{pid}/decision").json()["version"] == 1       # still v1

    r = client.post(f"/drafts/{dr['id']}/approve", json={"approver": "Boss", "confirm": "ok"})
    assert r.status_code == 422
    r = client.post(f"/drafts/{dr['id']}/approve", json={"approver": "Boss", "confirm": "APPROVE v2"})
    assert r.status_code == 200 and r.json()["new_version"] == 2
    assert client.post(f"/drafts/{dr['id']}/approve", json={"approver": "Boss", "confirm": "APPROVE v3"}).status_code == 409

    cur = client.get(f"/products/{pid}/decision").json()
    assert cur["version"] == 2 and cur["origin"] == "HUMAN_DRAFT"
    assert client.get(f"/products/{pid}/decisions/1").json()["verdict"] == "GO"
    d = client.get(f"/products/{pid}/diff", params={"from_version": 1, "to_version": 2}).json()
    assert "verdict" in d["changed_fields"]
    assert client.get(f"/products/{pid}").json()["chain"]["ok"] is True


def test_http_errors(client):
    assert client.get("/products/9").status_code == 404
    assert client.get("/products/9/decisions/1").status_code == 404
    assert client.get("/drafts/9").status_code == 404
    assert client.post("/products/9/drafts", json={**REVISED, "author": "Asha"}).status_code == 404
    assert client.post("/drafts/9/reject", json={"reviewer": "Boss"}).status_code == 404
    bad = {**REVISED, "author": "Asha", "baseline_denominator": 0}
    assert client.post("/products/1/drafts", json=bad).status_code == 422
