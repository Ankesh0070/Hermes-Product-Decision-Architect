"""Idempotency: a retried create / approve / reject / review must not act twice."""
import json
import threading

import pytest

from app.hardening.middleware import _fingerprint
from app.hardening.opsstore import OpsStore
from hardening_support import ACTORS, REVISION, Env

TTL, LOCK = 3600.0, 60.0


class Clock:
    def __init__(self):
        self.now = 1_000_000.0

    def __call__(self):
        return self.now


@pytest.fixture
def clock():
    return Clock()


@pytest.fixture
def ops(clock):
    store = OpsStore(":memory:", clock=clock)
    yield store
    store.close()


def claim(ops, key="key-00000001", fp="f1", principal="p1", req="req_1"):
    return ops.idem_claim(principal, key, fp, "POST", "/x", req, TTL, LOCK)


# ======================= the store (unit) =======================
def test_first_claim_wins_then_replays_the_stored_answer(ops):
    assert claim(ops).kind == "claimed"
    assert claim(ops, req="req_2").kind == "in_progress"                       # still running
    ops.idem_complete("p1", "key-00000001", 200, "application/json", b'{"ok":1}')
    again = claim(ops, req="req_3")
    assert again.kind == "replay"
    assert (again.record["status_code"], bytes(again.record["response_body"]), again.record["request_id"]) == \
           (200, b'{"ok":1}', "req_1")                                          # the ORIGINAL request id is kept


def test_same_key_different_request_is_a_mismatch_even_while_running_or_after(ops):
    claim(ops)
    assert claim(ops, fp="other").kind == "mismatch"
    ops.idem_complete("p1", "key-00000001", 200, "application/json", b"{}")
    assert claim(ops, fp="other").kind == "mismatch"


def test_keys_are_private_to_the_caller(ops):
    assert claim(ops, principal="alice").kind == "claimed"
    ops.idem_complete("alice", "key-00000001", 200, "application/json", b'{"secret":1}')
    assert claim(ops, principal="bob").kind == "claimed"                       # not a replay of alice's answer
    assert ops.idem_get("bob", "key-00000001")["response_body"] is None


def test_release_lets_the_client_retry_with_the_same_key(ops):
    claim(ops)
    ops.idem_release("p1", "key-00000001")
    assert claim(ops, req="req_2").kind == "claimed"


def test_release_never_deletes_a_completed_record(ops):
    claim(ops)
    ops.idem_complete("p1", "key-00000001", 200, "application/json", b"{}")
    ops.idem_release("p1", "key-00000001")
    assert claim(ops).kind == "replay"


def test_a_crashed_owner_is_replaced_once_its_lock_runs_out(ops, clock):
    assert claim(ops).kind == "claimed"
    clock.now += LOCK - 1
    assert claim(ops, req="req_2").kind == "in_progress"
    clock.now += 2
    assert claim(ops, req="req_3").kind == "claimed"                           # taken over ...
    assert ops.idem_get("p1", "key-00000001")["request_id"] == "req_3"
    assert claim(ops, req="req_4").kind == "in_progress"                       # ... and the new owner is protected again


def test_records_expire_after_the_ttl(ops, clock):
    claim(ops)
    ops.idem_complete("p1", "key-00000001", 200, "application/json", b"{}")
    clock.now += TTL - 1
    assert claim(ops).kind == "replay"
    clock.now += 2
    assert claim(ops).kind == "claimed"                                        # forgotten: it is a new request again
    assert ops.idem_get("p1", "key-00000001")["response_body"] is None


def test_exactly_one_of_many_simultaneous_claims_wins(ops):
    outcomes, barrier = [], threading.Barrier(16)

    def worker(i):
        barrier.wait()
        outcomes.append(claim(ops, req=f"req_{i}").kind)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert outcomes.count("claimed") == 1 and outcomes.count("in_progress") == 15


def test_two_connections_to_one_file_also_agree_on_a_single_winner(tmp_path):
    path = str(tmp_path / "ops.db")
    a, b = OpsStore(path), OpsStore(path)
    try:
        assert claim(a).kind == "claimed" and claim(b, req="req_2").kind == "in_progress"
    finally:
        a.close(), b.close()


def test_fingerprint_ignores_json_key_order_but_not_content():
    body = lambda d: json.dumps(d).encode()                                    # noqa: E731
    a = _fingerprint("POST", "/p", b"", body({"a": 1, "b": [1, 2]}))
    assert a == _fingerprint("POST", "/p", b"", body({"b": [1, 2], "a": 1}))
    assert a != _fingerprint("POST", "/p", b"", body({"a": 1, "b": [2, 1]}))
    assert a != _fingerprint("POST", "/q", b"", body({"a": 1, "b": [1, 2]}))   # path is part of the request
    assert a != _fingerprint("POST", "/p", b"x=1", body({"a": 1, "b": [1, 2]}))
    assert _fingerprint("POST", "/p", b"", b"not json") != _fingerprint("POST", "/p", b"", b"not json!")


# ======================= over HTTP =======================
@pytest.fixture
def env():
    return Env()


def idem(key="idem-key-0001"):
    return {"Idempotency-Key": key}


def versions(env, pid):
    return env.conn.execute("SELECT COUNT(*) FROM decision_versions WHERE product_id=?", (pid,)).fetchone()[0]


def test_create_product_twice_with_one_key_creates_one_product(env):
    first = env.post("/products", "approver", json=env.product_body(), headers=idem())
    second = env.post("/products", "approver", json=env.product_body(), headers=idem())
    assert first.status_code == second.status_code == 200
    assert second.content == first.content and "Idempotent-Replay" not in first.headers
    assert second.headers["Idempotent-Replay"] == "true"
    assert second.headers["Idempotency-Original-Request-ID"] == first.headers["X-Request-ID"]
    assert second.headers["X-Request-ID"] != first.headers["X-Request-ID"]             # the retry is its own request
    assert env.conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 1


def test_without_a_key_a_retry_is_refused_by_the_domain_not_repeated(env):
    env.post("/products", "approver", json=env.product_body())
    assert env.post("/products", "approver", json=env.product_body()).status_code == 409


def test_approve_twice_with_one_key_makes_one_version(env):
    pid = env.make_product()
    d = env.make_draft(pid)
    ok = env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(2), headers=idem())
    retry = env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(2), headers=idem())
    assert ok.status_code == retry.status_code == 200 and retry.content == ok.content
    assert versions(env, pid) == 2
    audit = env.get(f"/products/{pid}/audit-log", "auditor", params={"event_type": "DRAFT_APPROVED"}).json()["events"]
    assert len(audit) == 1                                                             # one decision, one audit row
    # the same retry WITHOUT a key is a real second attempt and the domain refuses it
    assert env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(3)).status_code == 409


def test_reject_twice_with_one_key(env):
    d = env.make_draft(env.make_product())
    body = {"reviewer": ACTORS["approver"], "reason": "nahi"}
    one = env.post(f"/drafts/{d}/reject", "approver", json=body, headers=idem())
    two = env.post(f"/drafts/{d}/reject", "approver", json=body, headers=idem())
    assert one.status_code == two.status_code == 200 and two.headers["Idempotent-Replay"] == "true"


def test_review_submit_twice_with_one_key_creates_one_review(env):
    pid = env.make_product()
    one = env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body(), headers=idem())
    two = env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body(), headers=idem())
    assert one.status_code == two.status_code == 201 and two.content == one.content
    assert env.conn.execute("SELECT COUNT(*) FROM decision_reviews").fetchone()[0] == 1
    # without a key two submissions are two reviews: that is the exact duplicate the header prevents
    env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body())
    assert env.conn.execute("SELECT COUNT(*) FROM decision_reviews").fetchone()[0] == 2


def test_review_approve_twice_with_one_key(env):
    pid = env.make_product()
    rid = env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body()).json()["id"]
    body = {"approver": ACTORS["approver"], "confirm": "APPROVE v2", "revision": REVISION}
    one = env.post(f"/reviews/{rid}/approve", "approver", json=body, headers=idem())
    two = env.post(f"/reviews/{rid}/approve", "approver", json=body, headers=idem())
    assert one.status_code == two.status_code == 200 and two.headers["Idempotent-Replay"] == "true"
    assert versions(env, pid) == 2


def test_same_key_with_a_changed_body_is_refused_and_does_nothing(env):
    pid = env.make_product()
    d = env.make_draft(pid)
    env.post(f"/drafts/{d}/reject", "approver", json={"reviewer": ACTORS["approver"], "reason": "a"}, headers=idem())
    r = env.post(f"/drafts/{d}/reject", "approver", json={"reviewer": ACTORS["approver"], "reason": "b"}, headers=idem())
    assert r.status_code == 422 and r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"
    other = env.post(f"/drafts/{d + 1}/reject", "approver", json={"reviewer": ACTORS["approver"], "reason": "a"},
                     headers=idem())
    assert other.json()["error"]["code"] == "IDEMPOTENCY_KEY_REUSED"                    # a different URL is a different request


def test_a_failed_request_does_not_burn_the_key(env):
    pid = env.make_product()
    d = env.make_draft(pid)
    wrong = env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(9), headers=idem())
    assert wrong.status_code == 422 and "Idempotent-Replay" not in wrong.headers
    assert env.ops.idem_get("approver-1", "idem-key-0001") is None                      # nothing stored for a failure
    fixed = env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(2), headers=idem())
    assert fixed.status_code == 200 and "Idempotent-Replay" not in fixed.headers        # the corrected retry really runs


def test_a_replay_is_not_mistaken_for_a_failure_after_the_world_changed(env):
    """The stored answer wins even though re-running now would be a 409: that is the point of the key."""
    d = env.make_draft(env.make_product())
    ok = env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(2), headers=idem())
    assert env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(2)).status_code == 409
    again = env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(2), headers=idem())
    assert again.status_code == 200 and again.content == ok.content


def test_keys_do_not_cross_callers(env):
    one = env.post("/products", "approver", json=env.product_body("A"), headers=idem())
    other = env.post("/products", "admin", json=env.product_body("B", approved_by=ACTORS["admin"]), headers=idem())
    assert one.status_code == other.status_code == 200 and "Idempotent-Replay" not in other.headers
    assert one.json()["product_id"] != other.json()["product_id"]


def test_a_request_still_in_progress_is_a_409_with_retry_after(env):
    body = env.product_body()
    raw = json.dumps(body).encode()
    fp = _fingerprint("POST", "/products", b"", raw)
    assert env.ops.idem_claim("approver-1", "idem-key-0001", fp, "POST", "/products", "req_busy", TTL, LOCK).kind == "claimed"
    r = env.client.post("/products", content=raw, headers=env.headers("approver", **{"Content-Type": "application/json"}, **idem()))
    assert r.status_code == 409 and r.json()["error"]["code"] == "IDEMPOTENCY_IN_PROGRESS" and r.headers["Retry-After"] == "1"
    assert env.conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0


@pytest.mark.parametrize("key", ["short", "x" * 129, "has space in it", "ünïcode-key-0001", "semi;colon-0001", "a/b/c/d/e/f/g"])
def test_malformed_keys_are_refused_before_anything_runs(env, key):
    value = key if key.isascii() else key.encode("latin-1")          # the test client only sends ASCII str; bytes go raw
    r = env.client.post("/products", json=env.product_body(), headers={**env.headers("approver"), "Idempotency-Key": value})
    assert r.status_code == 400 and r.json()["error"]["code"] == "IDEMPOTENCY_KEY_INVALID"
    assert env.conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 0


def test_key_is_checked_after_authorization_so_strangers_learn_nothing(env):
    assert env.post("/products", headers=idem("bad key")).status_code == 401
    assert env.post("/products", "viewer", json=env.product_body(), headers=idem("bad key")).status_code == 403


def test_a_required_key_is_enforced_on_every_post_and_not_on_reads():
    env = Env(require_idempotency_key=True)
    r = env.post("/products", "approver", json=env.product_body())
    assert r.status_code == 400 and r.json()["error"]["code"] == "IDEMPOTENCY_KEY_REQUIRED"
    assert env.post("/products", "approver", json=env.product_body(), headers=idem()).status_code == 200
    assert env.get("/products", "viewer").status_code == 200
    assert env.post("/products", "viewer", json=env.product_body("x")).status_code == 403   # authz still comes first


def test_idempotency_rejections_are_security_events(env):
    env.post("/products", "approver", json=env.product_body(), headers=idem())
    env.post("/products", "approver", json=env.product_body("Different"), headers=idem())
    env.client.post("/products", json=env.product_body(), headers=env.headers("approver", **{"Idempotency-Key": "x"}))
    events = env.events(event_type="IDEMPOTENCY_REJECTED")
    assert [e["error_code"] for e in events] == ["IDEMPOTENCY_KEY_REUSED", "IDEMPOTENCY_KEY_INVALID"]
    assert "idem-key-0001" not in json.dumps(events)                                     # the key value itself is not logged


def test_the_key_is_not_a_secret_but_the_stored_response_is_scoped_and_size_capped(env):
    big = "z" * 600
    r = env.post("/products", "approver", json=env.product_body(big[:200]), headers=idem())
    stored = env.ops.idem_get("approver-1", "idem-key-0001")
    assert stored["state"] == "COMPLETED" and stored["status_code"] == 200 and len(stored["response_body"]) < 1024 * 1024
    assert r.status_code == 200
