"""The read-only endpoints behind the operator console: overview, decision list, review queue, backup status.

Each is checked against data the test built through the real API, so the numbers are compared with what happened and
not with what the code says. Paging is checked for the properties that matter: no row twice, no row missed, a page
never bigger than asked, and the same answer while new rows are being added.
"""
import copy
import json
from datetime import datetime, timezone

import pytest

from app import console
from app.operations.backup import backup_status, create_backup
from conftest import EVIDENCE
from hardening_support import ACTORS, BLOCK_EV, WARN_EV
from ops_support import OpsEnv, tamper_with_history

VALID_EV = {"window_start": "2026-12-01", "window_end": "2026-12-30"}   # after the v2 baseline, no overlap: VALID


@pytest.fixture
def env(tmp_path):
    e = OpsEnv(tmp_path)
    yield e
    e.conn.close()
    e.ops.close()


def ok(response):
    assert response.status_code == 200, response.text
    return response.json()


def open_review(env, pid, **evidence):
    r = env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body(**evidence))
    assert r.status_code == 201, r.text
    return r.json()


def make_proposal(env, pid, **evidence_override):
    """AI flow: evidence -> analysis -> proposal (the proposer is the suite's fake Claude)."""
    body = {**copy.deepcopy(EVIDENCE), **evidence_override}
    evidence = ok(env.post(f"/products/{pid}/evidence", "analyst", json=body))["evidence_id"]
    analysis = ok(env.post(f"/evidence/{evidence}/analyze", "analyst"))["id"]
    return ok(env.post(f"/analyses/{analysis}/propose", "analyst"))["id"]


def reject(env, review_id, reason="Evidence ka source weak hai."):
    r = env.post(f"/reviews/{review_id}/reject", "approver", json={"reviewer": ACTORS["approver"], "reason": reason})
    assert r.status_code == 200, r.text
    return r.json()


def walk(env, path, role="viewer", **params):
    """Follow next_cursor to the end; returns the pages."""
    pages, cursor = [], None
    while True:
        query = dict(params, **({"cursor": cursor} if cursor else {}))
        page = ok(env.get(path, role, params=query))
        pages.append(page)
        cursor = page["next_cursor"]
        if not page["has_more"]:
            return pages
        assert cursor is not None


# ============================== overview ==============================
def test_overview_of_an_empty_database_is_all_zeros(env):
    o = ok(env.get("/console/overview", "viewer"))
    assert o["totals"] == {"products": 0, "decision_versions": 0}
    assert o["pending"] == {"reviews": 0, "drafts": 0, "proposals": 0, "total": 0}
    assert o["evidence"]["total"] == 0 and (o["evidence"]["VALID"], o["evidence"]["WARNING"], o["evidence"]["BLOCKED"]) == (0, 0, 0)
    assert o["decisions"]["approved"] == 0 and o["decisions"]["rejected"] == 0
    assert o["confidence"]["scored"] == 0 and o["confidence"]["average_score"] is None
    assert set(o["confidence"]["labels"]) == {"HIGH", "MEDIUM", "LOW", "NONE"}


def test_overview_numbers_match_what_was_built(env):
    pid = env.make_product()
    env.approve_next(pid)                                   # a draft + VALID draft evidence + approval -> v2
    pending_draft = env.make_draft(pid)
    env.add_draft_evidence(pending_draft, **WARN_EV)        # WARNING draft evidence on a PENDING draft
    warn, block = open_review(env, pid, **WARN_EV), open_review(env, pid, **BLOCK_EV)
    valid = open_review(env, pid, **VALID_EV)
    reject(env, block["id"])
    o = ok(env.get("/console/overview", "viewer"))
    assert o["totals"] == {"products": 1, "decision_versions": 2}
    assert o["pending"] == {"reviews": 2, "drafts": 1, "proposals": 0, "total": 3}
    assert o["decisions"]["by_kind"]["reviews"] == {"PENDING": 2, "APPROVED": 0, "REJECTED": 1}
    assert o["decisions"]["by_kind"]["drafts"] == {"PENDING": 1, "APPROVED": 1, "REJECTED": 0}
    assert (o["decisions"]["approved"], o["decisions"]["rejected"]) == (1, 1)
    by_source = o["evidence"]["by_source"]
    assert by_source["draft_evidence"] == {"VALID": 1, "WARNING": 1, "BLOCKED": 0}
    reviews = by_source["reviews"]
    assert reviews == {"VALID": 1, "WARNING": 1, "BLOCKED": 1}
    assert o["evidence"]["total"] == sum(o["evidence"][s] for s in ("VALID", "WARNING", "BLOCKED")) == 5
    assert (o["evidence"]["VALID"], o["evidence"]["WARNING"], o["evidence"]["BLOCKED"]) == (2, 2, 1)
    assert warn["validation_status"] == "WARNING" and valid["id"] > block["id"]


def test_overview_counts_a_proposal_decision(env):
    pid = env.make_product()
    proposal = make_proposal(env, pid)
    assert ok(env.get("/console/overview", "viewer"))["pending"]["proposals"] == 1
    ok(env.post(f"/proposals/{proposal}/reject", "approver", json={"reviewer": ACTORS["approver"]}))
    o = ok(env.get("/console/overview", "viewer"))
    assert o["pending"]["proposals"] == 0 and o["decisions"]["by_kind"]["proposals"]["REJECTED"] == 1


def test_overview_confidence_summary_uses_the_frozen_scores(env):
    pid = env.make_product()
    scored = open_review(env, pid, **WARN_EV)
    open_review(env, pid, **BLOCK_EV)                       # BLOCKED evidence is unassessed: label NONE, not averaged
    c = ok(env.get("/console/overview", "viewer"))["confidence"]
    frozen = ok(env.get(f"/reviews/{scored['id']}/intelligence", "viewer"))["confidence"]
    assert c["reviews_considered"] == 2 and c["scored"] == 1
    assert c["labels"][frozen["label"]] == 1 and c["labels"]["NONE"] == 1
    assert c["average_score"] == round(frozen["score"], 1) and c["lowest_score"] == frozen["score"]


def test_overview_tolerates_a_review_from_before_the_intelligence_layer(env):
    pid = env.make_product()
    env.conn.execute(
        "INSERT INTO decision_reviews (product_id, base_version, submitted_by, source, metric_name, definition, "
        "numerator_def, denominator_def, cohort, window_start, window_end, numerator, denominator, validation_status, "
        "issues_json, result_json, created_at) VALUES (?, 1, 'Old Analyst', 's', 'm', 'd', 'n', 'x', 'c', "
        "'2026-01-01', '2026-01-31', 1, 10, 'VALID', '[]', ?, '2026-02-01T00:00:00+00:00')",
        (pid, json.dumps({"gate": "ALLOW", "recommendation": "NO_CHANGE", "summary": "old"})))
    env.conn.commit()
    c = ok(env.get("/console/overview", "viewer"))["confidence"]
    assert c["without_intelligence"] == 1 and c["scored"] == 0
    row = ok(env.get("/reviews", "viewer"))["reviews"][0]
    assert row["confidence"] is None and row["severity"] is None and row["gate"] == "ALLOW"


def test_overview_confidence_reads_a_bounded_number_of_reviews(env, monkeypatch):
    pid = env.make_product()
    for _ in range(4):
        open_review(env, pid, **WARN_EV)
    monkeypatch.setattr(console, "CONFIDENCE_BASIS", 3)
    assert ok(env.get("/console/overview", "viewer"))["confidence"]["reviews_considered"] == 3


# ============================== decision list ==============================
@pytest.fixture
def decisions(env):
    """Two products: Pricing (v1, v2, v3) and Onboarding (v1)."""
    a = env.make_product("Pricing")
    env.approve_next(a)
    env.approve_next(a)
    b = env.make_product("Onboarding")
    return env, a, b


def test_decision_list_returns_newest_first_with_the_fields_a_console_needs(decisions):
    env, a, b = decisions
    page = ok(env.get("/decisions", "viewer"))
    assert [(d["product_name"], d["version"]) for d in page["decisions"]] == [
        ("Onboarding", 1), ("Pricing", 3), ("Pricing", 2), ("Pricing", 1)]
    top = page["decisions"][1]
    assert top["is_latest"] is True and top["origin"] == "HUMAN_DRAFT" and len(top["content_hash"]) == 64
    assert page["decisions"][2]["is_latest"] is False
    assert top["baseline_rate"] == top["baseline_numerator"] / top["baseline_denominator"]
    assert page["count"] == 4 and page["has_more"] is False and page["next_cursor"] is None


def test_origin_in_the_list_agrees_with_the_decision_detail(decisions):
    env, a, b = decisions
    for item in ok(env.get("/decisions", "viewer"))["decisions"]:
        detail = ok(env.get(f"/products/{item['product_id']}/decisions/{item['version']}", "viewer"))
        assert item["origin"] == detail["origin"]
        assert item["content_hash"] == detail["content_hash"]


def test_decision_list_origin_covers_review_and_proposal_versions(env):
    pid = env.make_product()
    ok(env.post(f"/proposals/{make_proposal(env, pid)}/approve", "approver", json=env.approve_body(2)))        # v2
    review = open_review(env, pid, **VALID_EV)                                                                 # v3
    assert review["gate"] == "ALLOW"
    ok(env.post(f"/reviews/{review['id']}/approve", "approver", json=env.approve_body(3)))
    origins = {d["version"]: d["origin"] for d in ok(env.get("/decisions", "viewer"))["decisions"]}
    assert origins == {1: "BOOTSTRAP", 2: "AI_PROPOSAL", 3: "REVIEW"}


def test_paging_visits_every_row_once_and_never_exceeds_the_limit(decisions):
    env, a, b = decisions
    pages = walk(env, "/decisions", limit=3)
    assert [p["count"] for p in pages] == [3, 1] and all(p["count"] <= 3 for p in pages)
    ids = [d["id"] for p in pages for d in p["decisions"]]
    assert ids == sorted(set(ids), reverse=True) and len(ids) == 4
    ascending = [d["id"] for p in walk(env, "/decisions", limit=2, order="asc") for d in p["decisions"]]
    assert ascending == sorted(ascending) and set(ascending) == set(ids)


def test_a_page_in_progress_is_not_disturbed_by_new_rows(decisions):
    env, a, b = decisions
    first = ok(env.get("/decisions", "viewer", params={"limit": 2}))
    env.approve_next(a)                                     # a new, newer version appears between the two requests
    second = ok(env.get("/decisions", "viewer", params={"limit": 2, "cursor": first["next_cursor"]}))
    seen = [d["id"] for d in first["decisions"] + second["decisions"]]
    assert len(seen) == len(set(seen)) == 4 and max(d["id"] for d in second["decisions"]) < min(d["id"] for d in first["decisions"])


@pytest.mark.parametrize("limit, status", [(0, 422), (-1, 422), (console.MAX_PAGE + 1, 422), (console.MAX_PAGE, 200), (1, 200)])
def test_page_size_is_bounded(decisions, limit, status):
    env, a, b = decisions
    assert env.get("/decisions", "viewer", params={"limit": limit}).status_code == status
    assert env.get("/reviews", "viewer", params={"limit": limit}).status_code == status


def test_decision_filters(decisions):
    env, a, b = decisions

    def ids(**params):
        return [(d["product_name"], d["version"]) for d in ok(env.get("/decisions", "viewer", params=params))["decisions"]]
    assert ids(product_id=b) == [("Onboarding", 1)]
    assert ids(verdict="GO") == [("Onboarding", 1), ("Pricing", 1)]
    assert ids(verdict="REVISED") == [("Pricing", 3), ("Pricing", 2)] or ids(verdict="REVISED") == [("Pricing", 2)]
    assert ids(approved_by=ACTORS["approver"], latest_only="true") == [("Onboarding", 1), ("Pricing", 3)]
    assert ids(approved_by="Somebody Else") == []
    assert ids(q="onboard") == [("Onboarding", 1)]                      # product name, case-insensitive
    assert ids(q="signup_to_paid") != []                                 # metric name
    assert ids(q="rollout") == [("Onboarding", 1), ("Pricing", 1)]       # decision text
    assert ids(since="2999-01-01") == [] and ids(until="2000-01-01") == []
    assert len(ids(since="2000-01-01", until="2999-01-01")) == 4
    echoed = ok(env.get("/decisions", "viewer", params={"verdict": "GO", "q": "x", "latest_only": "true"}))["filters"]
    assert echoed == {"verdict": "GO", "q": "x", "latest_only": True}


def test_text_search_treats_wildcards_as_plain_characters(decisions):
    env, a, b = decisions
    # none of these text fragments exists literally; each would match if %, _ or the escape character were special
    for fragment in ("Discount%par", "dis_ount", "\\", "%%", "' OR 1=1 --", "\"; DROP TABLE decision_versions; --"):
        assert ok(env.get("/decisions", "viewer", params={"q": fragment}))["decisions"] == [], fragment
    literal = ok(env.get("/decisions", "viewer", params={"q": "10% par"}))["decisions"]       # a real % in the text
    assert {(d["product_name"], d["version"]) for d in literal} == {("Pricing", 2), ("Pricing", 3)}
    assert env.conn.execute("SELECT COUNT(*) FROM decision_versions").fetchone()[0] == 4


@pytest.mark.parametrize("params", [{"since": "not-a-date"}, {"until": "2026-13-45"}, {"verdict": "MAYBE"},
                                    {"product_id": 0}, {"order": "sideways"}, {"cursor": -5},
                                    {"since": "2026-12-02", "until": "2026-12-01"}])
def test_decision_filters_refuse_bad_values_with_the_standard_error(decisions, params):
    env, a, b = decisions
    r = env.get("/decisions", "viewer", params=params)
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR"


# ============================== review queue ==============================
def test_review_queue_rows_are_compact_and_carry_the_gate(env):
    pid = env.make_product()
    warn, block = open_review(env, pid, **WARN_EV), open_review(env, pid, **BLOCK_EV)
    page = ok(env.get("/reviews", "viewer", params={"status": "PENDING", "order": "asc"}))
    assert [r["id"] for r in page["reviews"]] == [warn["id"], block["id"]]
    w, b = page["reviews"]
    assert (w["gate"], w["recommendation"], w["validation_status"]) == ("NEEDS_ACKNOWLEDGEMENT", "REVISE_RECOMMENDED", "WARNING")
    assert (b["gate"], b["recommendation"], b["validation_status"]) == ("BLOCKED", "FIX_EVIDENCE", "BLOCKED")
    frozen = ok(env.get(f"/reviews/{warn['id']}/intelligence", "viewer"))
    assert w["confidence"] == {"score": frozen["confidence"]["score"], "label": frozen["confidence"]["label"]}
    assert w["severity"] == frozen["severity"]["level"]
    assert b["confidence"]["label"] == "NONE" and b["severity"] == "UNASSESSED"
    assert w["product_name"] == "Pricing" and w["issue_count"] == len(warn["issues"]) >= 1
    assert "result" not in w and "issues" not in w and "result_json" not in w         # the full review is GET /reviews/{id}
    assert page["counts"] == {"PENDING": 2, "APPROVED": 0, "REJECTED": 0}


def test_review_queue_filters_and_counts(env):
    pid = env.make_product()
    other = env.make_product("Onboarding")
    warn, block, valid = open_review(env, pid, **WARN_EV), open_review(env, pid, **BLOCK_EV), open_review(env, pid)
    assert valid["validation_status"] == "VALID"      # baseline is still v1 here, so the default evidence window is clean
    elsewhere = open_review(env, other, **WARN_EV)
    reject(env, block["id"])

    def ids(**params):
        return {r["id"] for r in ok(env.get("/reviews", "viewer", params=params))["reviews"]}
    assert ids(status="REJECTED") == {block["id"]}
    assert ids(status="PENDING") == {warn["id"], valid["id"], elsewhere["id"]}
    assert ids(validation_status="WARNING") == {warn["id"], elsewhere["id"]}
    assert ids(product_id=other) == {elsewhere["id"]}
    assert ids(status="PENDING", validation_status="WARNING", product_id=pid) == {warn["id"]}
    page = ok(env.get("/reviews", "viewer", params={"status": "REJECTED"}))
    assert page["reviews"][0]["decided_by"] == ACTORS["approver"] and page["reviews"][0]["decided_at"]
    assert page["counts"] == {"PENDING": 3, "APPROVED": 0, "REJECTED": 1}            # counts ignore the filters
    assert page["filters"] == {"status": "REJECTED"}


def test_review_queue_paging(env):
    pid = env.make_product()
    made = [open_review(env, pid, **WARN_EV)["id"] for _ in range(5)]
    pages = walk(env, "/reviews", limit=2, order="asc")
    assert [p["count"] for p in pages] == [2, 2, 1]
    assert [r["id"] for p in pages for r in p["reviews"]] == made


@pytest.mark.parametrize("params", [{"status": "DONE"}, {"validation_status": "FINE"}, {"product_id": 0}, {"order": "x"}])
def test_review_queue_refuses_bad_filters(env, params):
    assert env.get("/reviews", "viewer", params=params).status_code == 422


def test_console_reads_never_write(env):
    pid = env.make_product()
    open_review(env, pid, **WARN_EV)
    before = [env.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("decision_versions", "decision_reviews", "audit_log")]
    for path in ("/console/overview", "/decisions", "/reviews", "/operations/backups"):
        ok(env.get(path, "admin"))
    after = [env.conn.execute(f"SELECT COUNT(*) FROM {t}").fetchone()[0] for t in ("decision_versions", "decision_reviews", "audit_log")]
    assert before == after


# ============================== backup status ==============================
def test_backup_status_before_any_backup(env):
    status = ok(env.get("/operations/backups", "auditor"))
    assert status == {"directory_exists": False, "count": 0, "verified_count": 0, "newest_verified_at": None,
                      "newest_verified_age_seconds": None, "backups": []}


def test_backup_status_lists_verified_backups_by_name_only(env):
    env.make_product()
    created = create_backup(env.db_file, env.settings.backup_dir)
    status = ok(env.get("/operations/backups", "auditor"))
    assert status["directory_exists"] and status["count"] == 1 and status["verified_count"] == 1
    item = status["backups"][0]
    assert item["verified"] is True and item["name"].startswith("hermes-") and item["name"].endswith(".db")
    assert item["size_bytes"] > 0 and item["schema_version"] and item["counts"]["products"] == 1
    assert status["newest_verified_at"] == created["created_at"] and 0 <= status["newest_verified_age_seconds"] < 120
    text = json.dumps(status)
    assert env.settings.backup_dir not in text and str(env.tmp) not in text and "\\" not in text and "/" not in text.replace("T", "")


def test_a_backup_of_a_tampered_database_is_unverified_and_never_counts_as_the_newest_good_one(env, tmp_path):
    env.approve_next(env.make_product())
    out = str(tmp_path / "bk")
    good = create_backup(env.db_file, out, now=datetime(2026, 1, 1, tzinfo=timezone.utc))
    tamper_with_history(env.db_file)                        # the hash chain no longer holds
    bad = create_backup(env.db_file, out, now=datetime(2026, 1, 2, tzinfo=timezone.utc))
    assert good["verified"] is True and bad["verified"] is False
    status = backup_status(out, now=datetime(2026, 1, 3, tzinfo=timezone.utc))
    assert status["count"] == 2 and status["verified_count"] == 1
    assert [b["verified"] for b in status["backups"]] == [False, True]                     # newest first
    assert status["newest_verified_at"] == good["created_at"] and status["newest_verified_age_seconds"] == 2 * 86400


def test_backup_status_without_a_manifest_is_unverified(tmp_path):
    out = tmp_path / "bk"
    out.mkdir()
    (out / "hermes-20260101T000000Z.db").write_bytes(b"not a database")
    status = backup_status(str(out), now=datetime(2026, 1, 2, tzinfo=timezone.utc))
    assert status["count"] == 1 and status["verified_count"] == 0
    assert status["backups"][0]["verified"] is False and status["backups"][0]["size_bytes"] is None
    assert status["newest_verified_at"] is None and status["newest_verified_age_seconds"] is None


def test_backup_status_age_is_computed_from_the_newest_verified_backup(env, tmp_path):
    env.make_product()
    out = str(tmp_path / "bk")
    create_backup(env.db_file, out, now=datetime(2026, 1, 1, 0, 0, 0, tzinfo=timezone.utc))
    create_backup(env.db_file, out, now=datetime(2026, 1, 1, 6, 0, 0, tzinfo=timezone.utc))
    status = backup_status(out, now=datetime(2026, 1, 1, 8, 30, 0, tzinfo=timezone.utc))
    assert status["verified_count"] == 2 and status["newest_verified_age_seconds"] == 2 * 3600 + 30 * 60
    assert [b["created_at"] for b in status["backups"]] == ["2026-01-01T06:00:00+00:00", "2026-01-01T00:00:00+00:00"]
    assert len(backup_status(out, limit=1)["backups"]) == 1 and backup_status(out, limit=1)["count"] == 2
