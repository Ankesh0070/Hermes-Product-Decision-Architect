"""GET /audit/events: filters, pagination, input safety and access control."""
import pytest

from app.operations.auditquery import MAX_LIMIT, AuditFilters, parse_when, query_events, utc_text
from hardening_support import ACTORS, Env


@pytest.fixture(scope="module")
def env():
    """Two products with a mix of events and actors, built once: the tests below only read."""
    e = Env()
    a = e.make_product("Alpha")
    b = e.make_product("Beta")
    for pid in (a, b):                                              # drafts approved -> DRAFT_APPROVED + VERSION_CREATED
        d = e.make_draft(pid)
        e.add_draft_evidence(d)
        assert e.post(f"/drafts/{d}/approve", "approver", json=e.approve_body(2)).status_code == 200
    d2 = e.make_draft(a)                                            # a rejected draft on Alpha
    assert e.post(f"/drafts/{d2}/reject", "approver", json={"reviewer": ACTORS["approver"]}).status_code == 200
    r = e.post(f"/products/{b}/reviews", "analyst", json=e.review_body())   # REVIEW_CREATED on Beta
    assert r.status_code == 201
    e.ids = {"alpha": a, "beta": b}
    return e


def events(env, role="auditor", **params):
    r = env.get("/audit/events", role, params=params)
    assert r.status_code == 200, r.text
    return r.json()


# ======================= access =======================
@pytest.mark.parametrize("role, status", [(None, 401), ("viewer", 403), ("analyst", 403), ("approver", 403),
                                          ("auditor", 200), ("admin", 200)])
def test_only_auditors_and_admins_may_query_the_audit_trail(env, role, status):
    assert env.get("/audit/events", role).status_code == status


# ======================= the data =======================
def test_every_event_has_the_fields_an_investigator_needs(env):
    body = events(env)
    assert body["count"] == len(body["events"]) > 5 and set(body) >= {"events", "count", "order", "limit", "has_more", "next_cursor", "filters"}
    one = body["events"][0]
    assert set(one) == {"id", "created_at", "event_type", "product_id", "actor", "entity_type", "entity_id", "version",
                        "request_id", "detail"}
    assert isinstance(one["detail"], dict)


def test_newest_first_by_default_and_oldest_first_on_request(env):
    desc = [e["id"] for e in events(env, limit=200)["events"]]
    asc = [e["id"] for e in events(env, limit=200, order="asc")["events"]]
    assert desc == sorted(desc, reverse=True) and asc == sorted(asc) and desc == list(reversed(asc))


def test_events_made_through_the_api_carry_the_request_id_of_the_call_that_made_them(env):
    approved = [e for e in events(env, event_type="DRAFT_APPROVED")["events"]]
    assert approved and all(e["request_id"].startswith("req_") for e in approved)


# ======================= filters =======================
def test_filter_by_product(env):
    for name, pid in env.ids.items():
        got = events(env, product_id=pid, limit=200)["events"]
        assert got and {e["product_id"] for e in got} == {pid}
    assert events(env, product_id=999)["events"] == []


@pytest.mark.parametrize("event_type", ["VERSION_CREATED", "DRAFT_APPROVED", "DRAFT_REJECTED", "REVIEW_CREATED"])
def test_filter_by_event_type(env, event_type):
    got = events(env, event_type=event_type, limit=200)["events"]
    assert got and {e["event_type"] for e in got} == {event_type}


def test_filter_by_actor_is_exact(env):
    got = events(env, actor=ACTORS["approver"], limit=200)["events"]
    assert got and {e["actor"] for e in got} == {ACTORS["approver"]}
    assert events(env, actor="Approver")["events"] == []                      # not a prefix / substring match
    assert events(env, actor=ACTORS["approver"].lower())["events"] == []


def test_filter_by_entity(env):
    drafts = events(env, entity_type="draft", limit=200)["events"]
    assert drafts and {e["entity_type"] for e in drafts} == {"draft"}
    one = drafts[0]
    exact = events(env, entity_type="draft", entity_id=one["entity_id"], limit=200)["events"]
    assert exact and all(e["entity_id"] == one["entity_id"] and e["entity_type"] == "draft" for e in exact)


def test_filter_by_request_id_finds_exactly_what_one_api_call_did(env):
    sample = events(env, event_type="DRAFT_APPROVED")["events"][0]
    got = events(env, request_id=sample["request_id"])["events"]
    assert sample["id"] in {e["id"] for e in got} and {e["request_id"] for e in got} == {sample["request_id"]}


def test_filters_combine_with_and(env):
    got = events(env, product_id=env.ids["alpha"], event_type="DRAFT_REJECTED", actor=ACTORS["approver"])["events"]
    assert len(got) == 1 and got[0]["product_id"] == env.ids["alpha"]
    assert events(env, product_id=env.ids["beta"], event_type="DRAFT_REJECTED")["events"] == []


def test_filters_applied_are_echoed_back(env):
    body = events(env, product_id=env.ids["alpha"], event_type="VERSION_CREATED", since="2020-01-01")
    assert body["filters"] == {"product_id": env.ids["alpha"], "event_type": "VERSION_CREATED",
                               "since": "2020-01-01T00:00:00+00:00"}


# ======================= time windows =======================
def test_since_and_until_bound_the_window(env):
    stamps = sorted({e["created_at"] for e in events(env, limit=200)["events"]})
    everything = events(env, limit=200)["count"]
    assert events(env, since="2000-01-01", limit=200)["count"] == everything
    assert events(env, since="2999-01-01")["events"] == []
    assert events(env, until="2000-01-01")["events"] == []
    assert len(events(env, since=stamps[0], until=stamps[-1], limit=200)["events"]) == len(events(env, limit=200)["events"])


def test_the_window_edges_are_inclusive_and_exact(env):
    all_events = events(env, limit=200, order="asc")["events"]
    last = all_events[-1]["created_at"]
    only_last = events(env, since=last, limit=200)["events"]
    assert only_last and all(e["created_at"] >= last for e in only_last)
    before_last = events(env, until=last, limit=200)["events"]
    assert all(e["created_at"] <= last for e in before_last) and len(before_last) == len(all_events)


@pytest.mark.parametrize("when, canonical", [
    ("2026-12-20", "2026-12-20T00:00:00+00:00"),
    ("2026-12-20T10:30", "2026-12-20T10:30:00+00:00"),
    ("2026-12-20T10:30:00Z", "2026-12-20T10:30:00+00:00"),
    ("2026-12-20 10:30:00", "2026-12-20T10:30:00+00:00"),
    ("2026-12-20T10:30:00.123", "2026-12-20T10:30:00+00:00"),
    ("2026-12-20T16:00:00+05:30", "2026-12-20T10:30:00+00:00"),         # offsets are converted to UTC, the stored format
])
def test_times_are_parsed_as_iso_8601_and_normalised_to_utc(when, canonical):
    assert utc_text(parse_when(when)) == canonical


@pytest.mark.parametrize("bad", ["yesterday", "1766000000", "2026-13-01", "2026-12-32", "2026-12-20T25:00", "20261220",
                                 "2026-12-20T10:30:00.1", "' OR 1=1 --", "2026-12-20;DROP TABLE audit_log", ""])
def test_anything_that_is_not_a_real_iso_date_is_refused(env, bad):
    r = env.get("/audit/events", "auditor", params={"since": bad})
    assert r.status_code == 422 and r.json()["error"]["code"] == "VALIDATION_ERROR", (bad, r.status_code)
    assert r.json()["error"]["details"][0]["loc"] == ["query", "since"]


def test_a_window_that_ends_before_it_starts_is_refused(env):
    r = env.get("/audit/events", "auditor", params={"since": "2026-12-20", "until": "2026-12-19"})
    assert r.status_code == 422 and "since must not be after until" in r.text


# ======================= pagination =======================
def collect(env, limit, order="desc", **filters):
    """Walk every page; returns the ids in the order received and the number of pages."""
    seen, pages, cursor = [], 0, None
    while True:
        params = {"limit": limit, "order": order, **filters}
        if cursor is not None:
            params["cursor"] = cursor
        body = events(env, **params)
        seen += [e["id"] for e in body["events"]]
        pages += 1
        assert pages < 100
        if not body["has_more"]:
            assert body["next_cursor"] is None
            return seen, pages
        assert body["next_cursor"] == body["events"][-1]["id"]
        cursor = body["next_cursor"]


@pytest.mark.parametrize("limit", [1, 2, 3, 5, 200])
@pytest.mark.parametrize("order", ["desc", "asc"])
def test_paging_visits_every_event_exactly_once_in_order(env, limit, order):
    everything = [e["id"] for e in events(env, limit=200, order=order)["events"]]
    walked, pages = collect(env, limit, order)
    assert walked == everything and len(set(walked)) == len(walked)
    assert pages == -(-len(everything) // limit)                      # ceil: no empty trailing page


def test_has_more_is_exact_when_the_last_page_is_exactly_full(env):
    total = events(env, limit=200)["count"]
    exact = events(env, limit=total)
    assert exact["count"] == total and exact["has_more"] is False and exact["next_cursor"] is None
    short = events(env, limit=total - 1)
    assert short["has_more"] is True and short["next_cursor"] == short["events"][-1]["id"]


def test_paging_with_a_filter_stays_inside_the_filter(env):
    walked, _ = collect(env, 1, product_id=env.ids["alpha"])
    assert walked and all(e["product_id"] == env.ids["alpha"] for e in events(env, product_id=env.ids["alpha"], limit=200)["events"])
    assert len(walked) == events(env, product_id=env.ids["alpha"], limit=200)["count"]


def test_a_cursor_past_the_end_gives_an_empty_page(env):
    assert events(env, cursor=0)["events"] == [] and events(env, cursor=0, order="desc")["has_more"] is False
    assert events(env, cursor=10 ** 9, order="asc")["events"] == []


def test_new_events_appended_between_pages_do_not_shift_the_pages():
    """Keyset paging (not OFFSET): an event added while a client is paging newest-first cannot repeat or skip one."""
    e = Env()
    pid = e.make_product("Growing")
    for _ in range(3):
        d = e.make_draft(pid)
        e.add_draft_evidence(d)
        nxt = e.conn.execute("SELECT MAX(version) FROM decision_versions WHERE product_id=?", (pid,)).fetchone()[0] + 1
        assert e.post(f"/drafts/{d}/approve", "approver", json=e.approve_body(nxt)).status_code == 200
    first = events(e, limit=3)
    d = e.make_draft(pid)                                               # a new event arrives mid-walk
    e.add_draft_evidence(d)
    nxt = e.conn.execute("SELECT MAX(version) FROM decision_versions WHERE product_id=?", (pid,)).fetchone()[0] + 1
    assert e.post(f"/drafts/{d}/approve", "approver", json=e.approve_body(nxt)).status_code == 200
    rest, cursor = [], first["next_cursor"]
    while cursor is not None:
        page = events(e, limit=3, cursor=cursor)
        rest += [x["id"] for x in page["events"]]
        cursor = page["next_cursor"]
    assert set(rest).isdisjoint(x["id"] for x in first["events"])
    assert len(rest) + len(first["events"]) == len(events(e, limit=200)["events"]) - 2    # the two new events are above the cursor


# ======================= limits and hostile input =======================
def test_the_page_size_is_capped_and_defaults_sensibly(env):
    assert events(env)["limit"] == 50
    assert env.get("/audit/events", "auditor", params={"limit": MAX_LIMIT + 1}).status_code == 422
    assert env.get("/audit/events", "auditor", params={"limit": 0}).status_code == 422
    assert env.get("/audit/events", "auditor", params={"limit": -5}).status_code == 422
    assert events(env, limit=MAX_LIMIT)["limit"] == MAX_LIMIT


def test_the_page_size_cap_is_the_documented_literal_not_whatever_the_constant_happens_to_be(env):
    # Importing MAX_LIMIT alone is circular: a cap raised by mistake would move the test with it. Pin the number operators were promised.
    assert MAX_LIMIT == 200
    assert env.get("/audit/events", "auditor", params={"limit": 201}).status_code == 422
    assert env.get("/audit/events", "auditor", params={"limit": 200}).status_code == 200
    assert env.get("/audit/events", "auditor", params={"limit": 100000}).status_code == 422


@pytest.mark.parametrize("params", [
    {"event_type": "NOT_A_REAL_EVENT"}, {"event_type": "VERSION_CREATED' OR '1'='1"}, {"entity_type": "user"},
    {"product_id": 0}, {"product_id": -1}, {"product_id": "abc"}, {"product_id": 2 ** 63}, {"entity_id": 0},
    {"cursor": -1}, {"cursor": 2 ** 63}, {"cursor": "x"}, {"order": "sideways"},
    {"request_id": "short"}, {"request_id": "has space and spaces"}, {"request_id": "x" * 65}, {"request_id": "a'b\"c;--123"},
    {"actor": ""}, {"actor": "x" * 121}, {"actor": "nul\x00byte"}, {"actor": "bell\x07"},
    {"since": "x" * 41},
])
def test_malformed_filters_are_refused_with_the_standard_error(env, params):
    r = env.get("/audit/events", "auditor", params=params)
    assert r.status_code == 422, (params, r.status_code, r.text[:200])
    body = r.json()
    assert body["error"]["code"] == "VALIDATION_ERROR" and body["error"]["request_id"].startswith("req_")
    assert "input" not in r.text                                          # the offending value is not echoed back


@pytest.mark.parametrize("attack", ["'; DROP TABLE audit_log; --", "\" OR \"1\"=\"1", "x' UNION SELECT * FROM products --",
                                    "%' OR '1'='1", "Robert'); DROP TABLE audit_log;--"])
def test_sql_in_a_text_filter_is_just_a_name_that_matches_nothing(env, attack):
    before = events(env, limit=200)["count"]
    assert events(env, actor=attack)["events"] == []
    assert events(env, limit=200)["count"] == before                      # the table is intact and unchanged


def test_unknown_parameters_are_ignored_not_executed(env):
    assert events(env, **{"order_by": "id; DROP TABLE audit_log"})["count"] > 0


def test_the_query_is_read_only(env):
    before = env.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0]
    for _ in range(3):
        events(env, limit=200)
    assert env.conn.execute("SELECT COUNT(*) FROM audit_log").fetchone()[0] == before


def test_a_rejected_query_is_a_security_event_but_a_good_one_is_not(env):
    before = len(env.ops.list_events(limit=500))
    events(env, limit=5)
    assert len(env.ops.list_events(limit=500)) == before
    env.get("/audit/events", "auditor", params={"limit": 9999})
    newest = env.ops.list_events(limit=1)[0]
    assert newest["event_type"] == "INPUT_REJECTED" and newest["route"] == "/audit/events"


# ======================= the SQL layer, directly =======================
def test_query_events_clamps_the_limit_and_validates_order(env):
    assert query_events(env.conn, AuditFilters(), limit=10 ** 6)["limit"] == MAX_LIMIT
    assert query_events(env.conn, AuditFilters(), limit=-3)["limit"] == 1
    with pytest.raises(ValueError):
        query_events(env.conn, AuditFilters(), order="desc; DROP TABLE audit_log")


def test_the_filtered_queries_use_an_index_not_a_table_scan(env):
    """The reason for the schema-2 indexes: a filter an operator can use must not read the whole audit table."""
    from app.operations import auditquery
    cases = {
        "event_type = ?": "idx_audit_event", "actor = ?": "idx_audit_actor", "product_id = ?": "idx_audit_product",
        "entity_type = ? AND a.entity_id = ?": "idx_audit_entity",
    }
    for clause, index in cases.items():
        args = [1, 1] if clause.count("?") == 2 else [1 if "id" in clause else "x"]
        plan = env.conn.execute(f"EXPLAIN QUERY PLAN SELECT a.* FROM audit_log a WHERE a.{clause} ORDER BY a.id DESC LIMIT 10",
                                args).fetchall()
        assert any(index in str(row["detail"]) for row in plan), (clause, [str(r["detail"]) for r in plan])
    assert auditquery.MAX_LIMIT == 200
    joined = env.conn.execute("EXPLAIN QUERY PLAN SELECT a.* FROM audit_log a LEFT JOIN audit_request r ON r.audit_id = a.id "
                              "WHERE r.request_id = ? ORDER BY a.id DESC LIMIT 10", ["req_x"]).fetchall()
    assert any("idx_audit_request" in str(row["detail"]) for row in joined)       # request_id lookups are index lookups too


def test_there_is_no_unused_time_index_and_a_time_window_alone_is_documented_as_a_scan(env):
    names = {r[0] for r in env.conn.execute("SELECT name FROM sqlite_master WHERE type='index' AND tbl_name='audit_log'")}
    assert "idx_audit_time" not in names and {"idx_audit_event", "idx_audit_actor", "idx_audit_entity"} <= names
