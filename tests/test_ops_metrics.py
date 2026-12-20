"""Operational metrics: the registry, the Prometheus output, and that real traffic moves the right counters."""
import copy
import re

import pytest

from app.hardening.policy import DECISION_APPROVE, ROUTE_POLICY
from app.hardening.ratelimit import InMemoryRateLimiter
from app.operations import metrics as mx
from app.operations.metrics import CATALOG, DECISION_ROUTES, MAX_SERIES_PER_METRIC, Metrics
from conftest import EVIDENCE
from hardening_support import ACTORS, BLOCK_EV, REVISION, WARN_EV, Env


@pytest.fixture
def env():
    return Env()


def counter(env, name, **labels):
    return env.app.state.metrics.counter_value(name, labels or None)


def scrape(env, role="auditor", **params):
    r = env.get("/metrics", role, params=params)
    assert r.status_code == 200, r.text
    return r


# ======================= the registry =======================
def test_counters_gauges_and_histograms_accumulate():
    m = Metrics()
    m.inc("hermes_http_errors_total", {"error_code": "X", "status": 400})
    m.inc("hermes_http_errors_total", {"error_code": "X", "status": 400}, value=2)
    m.set_gauge("hermes_http_requests_in_flight", 4)
    m.observe("hermes_http_request_duration_seconds", 0.02, {"method": "GET", "route": "/a"})
    m.observe("hermes_http_request_duration_seconds", 3.0, {"method": "GET", "route": "/a"})
    assert m.counter_value("hermes_http_errors_total", {"error_code": "X", "status": 400}) == 3
    snap = m.snapshot()
    h = snap["histograms"]["hermes_http_request_duration_seconds"][0]
    assert h["count"] == 2 and h["sum"] == pytest.approx(3.02) and h["buckets"]["0.025"] == 1 and h["buckets"]["2.5"] == 1
    assert snap["gauges"]["hermes_http_requests_in_flight"][0]["value"] == 4


def test_unknown_metrics_wrong_labels_and_wrong_kinds_are_programming_errors():
    m = Metrics()
    with pytest.raises(KeyError):
        m.inc("hermes_nope")
    with pytest.raises(KeyError):
        m.inc("hermes_http_errors_total", {"error_code": "X"})                       # missing a label
    with pytest.raises(KeyError):
        m.inc("hermes_http_errors_total", {"error_code": "X", "status": 1, "extra": "y"})
    with pytest.raises(TypeError):
        m.inc("hermes_http_requests_in_flight")
    with pytest.raises(TypeError):
        m.observe("hermes_http_errors_total", 1, {"error_code": "X", "status": 1})


def test_series_are_capped_and_the_overflow_is_counted_not_stored():
    m = Metrics()
    for i in range(MAX_SERIES_PER_METRIC + 50):
        m.inc("hermes_http_errors_total", {"error_code": f"C{i}", "status": 400})
    assert len(m.snapshot()["counters"]["hermes_http_errors_total"]) == MAX_SERIES_PER_METRIC
    assert m.counter_value("hermes_metrics_dropped_series_total") == 50
    m.inc("hermes_http_errors_total", {"error_code": "C0", "status": 400})            # an existing series still counts
    assert m.counter_value("hermes_http_errors_total", {"error_code": "C0", "status": 400}) == 2


def test_label_values_are_truncated_and_escaped_in_the_output():
    m = Metrics()
    m.inc("hermes_http_errors_total", {"error_code": 'a"b\\c\nd' + "x" * 500, "status": 400})
    text = m.render_prometheus()
    line = [ln for ln in text.splitlines() if ln.startswith("hermes_http_errors_total{")][0]
    assert '\\"' in line and "\\\\" in line and "\\n" in line and "\n" not in line and len(line) < 200


def test_prometheus_text_is_well_formed():
    m = Metrics()
    m.inc("hermes_http_requests_total", {"method": "GET", "route": "/me", "status": 200})
    m.observe("hermes_http_request_duration_seconds", 0.3, {"method": "GET", "route": "/me"})
    text = m.render_prometheus()
    declared = set(re.findall(r"^# TYPE (\S+) (\w+)$", text, re.M))
    assert declared == {(n, s.kind) for n, s in CATALOG.items()}
    assert 'hermes_http_request_duration_seconds_bucket{method="GET",route="/me",le="0.5"} 1' in text
    assert 'hermes_http_request_duration_seconds_bucket{method="GET",route="/me",le="0.25"} 0' in text
    assert 'hermes_http_request_duration_seconds_bucket{method="GET",route="/me",le="+Inf"} 1' in text
    assert 'hermes_http_request_duration_seconds_count{method="GET",route="/me"} 1' in text
    sample = re.compile(r'^[a-z_]+(\{[^}]*\})? -?\d+(\.\d+)?$')
    assert all(sample.match(ln) for ln in text.splitlines() if not ln.startswith("#")), text
    assert text.endswith("\n")


def test_histogram_buckets_are_cumulative():
    m = Metrics()
    for v in (0.001, 0.02, 0.02, 20):
        m.observe("hermes_http_request_duration_seconds", v, {"method": "GET", "route": "/a"})
    b = m.snapshot()["histograms"]["hermes_http_request_duration_seconds"][0]["buckets"]
    counts = list(b.values())
    assert counts == sorted(counts) and counts[0] == 1 and counts[-1] == 3        # 20 s is only in +Inf


def test_an_unlabelled_counter_always_has_a_value_even_before_it_is_used():
    assert "hermes_idempotent_replays_total 0" in Metrics().render_prometheus()


def test_method_label_collapses_unknown_methods():
    assert mx.method_label("GET") == "GET" and mx.method_label("BREW") == "OTHER" and mx.method_label("get") == "OTHER"


def test_metrics_are_safe_to_update_from_many_threads():
    import threading
    m = Metrics()
    def work():
        for _ in range(500):
            m.inc("hermes_http_errors_total", {"error_code": "X", "status": 400})
            m.observe("hermes_http_request_duration_seconds", 0.01, {"method": "GET", "route": "/a"})
    threads = [threading.Thread(target=work) for _ in range(8)]
    [t.start() for t in threads]; [t.join() for t in threads]
    assert m.counter_value("hermes_http_errors_total", {"error_code": "X", "status": 400}) == 4000
    assert m.snapshot()["histograms"]["hermes_http_request_duration_seconds"][0]["count"] == 4000


# ======================= the endpoint =======================
@pytest.mark.parametrize("role, status", [(None, 401), ("viewer", 403), ("analyst", 403), ("approver", 403),
                                          ("auditor", 200), ("admin", 200)])
def test_only_auditors_and_admins_may_read_metrics(env, role, status):
    assert env.get("/metrics", role).status_code == status


def test_prometheus_is_the_default_format_and_json_is_available(env):
    r = scrape(env)
    assert r.headers["content-type"].startswith("text/plain; version=0.0.4") and "# HELP hermes_http_requests_total" in r.text
    data = scrape(env, format="json").json()
    assert set(data) == {"counters", "gauges", "histograms"} and "hermes_http_requests_total" in data["counters"]
    assert env.get("/metrics", "auditor", params={"format": "xml"}).status_code == 422


def test_the_scrape_itself_is_never_cached(env):
    assert scrape(env).headers["Cache-Control"] == "no-store"


def test_runtime_gauges_are_filled_in_at_scrape_time(env):
    text = scrape(env).text
    assert "hermes_http_requests_in_flight 1" in text                          # the scrape itself
    assert re.search(r"hermes_process_uptime_seconds \d", text)
    assert 'hermes_build_info{version="0.1.0",schema_version="2"} 1' in text


# ======================= request, error and latency counts =======================
def test_every_request_is_counted_by_method_route_template_and_status(env):
    env.get("/products", "viewer")
    env.get("/products", "viewer")
    env.get("/products/1/decision", "viewer")                                  # 404 (no such product)
    assert counter(env, "hermes_http_requests_total", method="GET", route="/products", status=200) == 2
    assert counter(env, "hermes_http_requests_total", method="GET", route="/products/{product_id}/decision", status=404) == 1


def test_latency_is_recorded_per_route(env):
    for _ in range(3):
        env.get("/products", "viewer")
    hist = {tuple(s["labels"].values()): s for s in
            env.app.state.metrics.snapshot()["histograms"]["hermes_http_request_duration_seconds"]}
    assert hist[("GET", "/products")]["count"] == 3 and hist[("GET", "/products")]["sum"] > 0


def test_errors_are_counted_by_stable_code_and_status(env):
    env.get("/products")                                                       # AUTH_REQUIRED
    env.get("/products", "viewer", params={"bogus": 1})                        # fine
    env.post("/products", "viewer", json=env.product_body())                   # FORBIDDEN
    env.post("/products", "approver", json={"name": 1})                        # VALIDATION_ERROR
    assert counter(env, "hermes_http_errors_total", error_code="AUTH_REQUIRED", status=401) == 1
    assert counter(env, "hermes_http_errors_total", error_code="FORBIDDEN", status=403) == 1
    assert counter(env, "hermes_http_errors_total", error_code="VALIDATION_ERROR", status=422) == 1
    assert env.app.state.metrics.counter_total("hermes_http_errors_total") == 3


def test_a_server_error_is_counted_as_one(tmp_path):
    env = Env(raise_server_exceptions=False)
    env.app.add_api_route("/boom", lambda: 1 / 0, methods=["GET"])
    from app.hardening import policy
    policy.ROUTE_POLICY[("GET", "/boom")] = policy.SELF_READ
    try:
        assert env.get("/boom", "viewer").status_code == 500
    finally:
        del policy.ROUTE_POLICY[("GET", "/boom")]
    assert counter(env, "hermes_http_errors_total", error_code="INTERNAL_ERROR", status=500) == 1
    assert counter(env, "hermes_security_events_total", event_type="SERVER_ERROR") == 1


def test_security_events_are_counted_by_type(env):
    env.get("/products")                                                       # AUTH_FAILED
    env.get("/products", headers={"Authorization": "Bearer hpk_" + "x" * 43})  # AUTH_FAILED
    env.post("/products", "viewer", json=env.product_body())                   # ACCESS_DENIED
    assert counter(env, "hermes_security_events_total", event_type="AUTH_FAILED") == 2
    assert counter(env, "hermes_security_events_total", event_type="ACCESS_DENIED") == 1


def test_a_missing_record_on_a_read_is_not_a_security_event_here_either(env):
    env.get("/products/9999/decision", "viewer")
    assert counter(env, "hermes_http_errors_total", error_code="NOT_FOUND", status=404) == 1
    assert env.app.state.metrics.counter_total("hermes_security_events_total") == 0


def test_random_paths_cannot_blow_up_the_number_of_series(env):
    before = len(env.app.state.metrics.snapshot()["counters"]["hermes_http_requests_total"])
    for i in range(200):
        env.get(f"/random/{i}/attack-{i}", "viewer")
    routes = {s["labels"]["route"] for s in env.app.state.metrics.snapshot()["counters"]["hermes_http_requests_total"]}
    assert "(unmatched)" in routes and not any("attack" in r for r in routes)
    after = len(env.app.state.metrics.snapshot()["counters"]["hermes_http_requests_total"])
    assert after - before <= 1


def test_odd_http_methods_share_one_label(env):
    env.client.request("BREW", "/products", headers=env.headers("viewer"))
    methods = {s["labels"]["method"] for s in env.app.state.metrics.snapshot()["counters"]["hermes_http_requests_total"]}
    assert "OTHER" in methods and "BREW" not in methods


def test_no_label_ever_contains_a_person_a_key_a_product_id_or_a_url(env):
    pid = env.make_product("SecretProduct")
    env.get(f"/products/{pid}/decision?x=1", "viewer", headers={"X-Request-ID": "visible-correlation-id"})
    text = scrape(env).text
    for forbidden in ("SecretProduct", "Approver One", "Viewer One", env.keys["viewer"], "visible-correlation-id",
                      f"/products/{pid}/", "x=1"):
        assert forbidden not in text


# ======================= approval / rejection counts =======================
def draft_ready(env, **evidence):
    pid = env.make_product()
    d = env.make_draft(pid)
    env.add_draft_evidence(d, **evidence)
    return pid, d


def test_an_approved_draft_is_counted_once(env):
    pid, d = draft_ready(env)
    assert env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(2)).status_code == 200
    assert counter(env, "hermes_decisions_total", kind="draft", outcome="approved") == 1
    assert env.app.state.metrics.counter_total("hermes_decisions_total") == 1


def test_a_rejected_draft_is_counted_as_rejected(env):
    pid, d = draft_ready(env)
    r = env.post(f"/drafts/{d}/reject", "approver", json={"reviewer": "Approver One"})
    assert r.status_code == 200
    assert counter(env, "hermes_decisions_total", kind="draft", outcome="rejected") == 1


def test_a_business_rule_refusal_is_counted_as_refused(env):
    pid, d = draft_ready(env, **BLOCK_EV)
    r = env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(2))
    assert r.status_code == 409 and r.json()["error"]["code"] == "EVIDENCE_BLOCKED"
    assert counter(env, "hermes_decisions_total", kind="draft", outcome="refused") == 1
    assert counter(env, "hermes_decisions_total", kind="draft", outcome="approved") == 0


def test_a_bad_confirmation_phrase_is_a_refusal_but_bad_credentials_are_not(env):
    pid, d = draft_ready(env)
    assert env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(7)).status_code == 422
    assert env.post(f"/drafts/{d}/approve", "viewer", json=env.approve_body(2)).status_code == 403     # not a workflow decision
    assert env.post(f"/drafts/{d}/approve", json=env.approve_body(2)).status_code == 401
    assert counter(env, "hermes_decisions_total", kind="draft", outcome="refused") == 1


def test_an_idempotent_replay_is_not_counted_as_a_second_decision(env):
    pid, d = draft_ready(env)
    headers = {"Idempotency-Key": "approve-once-0001"}
    first = env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(2), headers=headers)
    again = env.post(f"/drafts/{d}/approve", "approver", json=env.approve_body(2), headers=headers)
    assert first.status_code == again.status_code == 200 and again.headers["Idempotent-Replay"] == "true"
    assert counter(env, "hermes_decisions_total", kind="draft", outcome="approved") == 1
    assert counter(env, "hermes_idempotent_replays_total") == 1


def test_reviews_and_proposals_are_counted_under_their_own_kind(env):
    pid = env.make_product()
    first = env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body()).json()
    assert env.post(f"/reviews/{first['id']}/reject", "approver", json={"reviewer": ACTORS["approver"]}).status_code == 200
    second = env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body(**WARN_EV)).json()
    done = env.post(f"/reviews/{second['id']}/approve", "approver",
                    json=env.approve_body(2, acknowledge_warnings=True, revision=REVISION))
    assert done.status_code == 200, done.text
    other = env.make_product("Proposal product")                   # after a revision the same evidence is "need more evidence"
    evidence = env.post(f"/products/{other}/evidence", "analyst", json=copy.deepcopy(EVIDENCE)).json()["evidence_id"]
    analysis = env.post(f"/evidence/{evidence}/analyze", "analyst").json()["id"]
    proposal = env.post(f"/analyses/{analysis}/propose", "analyst").json()["id"]
    assert env.post(f"/proposals/{proposal}/approve", "approver", json=env.approve_body(2)).status_code == 200

    assert counter(env, "hermes_decisions_total", kind="review", outcome="rejected") == 1
    assert counter(env, "hermes_decisions_total", kind="review", outcome="approved") == 1
    assert counter(env, "hermes_decisions_total", kind="proposal", outcome="approved") == 1
    assert env.app.state.metrics.counter_total("hermes_decisions_total") == 3


def test_every_approve_or_reject_route_is_in_the_decision_table_and_nothing_else_is():
    """A new endpoint that needs decision:approve must be counted: this fails until it is added to DECISION_ROUTES."""
    gated = {route for route, perm in ROUTE_POLICY.items() if perm == DECISION_APPROVE}
    assert set(DECISION_ROUTES) == gated
    assert {outcome for _, outcome in DECISION_ROUTES.values()} == {"approved", "rejected"}
    assert {kind for kind, _ in DECISION_ROUTES.values()} == {"draft", "review", "proposal"}


# ======================= validation status counts =======================
@pytest.mark.parametrize("over, expected", [({}, "VALID"), (WARN_EV, "WARNING"), (BLOCK_EV, "BLOCKED")])
def test_draft_evidence_validation_statuses_are_counted(env, over, expected):
    pid = env.make_product()
    d = env.make_draft(pid)
    r = env.add_draft_evidence(d, **over)
    assert r["validation_status"] == expected
    assert counter(env, "hermes_evidence_validation_total", source="draft_evidence", status=expected) == 1
    assert env.app.state.metrics.counter_total("hermes_evidence_validation_total") == 1


def test_review_validation_statuses_are_counted_separately_from_draft_evidence(env):
    pid = env.make_product()
    r = env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body())
    assert r.status_code == 201
    status = r.json()["validation_status"]
    assert counter(env, "hermes_evidence_validation_total", source="review", status=status) == 1
    assert counter(env, "hermes_evidence_validation_total", source="draft_evidence", status=status) == 0


def test_a_rejected_request_does_not_count_as_a_validation_outcome(env):
    pid = env.make_product()
    d = env.make_draft(pid)
    assert env.post(f"/drafts/{d}/evidence", "viewer", json={}).status_code == 403
    assert env.post(f"/drafts/{d}/evidence", "analyst", json={"not": "evidence"}).status_code == 422
    assert env.app.state.metrics.counter_total("hermes_evidence_validation_total") == 0


def test_a_replayed_evidence_submission_is_counted_once(env):
    pid = env.make_product()
    d = env.make_draft(pid)
    headers = {"Idempotency-Key": "evidence-once-001"}
    from test_evidence_validation import GOOD
    for _ in range(2):
        assert env.post(f"/drafts/{d}/evidence", "analyst", json=GOOD, headers=headers).status_code == 201
    assert env.app.state.metrics.counter_total("hermes_evidence_validation_total") == 1


# ======================= rate-limit events =======================
def test_every_rate_limited_request_is_counted_even_though_security_events_are_deduplicated():
    env = Env(rate_limit_per_minute=2, rate_limiter=InMemoryRateLimiter())
    for _ in range(10):
        env.get("/products", "viewer")
    assert counter(env, "hermes_rate_limit_events_total", scope="read") == 8
    assert len([e for e in env.ops.list_events() if e["event_type"] == "RATE_LIMITED"]) == 1      # one per minute per key


def test_write_and_failed_login_limits_have_their_own_scope():
    env = Env(rate_limit_writes_per_minute=1, auth_fail_limit_per_minute=2, rate_limiter=InMemoryRateLimiter())
    for _ in range(3):
        env.post("/products", "approver", json=env.product_body())
    for _ in range(5):
        env.get("/products")                                                     # failed logins
    assert counter(env, "hermes_rate_limit_events_total", scope="write") == 2
    assert counter(env, "hermes_rate_limit_events_total", scope="auth_failures") == 3
    assert counter(env, "hermes_http_errors_total", error_code="RATE_LIMITED", status=429) == 5


def test_rate_limit_scope_helper():
    assert mx.rate_limit_scope({"scope": "auth_failures"}) == "auth_failures"
    assert mx.rate_limit_scope({"bucket": "write", "limit": 5}) == "write"
    assert mx.rate_limit_scope({}) == "other" and mx.rate_limit_scope({"bucket": "../etc"}) == "other"


# ======================= probes are reports, not errors =======================
def test_a_failing_readiness_probe_is_not_an_error_in_the_error_counters(env):
    assert env.get("/health/ready").status_code == 503                         # not started: no lifespan
    assert counter(env, "hermes_http_requests_total", method="GET", route="/health/ready", status=503) == 1
    assert env.app.state.metrics.counter_total("hermes_http_errors_total") == 0
    assert env.app.state.metrics.counter_total("hermes_security_events_total") == 0
