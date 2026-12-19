"""Rate limiting: the in-process token bucket, the hook, and the HTTP behaviour."""
import pytest

from app.hardening.ratelimit import InMemoryRateLimiter, RateDecision
from hardening_support import Env


class Clock:
    def __init__(self):
        self.now = 100.0

    def __call__(self):
        return self.now


# ======================= the bucket (unit) =======================
def test_burst_up_to_the_limit_then_refuse():
    rl = InMemoryRateLimiter(clock=Clock())
    seen = [rl.hit("k", 3, 60.0) for _ in range(4)]
    assert [d.allowed for d in seen] == [True, True, True, False]
    assert [d.remaining for d in seen] == [2, 1, 0, 0]
    assert seen[3].limit == 3 and seen[3].retry_after == pytest.approx(20.0)           # one token back in 60/3 s


def test_tokens_come_back_evenly_over_the_window():
    clock = Clock()
    rl = InMemoryRateLimiter(clock=clock)
    for _ in range(3):
        rl.hit("k", 3, 60.0)
    assert not rl.hit("k", 3, 60.0).allowed
    clock.now += 19.9
    assert not rl.hit("k", 3, 60.0).allowed
    clock.now += 0.2
    assert rl.hit("k", 3, 60.0).allowed and not rl.hit("k", 3, 60.0).allowed
    clock.now += 10_000
    assert rl.hit("k", 3, 60.0).remaining == 2                                         # a long rest refills to the cap, not beyond


def test_keys_are_independent():
    rl = InMemoryRateLimiter(clock=Clock())
    assert rl.hit("a", 1, 60.0).allowed and not rl.hit("a", 1, 60.0).allowed
    assert rl.hit("b", 1, 60.0).allowed


def test_peek_never_spends():
    rl = InMemoryRateLimiter(clock=Clock())
    assert all(rl.peek("k", 1, 60.0).allowed for _ in range(5))
    assert rl.hit("k", 1, 60.0).allowed and not rl.peek("k", 1, 60.0).allowed


def test_memory_is_bounded_and_forgets_the_least_recently_used():
    rl = InMemoryRateLimiter(clock=Clock(), max_keys=3)
    for k in "abc":
        rl.hit(k, 1, 60.0)
    rl.hit("a", 1, 60.0)                       # touch a: now b is the oldest
    rl.hit("d", 1, 60.0)
    assert len(rl) == 3
    assert not rl.hit("a", 1, 60.0).allowed    # a was remembered (still empty) ...
    assert rl.hit("b", 1, 60.0).allowed        # ... b was evicted, so it starts fresh


def test_a_flood_of_distinct_keys_cannot_grow_memory():
    rl = InMemoryRateLimiter(clock=Clock(), max_keys=100)
    for i in range(5_000):
        rl.hit(f"ip-{i}", 5, 60.0)
    assert len(rl) == 100


# ======================= over HTTP =======================
def make(**kw):
    clock = Clock()
    limiter = InMemoryRateLimiter(clock=clock)
    return Env(rate_limiter=limiter, **kw), clock


def test_reads_are_limited_per_caller_with_standard_headers():
    env, _ = make(rate_limit_per_minute=3)
    codes = [env.get("/products", "viewer") for _ in range(4)]
    assert [r.status_code for r in codes] == [200, 200, 200, 429]
    assert [r.headers["X-RateLimit-Remaining"] for r in codes] == ["2", "1", "0", "0"]
    blocked = codes[3]
    assert blocked.headers["Retry-After"] == "20" and blocked.headers["X-RateLimit-Limit"] == "3"
    err = blocked.json()["error"]
    assert err["code"] == "RATE_LIMITED" and err["status"] == 429 and err["request_id"] == blocked.headers["X-Request-ID"]
    assert env.get("/products", "analyst").status_code == 200                       # someone else is unaffected


def test_a_blocked_request_never_reaches_the_domain():
    env, _ = make(rate_limit_writes_per_minute=1)
    assert env.post("/products", "approver", json=env.product_body("One")).status_code == 200
    r = env.post("/products", "approver", json=env.product_body("Two"))
    assert r.status_code == 429
    assert env.conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == 1


def test_reads_and_writes_have_separate_allowances():
    env, _ = make(rate_limit_per_minute=100, rate_limit_writes_per_minute=1)
    assert env.post("/products", "approver", json=env.product_body()).status_code == 200
    assert env.post("/products", "approver", json=env.product_body("B")).status_code == 429
    assert env.get("/products", "approver").status_code == 200                      # reading still works


def test_the_allowance_refills_with_time():
    env, clock = make(rate_limit_per_minute=2)
    assert [env.get("/products", "viewer").status_code for _ in range(3)] == [200, 200, 429]
    clock.now += 31
    assert env.get("/products", "viewer").status_code == 200


def test_zero_means_unlimited():
    env, _ = make(rate_limit_per_minute=0, rate_limit_writes_per_minute=0)
    assert {env.get("/products", "viewer").status_code for _ in range(50)} == {200}
    assert "X-RateLimit-Limit" not in env.get("/products", "viewer").headers


def test_health_and_unauthenticated_requests_do_not_spend_a_callers_allowance():
    env, _ = make(rate_limit_per_minute=2)
    for _ in range(10):
        env.get("/health")
        env.get("/products")                                                        # 401s
    assert env.get("/products", "viewer").status_code == 200


def test_denied_requests_do_not_spend_the_allowance_of_real_work():
    env, _ = make(rate_limit_writes_per_minute=2)
    for _ in range(5):
        env.post("/products", "viewer", json=env.product_body("x"))                 # 403: policy is checked first
    assert env.post("/products", "approver", json=env.product_body("A")).status_code == 200


def test_failed_logins_lock_out_the_guesser_but_not_valid_keys():
    env, clock = make(auth_fail_limit_per_minute=3)
    bad = {"Authorization": "Bearer hpk_" + "x" * 43}
    codes = [env.get("/products", headers=bad).status_code for _ in range(5)]
    assert codes == [401, 401, 401, 429, 429]
    assert env.get("/products", headers=bad).json()["error"]["code"] == "RATE_LIMITED"
    assert env.get("/products", "viewer").status_code == 200                        # a legitimate caller behind the same IP
    clock.now += 61
    assert env.get("/products", headers=bad).status_code == 401                     # the lock-out is temporary


def test_missing_credentials_count_as_failures_too():
    env, _ = make(auth_fail_limit_per_minute=2)
    assert [env.get("/products").status_code for _ in range(3)] == [401, 401, 429]


def test_a_custom_limiter_can_be_plugged_in_through_the_hook():
    class Deny:
        calls = []

        def hit(self, key, limit, window):
            self.calls.append((key, limit, window))
            return RateDecision(False, limit, 0, 7.2)

        peek = hit

    deny = Deny()
    env = Env(rate_limiter=deny, rate_limit_per_minute=5)
    r = env.get("/products", "viewer")
    assert r.status_code == 429 and r.headers["Retry-After"] == "8"                 # rounded up, never 0
    assert deny.calls == [("viewer-1:read", 5, 60.0)]                               # keyed by caller id and bucket


def test_a_limiter_that_always_allows_is_equally_valid():
    class Allow:
        def hit(self, key, limit, window):
            return RateDecision(True, limit, 41, 0.0)

        peek = hit

    env = Env(rate_limiter=Allow(), rate_limit_per_minute=5)
    r = env.get("/products", "viewer")
    assert r.status_code == 200 and r.headers["X-RateLimit-Remaining"] == "41"


def test_rate_limiting_is_logged_once_per_minute_per_caller_not_per_request():
    env, clock = make(rate_limit_per_minute=1)
    for _ in range(30):
        env.get("/products", "viewer")
    events = env.ops.list_events(event_type="RATE_LIMITED")           # read the store directly: the auditor is limited too
    assert len(events) == 1
    assert events[0]["principal_id"] == "viewer-1" and events[0]["detail"] == {"bucket": "read", "limit": 1}
    clock.now += 3600                                                  # tokens are back, but the log window is real time
    env.get("/products", "viewer")
    assert env.get("/products", "viewer").status_code == 429
    assert len(env.ops.list_events(event_type="RATE_LIMITED")) == 1


def test_the_security_events_endpoint_is_itself_rate_limited_per_caller():
    env, _ = make(rate_limit_per_minute=2)
    assert [env.get("/security-events", "auditor").status_code for _ in range(3)] == [200, 200, 429]
