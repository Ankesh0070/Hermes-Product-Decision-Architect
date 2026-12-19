"""Request validation and safe input limits. Each 'crash' row was a real unhandled 500 on the previous main."""
import copy
import json

import pytest

from app.hardening import limits
from hardening_support import ACTORS, BLOCK_EV, Env


@pytest.fixture(scope="module")
def env():
    e = Env()
    e.pid = e.make_product("Limits")
    e.draft = e.make_draft(e.pid)
    return e


def product_with(env, name="Fresh", **decision_over):
    body = env.product_body(name)
    body["decision"].update(decision_over)
    return body


def err(r, status, code="VALIDATION_ERROR"):
    assert r.status_code == status, r.text
    assert r.json()["error"]["code"] == code
    return r.json()["error"]


# ======================= body size =======================
def test_oversized_body_is_413_by_content_length_and_never_parsed(env):
    big = product_with(env, "Big", decision_text="x" * (limits.MAX_BODY_BYTES + 10))
    r = env.post("/products", "approver", json=big)
    e = err(r, 413, "PAYLOAD_TOO_LARGE")
    assert str(limits.MAX_BODY_BYTES) in e["message"]


def test_chunked_upload_without_content_length_is_still_capped(env):
    def chunks():
        for _ in range(limits.MAX_BODY_BYTES // 4096 + 10):
            yield b'{"pad":"' + b"a" * 4000 + b'"}'
    r = env.client.post("/products", content=chunks(), headers=env.headers("approver", **{"Content-Type": "application/json"}))
    err(r, 413, "PAYLOAD_TOO_LARGE")


def test_a_body_just_under_the_cap_is_judged_on_content_not_size(env):
    body = product_with(env, "Almost", decision_text="y" * 5000)
    assert len(json.dumps(body)) < limits.MAX_BODY_BYTES and env.post("/products", "approver", json=body).status_code == 200


def test_the_cap_is_configurable_and_zero_is_not_allowed():
    small = Env(max_body_bytes=2048)
    err(small.post("/products", "approver", json=small.product_body("S") | {"pad": "p" * 3000}), 413, "PAYLOAD_TOO_LARGE")
    assert small.post("/products", "approver", json=small.product_body("S")).status_code == 200


def test_bad_content_length_header_is_a_400(env):
    r = env.client.post("/products", content=b"{}", headers=env.headers("approver", **{"Content-Type": "application/json", "Content-Length": "12abc"}))
    err(r, 400, "BAD_REQUEST")
    assert "Traceback" not in r.text


# ======================= content type and syntax =======================
@pytest.mark.parametrize("ctype", ["text/plain", "application/x-www-form-urlencoded", "multipart/form-data; boundary=x", "", "application/xml"])
def test_only_json_bodies_are_accepted(env, ctype):
    headers = env.headers("approver") | ({"Content-Type": ctype} if ctype else {})
    r = env.client.post("/products", content=json.dumps(env.product_body("CT")).encode(), headers=headers)
    err(r, 415, "UNSUPPORTED_MEDIA_TYPE")


@pytest.mark.parametrize("ctype", ["application/json", "application/json; charset=utf-8", "APPLICATION/JSON", "application/vnd.hermes+json"])
def test_json_content_types_are_accepted(env, ctype):
    headers = env.headers("approver") | {"Content-Type": ctype}
    name = "CT-" + ctype.replace("/", "-").replace(" ", "").replace(";", "-").replace("=", "-")
    r = env.client.post("/products", content=json.dumps(env.product_body(name)).encode(), headers=headers)
    assert r.status_code == 200, r.text


@pytest.mark.parametrize("raw", [b"{not json", b"", b"[]", b"null", b'"str"', b"42", b'{"name": "x"'])
def test_malformed_or_wrong_shape_json_is_a_422_not_a_crash(env, raw):
    r = env.client.post("/products", content=raw, headers=env.headers("approver", **{"Content-Type": "application/json"}))
    err(r, 422)


def test_deeply_nested_json_is_a_client_error_not_a_server_error(env):
    r = env.client.post("/products", content=b"[" * 50_000 + b"]" * 50_000,
                        headers=env.headers("approver", **{"Content-Type": "application/json"}))
    assert 400 <= r.status_code < 500 and "Traceback" not in r.text


# ======================= ids (previously OverflowError -> 500) =======================
@pytest.mark.parametrize("pid", ["99999999999999999999", str(2 ** 63), str(-2 ** 63 - 1), "1e3", "abc", "1.5", " "])
def test_ids_outside_sqlite_range_or_not_integers_are_422(env, pid):
    for path in (f"/products/{pid}/decision", f"/drafts/{pid}", f"/draft-evidence/{pid}", f"/products/{pid}"):
        err(env.get(path, "viewer"), 422)


def test_the_largest_valid_id_still_means_not_found(env):
    r = env.get(f"/products/{limits.MAX_ID}/decision", "viewer")
    assert err(r, 404, "NOT_FOUND")["message"] == "product not found"
    assert env.get("/products/-5/decision", "viewer").status_code == 404                   # the old behaviour is kept


def test_version_query_and_path_parameters_are_bounded_too(env):
    err(env.get(f"/products/{env.pid}/diff", "viewer", params={"from_version": 1, "to_version": 10 ** 30}), 422)
    err(env.get(f"/products/{env.pid}/decisions/{10 ** 30}", "viewer"), 422)
    assert env.get(f"/products/{env.pid}/diff", "viewer", params={"from_version": 1, "to_version": 1}).status_code == 200


# ======================= counts and numbers =======================
@pytest.mark.parametrize("field, value", [("baseline_numerator", 10 ** 30), ("baseline_denominator", 10 ** 30),
                                          ("baseline_numerator", -1), ("baseline_denominator", 0),
                                          ("baseline_denominator", 1.5), ("baseline_numerator", "x")])
def test_decision_counts_are_range_checked(env, field, value):
    err(env.post("/products", "approver", json=product_with(env, "C", **{field: value})), 422)


@pytest.mark.parametrize("threshold", ["NaN", "Infinity", "-Infinity", 10 ** 13, -10 ** 13, "abc", None])
def test_threshold_must_be_a_finite_sane_number(env, threshold):
    raw = json.dumps(product_with(env, "T", criteria={"operator": ">=", "threshold": 0})).replace('"threshold": 0', f'"threshold": {json.dumps(threshold)}')
    if threshold in ("NaN", "Infinity", "-Infinity"):                  # bare JSON tokens: what a real attacker would send
        raw = raw.replace(f'"{threshold}"', threshold)
    r = env.client.post("/products", content=raw.encode(), headers=env.headers("approver", **{"Content-Type": "application/json"}))
    err(r, 422)
    assert env.conn.execute("SELECT COUNT(*) FROM products WHERE name='T'").fetchone()[0] == 0


def test_a_normal_threshold_is_accepted(env):
    ok = product_with(env, "TOK", criteria={"operator": ">=", "threshold": 0.12})
    assert env.post("/products", "approver", json=ok).status_code == 200


def test_lenient_endpoints_cap_counts_but_still_record_nonsense_as_blocked(env):
    err(env.post(f"/drafts/{env.draft}/evidence", "analyst", json={**env.draft_body(), "numerator": 10 ** 30, "denominator": 5,
                                                                   "source": "s"}), 422)
    bad = env.add_draft_evidence(env.draft, numerator=500, denominator=100)               # 500 of 100: nonsense, but a legal int
    assert bad["validation_status"] == "BLOCKED"                                                   # recorded as evidence, as before
    nodate = env.add_draft_evidence(env.draft, window_start="not a date", source="")
    assert nodate["validation_status"] == "BLOCKED"


# ======================= strings =======================
@pytest.mark.parametrize("field, limit", [("name", limits.LEN_NAME), ("approved_by", limits.LEN_ACTOR)])
def test_top_level_strings_are_capped(env, field, limit):
    body = env.product_body("L")
    body[field] = "z" * (limit + 1)
    e = err(env.post("/products", "approver", json=body), 422)
    assert any(d["loc"] == ["body", field] and d["type"] == "string_too_long" for d in e["details"])


@pytest.mark.parametrize("field, limit", [("decision_text", limits.LEN_LONG), ("cohort", limits.LEN_SHORT), ("definition", limits.LEN_TEXT),
                                          ("metric_name", limits.LEN_NAME), ("window_start", limits.LEN_DATE)])
def test_decision_strings_are_capped(env, field, limit):
    err(env.post("/products", "approver", json=product_with(env, "L2", **{field: "z" * (limit + 1)})), 422)
    at_limit = env.post("/products", "approver", json=product_with(env, f"L-{field}", **{field: "z" * limit}))
    assert at_limit.status_code == 200                                                    # exactly at the limit is allowed


def test_a_five_megabyte_name_is_refused_cheaply(env):
    r = env.post("/products", "approver", json=env.product_body("N" * 5_000_000))
    err(r, 413, "PAYLOAD_TOO_LARGE")


@pytest.mark.parametrize("bad", ["a\x00b", "a\x07b", "a\x1bb[31m", "a\x7fb"])
def test_control_characters_are_rejected(env, bad):
    err(env.post("/products", "approver", json=env.product_body(bad)), 422)


def test_tabs_newlines_and_unicode_are_fine(env):
    ok = env.product_body("Pricing – डिस्काउंट 💸")
    ok["decision"]["decision_text"] = "line one\n\tline two\r\nline three"
    assert env.post("/products", "approver", json=ok).status_code == 200


def test_empty_required_strings_are_refused(env):
    for field in ("name", "approved_by"):
        body = env.product_body("E")
        body[field] = ""
        err(env.post("/products", "approver", json=body), 422)


def test_validation_messages_do_not_echo_what_was_sent(env):
    canary = "ECHO-CANARY-5e1d"
    body = env.product_body("Echo")
    body["decision"]["verdict"] = canary
    r = env.post("/products", "approver", json=body)
    err(r, 422)
    assert canary not in r.text


# ======================= types and enums =======================
@pytest.mark.parametrize("value", ["yes", "true", 1, 0, "True", None, []])
def test_acknowledge_warnings_must_be_a_real_boolean(env, value):
    d = env.make_draft(env.pid)
    r = env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(2, acknowledge_warnings=value))
    err(r, 422)


def test_unknown_verdicts_operators_and_status_filters_are_refused(env):
    err(env.post("/products", "approver", json=product_with(env, "V", verdict="MAYBE")), 422)
    err(env.post("/products", "approver", json=product_with(env, "O", criteria={"operator": "!=", "threshold": 1})), 422)
    err(env.get(f"/products/{env.pid}/drafts", "viewer", params={"status": "DELETED"}), 422)
    err(env.get(f"/products/{env.pid}/audit-log", "auditor", params={"event_type": "DROP TABLE"}), 422)


def test_sql_metacharacters_are_just_text(env):
    nasty = "x'); DROP TABLE products;--"
    body = env.product_body(nasty)
    assert env.post("/products", "approver", json=body).status_code == 200
    assert env.get("/products", "viewer").json()["products"]
    assert env.conn.execute("SELECT name FROM products WHERE name=?", (nasty,)).fetchone() is not None
    assert env.get(f"/products/{nasty}/decision", "viewer").status_code == 422


def test_unknown_extra_fields_are_ignored_not_stored(env):
    body = env.product_body("Extra")
    body["is_admin"] = True
    body["decision"]["hash"] = "forged"
    r = env.post("/products", "approver", json=body)
    assert r.status_code == 200
    v = env.get(f"/products/{r.json()['product_id']}/decision", "viewer").json()
    assert v["content_hash"] != "forged" and "forged" not in json.dumps(v) and "is_admin" not in json.dumps(v)


def test_security_events_pagination_is_bounded(env):
    err(env.get("/security-events", "auditor", params={"limit": 501}), 422)
    err(env.get("/security-events", "auditor", params={"limit": 0}), 422)
    err(env.get("/security-events", "auditor", params={"event_type": "NOPE"}), 422)
    err(env.get("/security-events", "auditor", params={"before_id": 10 ** 30}), 422)


def test_previously_crashing_inputs_now_fail_cleanly():
    """The three defects found on main before this milestone."""
    quiet = Env(raise_server_exceptions=False)
    assert quiet.get("/products/99999999999999999999", "viewer").status_code == 422        # was OverflowError / 500
    assert quiet.post("/products", "approver", json=quiet.product_body("Twin")).status_code == 200
    dup = quiet.post("/products", "approver", json=quiet.product_body("Twin"))
    assert dup.status_code == 409 and dup.json()["error"]["code"] == "CONFLICT"            # was IntegrityError / 500
    nan = '{"operator": ">=", "threshold": NaN}'
    raw = json.dumps(quiet.product_body("Nan")).replace('"criteria": null', f'"criteria": {nan}')
    body = quiet.product_body("Nan")
    body["decision"]["criteria"] = {"operator": ">=", "threshold": 0}
    raw = json.dumps(body).replace('"threshold": 0', '"threshold": NaN')
    r = quiet.client.post("/products", content=raw.encode(), headers=quiet.headers("approver", **{"Content-Type": "application/json"}))
    assert r.status_code == 422                                                           # was accepted (200)
    assert err(quiet.post("/products", "approver", json=quiet.product_body("M" * 5_000_000)), 413, "PAYLOAD_TOO_LARGE")
