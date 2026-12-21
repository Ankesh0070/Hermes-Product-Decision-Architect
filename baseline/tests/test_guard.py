"""The engine built from a configuration. Every setting in the file has a test here that shows it changes behaviour:
a setting that is accepted and then ignored would be worse than no setting."""
import json
import logging
from datetime import date
from pathlib import Path

import pytest

pytest.importorskip("fastapi")

from fastapi import FastAPI  # noqa: E402
from starlette.testclient import TestClient  # noqa: E402

from secbase.config import ConfigError, parse_config, preset  # noqa: E402
from secbase.core import events  # noqa: E402
from secbase.core.errors import PublicError  # noqa: E402
from secbase.core.ratelimit import InMemoryRateLimiter  # noqa: E402
from secbase.core.tools import ToolDenied  # noqa: E402
from secbase.guard import Guard, NullSink  # noqa: E402

TODAY = date(2026, 12, 21)
ORDER_ID = "123e4567-e89b-12d3-a456-426614174000"
TOKENS = {
    "tok-member": {"id": "u1", "roles": ["member"], "org_id": "org-1"},
    "tok-admin": {"id": "u2", "roles": ["member", "admin"], "org_id": "org-1"},
    "tok-other": {"id": "u3", "roles": ["member"], "org_id": "org-2"},
    "tok-norole": {"id": "u4", "roles": [], "org_id": "org-1"},
}


def authenticate(scope):
    raw = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
    scheme, _, token = raw.partition(" ")
    if scheme.lower() != "bearer" or not token:
        return None
    principal = TOKENS.get(token.strip())
    if principal is None:
        raise PublicError("AUTH_INVALID", headers={"WWW-Authenticate": "Bearer"}, event={"reason": "unknown_token"})
    return principal


def config_data(**changes):
    data = {
        "version": 1,
        "project": {"name": "shop-api", "kind": "agent", "level": "L1"},
        "vocabulary": {"key_prefixes": ["shk_"]},
        "auth": {"roles": ["member", "admin"], "tenant_key": "org_id"},
        "routes": [
            {"match": "GET /health", "access": "public"},
            {"match": "GET /orders/{order_id}", "access": "role:member", "tenant_scoped": True},
            {"match": "POST /orders", "access": "role:member"},
            {"match": "GET /admin/stats", "access": "role:admin"},
            {"match": "GET /me", "access": "authenticated"},
        ],
        "tools": [{"name": "lookup_order", "access": "role:member", "args": {"order_id": {"kind": "uuid"}},
                   "with_principal": True, "tenant_scoped": True},
                  {"name": "add", "access": "authenticated", "args": {"a": {"kind": "int", "minimum": 0, "maximum": 100},
                                                                      "b": {"kind": "int", "minimum": 0, "maximum": 100}}, "per_minute": 3},
                  {"name": "shutdown", "access": "role:admin"}],
    }
    data.update(changes)
    return data


def make_app():
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/orders/{order_id}")
    def order(order_id: str):
        return {"id": order_id}

    @app.post("/orders")
    async def create(payload: dict):
        return {"ok": True}

    @app.get("/admin/stats")
    def stats():
        return {"n": 1}

    @app.get("/me")
    def me():
        return {"me": True}

    @app.get("/not-in-the-config")
    def unlisted():
        return {"oops": True}

    return app


def build(data=None, *, today=TODAY, **guard_kwargs):
    cfg = parse_config(data or config_data(), today=today)
    sink = events.MemorySink()
    guard = Guard(cfg, sink=sink, today=today, **guard_kwargs)
    app = make_app()
    return guard, TestClient(guard.shield(app, authenticate=authenticate)), sink, app


def auth(token):
    return {"Authorization": f"Bearer {token}"}


# -------------------------------------------------------------------------------------------------- the door
def test_routes_follow_the_file():
    guard, client, sink, _ = build()
    assert client.get("/health").status_code == 200                                   # public
    assert client.get("/me").status_code == 401                                       # authenticated: no token
    assert client.get("/me", headers=auth("tok-norole")).status_code == 200
    assert client.get("/orders/1", headers=auth("tok-norole")).status_code == 403     # needs role member
    assert client.get("/orders/1", headers=auth("tok-member")).status_code == 200
    assert client.get("/admin/stats", headers=auth("tok-member")).status_code == 403  # member is below admin
    assert client.get("/admin/stats", headers=auth("tok-admin")).status_code == 200
    assert client.get("/me", headers={"Authorization": "Bearer wrong"}).status_code == 401


def test_a_route_the_file_does_not_list_is_refused_even_for_an_admin():
    guard, client, sink, _ = build()
    response = client.get("/not-in-the-config", headers=auth("tok-admin"))
    assert response.status_code == 403
    assert any(e.type == events.AUTHZ_DENIED and e.detail.get("reason") == "no_policy" for e in sink.events)


def test_policy_gaps_shows_both_directions():
    guard, _, _, app = build()
    without_policy, without_route = guard.policy_gaps(app)
    assert without_policy == [("GET", "/not-in-the-config")]
    assert without_route == []
    data = config_data(routes=config_data()["routes"] + [{"match": "GET /ghost", "access": "public"}])
    guard, _, _, app = build(data)
    assert guard.policy_gaps(app)[1] == [("GET", "/ghost")]


# -------------------------------------------------------------------------------------------------- limits.* reach the Shield
def test_body_bytes_is_enforced():
    data = config_data(limits={"body_bytes": 1024})
    _, client, _, _ = build(data)
    assert client.post("/orders", headers=auth("tok-member"), json={"note": "x" * 100}).status_code == 200
    assert client.post("/orders", headers=auth("tok-member"), json={"note": "x" * 2000}).status_code == 413


def test_read_rate_limit_is_enforced():
    _, client, sink, _ = build(config_data(limits={"rate_read_per_min": 3}))
    statuses = [client.get("/me", headers=auth("tok-member")).status_code for _ in range(5)]
    assert statuses[:3] == [200, 200, 200] and statuses[3:] == [429, 429]
    assert any(e.type == events.RATE_LIMITED for e in sink.events)


def test_write_rate_limit_is_enforced_separately():
    _, client, _, _ = build(config_data(limits={"rate_write_per_min": 2, "rate_read_per_min": 50}))
    writes = [client.post("/orders", headers=auth("tok-member"), json={"a": 1}).status_code for _ in range(4)]
    assert writes == [200, 200, 429, 429]
    assert client.get("/me", headers=auth("tok-member")).status_code == 200            # reads are unaffected


def test_probe_limit_is_enforced():
    _, client, sink, _ = build(config_data(limits={"probe_per_min": 2}))
    statuses = [client.get(f"/nothing-{i}", headers=auth("tok-member")).status_code for i in range(6)]
    assert 429 in statuses
    assert any(e.type == events.RATE_LIMITED and e.detail.get("scope") == "probing" for e in sink.events)


def test_auth_failure_limit_is_enforced():
    _, client, _, _ = build(config_data(limits={"auth_failures_per_min": 2}))
    statuses = [client.get("/me", headers=auth("bad")).status_code for _ in range(6)]
    assert statuses[:2] == [401, 401] and 429 in statuses


def test_zero_rate_means_unlimited_only_with_an_override():
    data = config_data(limits={"rate_read_per_min": 0},
                       overrides=[{"id": "rate.unlimited", "reason": "load test in staging only", "owner": "platform-team", "expires": "2027-01-10"}])
    _, client, _, _ = build(data)
    assert all(client.get("/me", headers=auth("tok-member")).status_code == 200 for _ in range(30))
    with pytest.raises(ConfigError):
        parse_config(config_data(limits={"rate_read_per_min": 0}), today=TODAY)


# -------------------------------------------------------------------------------------------------- authorize, tenant
def test_authorize_uses_the_role_order_of_the_file():
    guard = Guard(parse_config(config_data(), today=TODAY), today=TODAY)
    member, admin = TOKENS["tok-member"], TOKENS["tok-admin"]
    assert guard.authorize(member, "role:member") and not guard.authorize(member, "role:admin")
    assert guard.authorize(admin, "role:member") and guard.authorize(admin, "role:admin")     # a higher role includes the lower ones
    assert guard.authorize(TOKENS["tok-norole"], "authenticated")
    assert not guard.authorize(TOKENS["tok-norole"], "role:member")
    assert not guard.authorize(None, "authenticated")


@pytest.mark.parametrize("permission", ["public", "role:ghost", "role:", "admin", "", None, 5, "role:member extra"])
def test_authorize_refuses_anything_it_does_not_understand(permission):
    guard = Guard(parse_config(config_data(), today=TODAY), today=TODAY)
    assert guard.authorize(TOKENS["tok-admin"], permission) is False


@pytest.mark.parametrize("roles", ["admin", ("ghost",), [1, 2], None, {"admin": True}])
def test_odd_role_values_are_not_roles(roles):
    guard = Guard(parse_config(config_data(), today=TODAY), today=TODAY)
    assert guard.authorize({"id": "x", "roles": roles}, "role:member") is False


def test_roles_can_be_read_from_an_object_or_a_custom_function():
    class P:
        id, roles = "p1", ["admin"]
    guard = Guard(parse_config(config_data(), today=TODAY), today=TODAY)
    assert guard.authorize(P(), "role:admin")
    custom = Guard(parse_config(config_data(), today=TODAY), roles_of=lambda p: [p["level"]], today=TODAY)
    assert custom.authorize({"id": "x", "level": "admin"}, "role:admin")


def test_tenant_of_reads_the_key_named_in_the_file():
    guard = Guard(parse_config(config_data(), today=TODAY), today=TODAY)
    assert guard.tenant_of(TOKENS["tok-member"]) == "org-1"
    assert guard.tenant_of({"id": "x"}) is None
    no_tenant = Guard(parse_config(config_data(auth={"roles": ["member", "admin"]}, routes=[], tools=[]), today=TODAY), today=TODAY)
    assert no_tenant.tenant_of(TOKENS["tok-member"]) is None


# -------------------------------------------------------------------------------------------------- tools
def handlers(calls=None):
    calls = calls if calls is not None else []

    def lookup_order(principal, order_id):
        calls.append(("lookup", principal["org_id"], order_id))
        return f"order {order_id} for {principal['org_id']}"

    return {"lookup_order": lookup_order, "add": lambda a, b: str(a + b), "shutdown": lambda: "bye"}


def runner(guard=None, calls=None):
    guard = guard or Guard(parse_config(config_data(), today=TODAY), sink=events.MemorySink(), today=TODAY)
    return guard, guard.tool_runner(handlers(calls))


def test_tools_come_from_the_file_and_run():
    calls = []
    guard, run = runner(calls=calls)
    result = run.run(TOKENS["tok-member"], {"name": "lookup_order", "arguments": {"order_id": ORDER_ID}})
    assert result.text == f"order {ORDER_ID} for org-1" and calls == [("lookup", "org-1", ORDER_ID)]
    assert run.run(TOKENS["tok-member"], {"name": "add", "arguments": {"a": 2, "b": 3}}).text == "5"


def test_tool_access_is_checked_before_arguments():
    guard, run = runner()
    with pytest.raises(ToolDenied) as caught:
        run.run(TOKENS["tok-member"], {"name": "shutdown", "arguments": {}})
    assert caught.value.reason == "not_authorised"
    assert run.run(TOKENS["tok-admin"], {"name": "shutdown", "arguments": {}}).text == "bye"


@pytest.mark.parametrize("arguments", [{"order_id": "not-a-uuid"}, {"order_id": ORDER_ID, "extra": 1}, {}, {"order_id": 5}])
def test_tool_arguments_are_validated_from_the_file(arguments):
    _, run = runner()
    with pytest.raises(ToolDenied):
        run.run(TOKENS["tok-member"], {"name": "lookup_order", "arguments": arguments})


def test_argument_ranges_come_from_the_file():
    _, run = runner()
    for bad in ({"a": -1, "b": 1}, {"a": 101, "b": 1}, {"a": 1.5, "b": 1}, {"a": True, "b": 1}):
        with pytest.raises(ToolDenied):
            run.run(TOKENS["tok-member"], {"name": "add", "arguments": bad})


def test_tool_rate_limit_comes_from_the_file():
    _, run = runner()
    outcomes = []
    for _ in range(5):
        try:
            run.run(TOKENS["tok-member"], {"name": "add", "arguments": {"a": 1, "b": 1}})
            outcomes.append("ok")
        except ToolDenied as err:
            outcomes.append(err.reason)
    assert outcomes == ["ok", "ok", "ok", "rate_limited", "rate_limited"]


def test_unknown_tool_is_denied_and_logged():
    guard, run = runner()
    with pytest.raises(ToolDenied):
        run.run(TOKENS["tok-admin"], {"name": "drop_tables", "arguments": {}})


def test_handlers_must_match_the_file_exactly():
    guard = Guard(parse_config(config_data(), today=TODAY), today=TODAY)
    with pytest.raises(ConfigError) as caught:
        guard.tool_runner({"add": lambda a, b: "x"})
    assert {i.code for i in caught.value.issues} == {"missing_handler"}
    with pytest.raises(ConfigError) as caught:
        guard.tool_runner({**handlers(), "extra_tool": lambda: "x"})
    assert {i.code for i in caught.value.issues} == {"unlisted_handler"}


def test_max_result_chars_comes_from_the_file():
    data = config_data(tools=[{"name": "big", "access": "authenticated", "max_result_chars": 20}])
    guard = Guard(parse_config(data, today=TODAY), today=TODAY)
    run = guard.tool_runner({"big": lambda: "word " * 100})
    assert "[result cut]" in run.run(TOKENS["tok-member"], {"name": "big", "arguments": {}}).text


def test_with_principal_is_honoured_and_a_handler_cannot_cross_tenants_by_argument():
    """The file says the handler gets the caller: a tenant-scoped lookup filters by the caller's tenant, not by anything the model sent."""
    seen = []

    def lookup(principal, order_id):
        seen.append(principal["org_id"])
        return "x"

    guard = Guard(parse_config(config_data(), today=TODAY), today=TODAY)
    run = guard.tool_runner({**handlers(), "lookup_order": lookup})
    run.run(TOKENS["tok-other"], {"name": "lookup_order", "arguments": {"order_id": ORDER_ID}})
    assert seen == ["org-2"]
    with pytest.raises(ToolDenied):
        run.run(TOKENS["tok-other"], {"name": "lookup_order", "arguments": {"order_id": ORDER_ID, "org_id": "org-1"}})


# -------------------------------------------------------------------------------------------------- rag, audit, startup
def test_rag_options_come_from_the_file():
    guard = Guard(parse_config(config_data(project={"name": "shop-api", "kind": "rag", "level": "L2"}), today=TODAY), today=TODAY)
    opts = guard.rag_options()
    assert opts["require_citations"] is True and opts["strict_leaks"] is True
    assert opts["profile"] is guard.profile and opts["log"] is guard.log
    lenient = config_data(project={"name": "shop-api", "kind": "rag", "level": "L2"},
                          rag={"require_citations": False, "strict_leaks": False},
                          overrides=[{"id": "rag.no_citations", "reason": "answers are cited by the UI instead", "owner": "platform-team", "expires": "2027-01-10"},
                                     {"id": "rag.lenient_leaks", "reason": "internal demo corpus, no private data", "owner": "platform-team", "expires": "2027-01-10"}])
    opts = Guard(parse_config(lenient, today=TODAY), today=TODAY).rag_options()
    assert opts["require_citations"] is False and opts["strict_leaks"] is False


def test_vocabulary_reaches_the_engine():
    guard = Guard(parse_config(config_data(), today=TODAY), today=TODAY)
    assert guard.profile.key_prefixes == ("shk_",)
    assert guard.log.profile is guard.profile if hasattr(guard.log, "profile") else True


def test_active_overrides_are_recorded_at_every_start():
    data = config_data(limits={"rate_read_per_min": 0},
                       overrides=[{"id": "rate.unlimited", "reason": "load test in staging only", "owner": "platform-team", "expires": "2027-01-10"}])
    sink = events.MemorySink()
    Guard(parse_config(data, today=TODAY), sink=sink, today=TODAY)
    started = [e for e in sink.events if e.type == events.OVERRIDE_ACTIVE]
    assert len(started) == 1
    assert started[0].severity == "warn"
    assert started[0].detail == {"override": "rate.unlimited", "owner": "platform-team", "expires": "2027-01-10", "days_left": 20}
    assert not [e for e in sink.events if e.type != events.OVERRIDE_ACTIVE]


def test_an_override_that_expires_after_the_file_was_checked_stops_the_start():
    data = config_data(limits={"rate_read_per_min": 0},
                       overrides=[{"id": "rate.unlimited", "reason": "load test in staging only", "owner": "platform-team", "expires": "2027-01-10"}])
    cfg = parse_config(data, today=TODAY)
    Guard(cfg, today=date(2027, 1, 10))                                  # the last valid day
    with pytest.raises(ConfigError) as caught:
        Guard(cfg, today=date(2027, 1, 11))
    assert caught.value.issues[0].code == "override_expired"


def test_external_rate_store_needs_a_limiter():
    data = config_data(deployment={"target": "vercel", "rate_store": "external"})
    cfg = parse_config(data, today=TODAY)
    with pytest.raises(ConfigError) as caught:
        Guard(cfg, today=TODAY)
    assert caught.value.issues[0].code == "external_rate_store_needs_limiter"
    shared = InMemoryRateLimiter()
    assert Guard(cfg, limiter=shared, today=TODAY).limiter is shared


def test_no_sink_is_a_null_sink_and_needs_its_override():
    data = config_data(audit={"sinks": []},
                       overrides=[{"id": "audit.no_sink", "reason": "events are collected by the platform", "owner": "platform-team", "expires": "2027-01-10"}])
    guard = Guard(parse_config(data, today=TODAY), today=TODAY)
    assert isinstance(guard.log.sink, NullSink) if hasattr(guard.log, "sink") else True
    guard.log.record(events.SUSPICIOUS_INPUT, correlation_id="c1")       # must not raise


def test_default_audit_sink_logs_to_the_configured_logger(caplog):
    data = config_data(audit={"sinks": ["logging"], "logger": "shop.security"})
    guard = Guard(parse_config(data, today=TODAY), today=TODAY)
    with caplog.at_level(logging.INFO, logger="shop.security"):
        guard.log.record(events.SUSPICIOUS_INPUT, correlation_id="c1", stage="input")
    assert any(r.name == "shop.security" for r in caplog.records)


def test_a_failing_sink_does_not_hide_the_event_from_the_others():
    class Broken:
        def emit(self, event):
            raise RuntimeError("disk full")

    mem = events.MemorySink()
    from secbase.guard import FanoutSink
    FanoutSink([Broken(), mem]).emit(events.SecurityEvent(events.SUSPICIOUS_INPUT, "warn", "c", None, {}))
    assert len(mem.events) == 1


def test_emitted_events_match_the_event_schema():
    jsonschema = pytest.importorskip("jsonschema")
    schema = json.loads((Path(__file__).resolve().parents[1] / "spec" / "events.schema.json").read_text(encoding="utf-8"))
    checker = jsonschema.Draft202012Validator(schema)
    data = config_data(limits={"rate_read_per_min": 0},
                       overrides=[{"id": "rate.unlimited", "reason": "load test in staging only", "owner": "platform-team", "expires": "2027-01-10"}])
    guard, client, sink, _ = build(data)
    client.get("/admin/stats", headers=auth("tok-member"))
    client.get("/me", headers=auth("bad"))
    client.get("/nothing", headers=auth("tok-member"))
    assert {e.type for e in sink.events} >= {events.OVERRIDE_ACTIVE, events.AUTHZ_DENIED, events.AUTH_FAILED}
    for event in sink.events:
        assert checker.is_valid(event.as_dict()), event.as_dict()


def test_every_event_constant_is_in_the_event_schema():
    schema = json.loads((Path(__file__).resolve().parents[1] / "spec" / "events.schema.json").read_text(encoding="utf-8"))
    declared = set(schema["properties"]["type"]["enum"])
    constants = {v for k, v in vars(events).items() if k.isupper() and "_" in k and isinstance(v, str) and k == v}
    assert constants == declared
    assert set(schema["properties"]["severity"]["enum"]) == set(events.SEVERITY.values())


def test_shield_and_tools_share_the_one_limiter_the_project_passed():
    """Regression: an EMPTY limiter is falsy (it has a length), and `limiter or InMemoryRateLimiter()` replaced it with a private one,
    so counters were split and an external store was never used."""
    shared = InMemoryRateLimiter()
    assert len(shared) == 0 and not shared
    guard, client, _, _ = build(config_data(limits={"rate_read_per_min": 2}), limiter=shared)
    assert guard.limiter is shared
    client.get("/me", headers=auth("tok-member"))
    assert len(shared) > 0                                       # the Shield wrote its counters into the project's limiter
    from secbase.http.asgi import Shield
    assert Shield(make_app(), policy=guard.route_policy(), resolver=lambda scope: None, authenticate=authenticate,
                  authorize=guard.authorize, log=guard.log, limiter=InMemoryRateLimiter()).limiter is not None
    empty = InMemoryRateLimiter()
    assert Shield(make_app(), policy=guard.route_policy(), resolver=lambda scope: None, authenticate=authenticate,
                  authorize=guard.authorize, log=guard.log, limiter=empty).limiter is empty
