"""Authentication: keys, settings, fail-closed behaviour, and the actor binding on approvals."""
import copy
import json
from datetime import datetime, timedelta, timezone

import pytest
from fastapi.testclient import TestClient

from app.api import create_app
from app.hardening import auth as auth_mod
from app.hardening import keytool
from app.hardening.auth import KEY_PREFIX, KeyStore, generate_key, hash_key
from app.hardening.policy import ROLE_PERMISSIONS
from app.hardening.settings import ConfigError, Settings
from conftest import EVIDENCE
from hardening_support import ACTORS, REVISION, Env


def entry(key_id="alice", role="approver", key=None, **extra):
    key = key or generate_key()
    return {"id": key_id, "actor": extra.pop("actor", "Alice"), "role": role, "sha256": hash_key(key), **extra}, key


# ======================= keys =======================
def test_generated_keys_are_prefixed_long_random_and_unique():
    keys = {generate_key() for _ in range(50)}
    assert len(keys) == 50
    assert all(k.startswith(KEY_PREFIX) and len(k) >= len(KEY_PREFIX) + 40 for k in keys)


def test_hash_is_sha256_hex_and_deterministic():
    assert hash_key("abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    assert hash_key("abc") == hash_key("abc") != hash_key("abd")


def test_store_authenticates_by_digest_only():
    e, key = entry()
    store = KeyStore.from_json(json.dumps([e]))
    res = store.authenticate(key)
    assert res.reason == "ok" and (res.principal.id, res.principal.role, res.principal.actor) == ("alice", "approver", "Alice")
    assert store.authenticate(key + "x").reason == "unknown_key" and store.authenticate("").principal is None
    assert key not in repr(store.keys) and key not in json.dumps(e)         # the key itself is nowhere in the config


def test_authentication_walks_every_key_so_timing_does_not_reveal_a_match(monkeypatch):
    entries, keys = zip(*[entry(f"k{i}", "viewer") for i in range(4)])
    store = KeyStore.from_json(json.dumps(list(entries)))
    calls = []
    real = auth_mod.hmac.compare_digest
    monkeypatch.setattr(auth_mod.hmac, "compare_digest", lambda a, b: calls.append(1) or real(a, b))
    assert store.authenticate(keys[0]).reason == "ok"                       # first key matches ...
    assert len(calls) == 4                                                  # ... and all four were still compared
    calls.clear()
    assert store.authenticate("hpk_unknown").reason == "unknown_key"
    assert len(calls) == 4


def test_expiry():
    soon = datetime.now(timezone.utc) + timedelta(hours=1)
    e, key = entry(expires_at=soon.isoformat())
    store = KeyStore.from_json(json.dumps([e]))
    assert store.authenticate(key).reason == "ok"
    late = store.authenticate(key, now=soon + timedelta(seconds=1))
    assert late.principal is None and late.reason == "expired" and late.key_id == "alice"


@pytest.mark.parametrize("value", ["2030-01-01", "2030-01-01T00:00:00Z", "2030-01-01T00:00:00+05:30"])
def test_expiry_accepts_iso_dates_and_times(value):
    e, _ = entry(expires_at=value)
    assert KeyStore.from_json(json.dumps([e])).keys[0].expires_at.tzinfo is not None


@pytest.mark.parametrize("bad", [
    "not json", "{}", '"str"', "[1]", "[[]]",
    json.dumps([{"role": "viewer", "sha256": "0" * 64}]),                                  # no id
    json.dumps([{"id": "bad id!", "role": "viewer", "sha256": "0" * 64}]),                 # id charset
    json.dumps([{"id": "a", "role": "root", "sha256": "0" * 64}]),                         # unknown role
    json.dumps([{"id": "a", "role": "viewer", "sha256": "A" * 64}]),                       # uppercase digest
    json.dumps([{"id": "a", "role": "viewer", "sha256": "0" * 63}]),                       # short digest
    json.dumps([{"id": "a", "role": "viewer", "sha256": "hpk_" + "x" * 40}]),              # a raw key where a digest belongs
    json.dumps([{"id": "a", "role": "viewer", "sha256": "0" * 64, "actor": ""}]),
    json.dumps([{"id": "a", "role": "viewer", "sha256": "0" * 64, "actor": "x" * 121}]),
    json.dumps([{"id": "a", "role": "viewer", "sha256": "0" * 64, "expires_at": "someday"}]),
    json.dumps([{"id": "a", "role": "viewer", "sha256": "0" * 64}, {"id": "a", "role": "viewer", "sha256": "1" * 64}]),
    json.dumps([{"id": "a", "role": "viewer", "sha256": "0" * 64}, {"id": "b", "role": "admin", "sha256": "0" * 64}]),
])
def test_bad_key_configuration_is_refused(bad):
    with pytest.raises(ConfigError):
        KeyStore.from_json(bad)


def test_keys_load_from_a_file(tmp_path):
    e, key = entry()
    f = tmp_path / "keys.json"
    f.write_text(json.dumps({"keys": [e]}), encoding="utf-8")
    assert KeyStore.from_file(str(f)).authenticate(key).reason == "ok"
    with pytest.raises(ConfigError):
        KeyStore.from_file(str(tmp_path / "missing.json"))


def test_the_role_table_is_what_the_principal_reports():
    p = KeyStore.from_json(json.dumps([entry(role="auditor")[0]])).keys[0]
    assert auth_mod.Principal(p.id, p.actor, p.role).permissions == ROLE_PERMISSIONS["auditor"]


# ======================= keytool =======================
def test_keytool_new_prints_a_key_whose_digest_is_in_the_entry(capsys):
    assert keytool.main(["new", "--id", "ci-bot", "--role", "analyst", "--actor", "CI Bot", "--expires", "2031-06-30"]) == 0
    out = capsys.readouterr().out
    key = next(w for w in out.split() if w.startswith(KEY_PREFIX))
    entry_json = json.loads(out[out.index("{"):])
    assert entry_json["sha256"] == hash_key(key) and entry_json["role"] == "analyst" and entry_json["actor"] == "CI Bot"
    assert key not in json.dumps(entry_json)                                            # the entry never carries the key
    KeyStore.from_json(json.dumps([entry_json]))                                        # and the server accepts it


def test_keytool_rejects_a_bad_id_and_checks_files(tmp_path, capsys):
    assert keytool.main(["new", "--id", "bad id", "--role", "viewer"]) == 2
    good, _ = entry()
    f = tmp_path / "keys.json"
    f.write_text(json.dumps([good]), encoding="utf-8")
    assert keytool.main(["check", str(f)]) == 0 and "alice" in capsys.readouterr().out
    f.write_text("[{}]", encoding="utf-8")
    assert keytool.main(["check", str(f)]) == 2
    with pytest.raises(SystemExit):
        keytool.main(["new", "--id", "x", "--role", "root"])


# ======================= settings: secure by default =======================
def test_defaults_are_secure():
    s = Settings.from_env({})
    assert (s.env, s.auth_mode) == ("production", "enforced") and not s.docs_enabled
    assert s.rate_limit_per_minute > 0 and s.rate_limit_writes_per_minute > 0 and s.auth_fail_limit_per_minute > 0
    assert s.validate() is s


def test_auth_cannot_be_disabled_in_production():
    with pytest.raises(ConfigError, match="production"):
        Settings.from_env({"HERMES_AUTH_MODE": "disabled"}).validate()
    with pytest.raises(ConfigError, match="production"):
        create_app(Settings(env="production", auth_mode="disabled"))
    ok = Settings.from_env({"HERMES_AUTH_MODE": "disabled", "HERMES_ENV": "development"}).validate()
    assert ok.docs_enabled                                                              # dev convenience only


@pytest.mark.parametrize("env", [
    {"HERMES_ENV": "staging"}, {"HERMES_AUTH_MODE": "maybe"}, {"HERMES_RATE_LIMIT_PER_MINUTE": "-1"},
    {"HERMES_RATE_LIMIT_PER_MINUTE": "lots"}, {"HERMES_MAX_BODY_BYTES": "10"}, {"HERMES_REQUIRE_IDEMPOTENCY_KEY": "sure"},
    {"HERMES_API_KEYS": "[]", "HERMES_API_KEYS_FILE": "x.json"}, {"HERMES_IDEMPOTENCY_TTL_SECONDS": "0"},
])
def test_bad_settings_are_refused(env):
    with pytest.raises(ConfigError):
        Settings.from_env(env).validate()


def test_settings_read_the_environment():
    s = Settings.from_env({"HERMES_RATE_LIMIT_PER_MINUTE": "7", "HERMES_REQUIRE_IDEMPOTENCY_KEY": "yes",
                           "HERMES_ENABLE_DOCS": "true", "HERMES_OPS_DB_PATH": "ops.db", "HERMES_MAX_BODY_BYTES": "4096"})
    assert (s.rate_limit_per_minute, s.require_idempotency_key, s.docs_enabled, s.ops_db_path, s.max_body_bytes) == \
           (7, True, True, "ops.db", 4096)
    assert Settings.from_env({"HERMES_DB_PATH": "main.db"}).ops_db_path == "main.db"


# ======================= enforcement over HTTP =======================
@pytest.fixture
def env():
    return Env()


def test_health_is_public_and_everything_else_needs_a_key(env):
    assert env.get("/health").status_code == 200
    r = env.get("/products")
    assert r.status_code == 401 and r.json()["error"]["code"] == "AUTH_REQUIRED"
    assert r.headers["WWW-Authenticate"] == "Bearer"
    assert env.get("/products", "viewer").status_code == 200


@pytest.mark.parametrize("header", ["Basic dXNlcjpwYXNz", "Bearer", "Bearer ", "Token abc", "hpk_justthekey", "Bearer " + "x" * 300])
def test_malformed_credentials_are_401_auth_required(env, header):
    r = env.get("/products", headers={"Authorization": header})
    assert r.status_code == 401 and r.json()["error"]["code"] == "AUTH_REQUIRED"


def test_scheme_is_case_insensitive(env):
    assert env.get("/me", headers={"Authorization": f"bearer {env.keys['viewer']}"}).status_code == 200


def test_unknown_and_expired_keys_look_identical_to_the_caller():
    expired_key = generate_key()
    e1, _ = entry("old", "viewer", expired_key, expires_at="2020-01-01")
    env = Env(extra_keys=[e1])
    unknown = env.get("/products", headers={"Authorization": "Bearer " + generate_key()})
    expired = env.get("/products", headers={"Authorization": f"Bearer {expired_key}"})
    assert unknown.status_code == expired.status_code == 401
    strip = lambda r: {k: v for k, v in r.json()["error"].items() if k != "request_id"}     # noqa: E731
    assert strip(unknown) == strip(expired) and strip(unknown)["code"] == "AUTH_INVALID"    # no oracle for the attacker
    reasons = [e["detail"]["reason"] for e in env.events(event_type="AUTH_FAILED")]
    assert reasons == ["unknown_key", "expired"]                                           # but the operator can tell
    assert env.events(event_type="AUTH_FAILED")[1]["detail"]["key_id"] == "old"


def test_me_reports_identity_and_permissions(env):
    me = env.get("/me", "approver").json()
    assert (me["id"], me["actor"], me["role"], me["auth_mode"]) == ("approver-1", ACTORS["approver"], "approver", "enforced")
    assert set(me["permissions"]) == ROLE_PERMISSIONS["approver"]


def test_no_keys_configured_fails_closed_with_503():
    env = Env(api_keys_json=None)
    assert env.get("/health").status_code == 200
    r = env.get("/products", headers={"Authorization": "Bearer " + generate_key()})
    assert r.status_code == 503 and r.json()["error"]["code"] == "AUTH_NOT_CONFIGURED"


def test_server_refuses_to_start_without_keys_but_starts_with_them():
    with pytest.raises(ConfigError, match="no API keys"):
        with TestClient(create_app(Settings(env="test"))):
            pass
    with TestClient(Env().app) as client:                                              # lifespan runs and passes
        assert client.get("/health").status_code == 200


def test_disabled_mode_is_open_unbound_and_flagged():
    env = Env(auth_mode="disabled")
    assert env.get("/products").status_code == 200
    me = env.get("/me").json()
    assert (me["id"], me["auth_mode"], me["role"]) == ("dev-anonymous", "disabled", "admin")
    # in dev mode the claimed approver name is accepted as given (nothing to bind it to)
    assert env.post("/products", json=env.product_body("Dev", approved_by="Anyone At All")).status_code == 200


def test_docs_are_off_by_default_and_public_when_enabled():
    off = Env()
    assert off.get("/docs", "viewer").status_code == 404 and off.get("/openapi.json", "viewer").status_code == 404
    on = Env(enable_docs=True)
    assert on.get("/docs").status_code == 200 and on.get("/redoc").status_code == 200
    schema = on.get("/openapi.json").json()
    assert schema["components"]["securitySchemes"]["bearerAuth"]["scheme"] == "bearer"
    assert schema["security"] == [{"bearerAuth": []}]
    assert Env(auth_mode="disabled").get("/docs").status_code == 200                   # dev default


# ======================= the name on an approval is the caller's own =======================
def _proposal(env, pid):
    ev = env.post(f"/products/{pid}/evidence", "analyst", json=copy.deepcopy(EVIDENCE)).json()["evidence_id"]
    an = env.post(f"/evidence/{ev}/analyze", "analyst").json()["id"]
    return env.post(f"/analyses/{an}/propose", "analyst").json()["id"]


def _case_product(env):
    return "/products", "approver", "approved_by", lambda a: env.product_body("Other", approved_by=a)


def _case_draft(env):
    pid = env.make_product()
    return f"/products/{pid}/drafts", "analyst", "author", lambda a: env.draft_body(author=a)


def _case_draft_approve(env):
    d = env.make_draft(env.make_product())
    return f"/drafts/{d}/approve", "approver", "approver", lambda a: {"approver": a, "confirm": "APPROVE v2"}


def _case_draft_reject(env):
    d = env.make_draft(env.make_product())
    return f"/drafts/{d}/reject", "approver", "reviewer", lambda a: {"reviewer": a}


def _case_review(env):
    pid = env.make_product()
    return f"/products/{pid}/reviews", "analyst", "submitted_by", lambda a: env.review_body(submitted_by=a)


def _case_review_approve(env):
    pid = env.make_product()
    rid = env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body()).json()["id"]
    return f"/reviews/{rid}/approve", "approver", "approver", \
        lambda a: {"approver": a, "confirm": "APPROVE v2", "revision": REVISION}


def _case_review_reject(env):
    pid = env.make_product()
    rid = env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body()).json()["id"]
    return f"/reviews/{rid}/reject", "approver", "reviewer", lambda a: {"reviewer": a, "reason": "galat"}


def _case_proposal_approve(env):
    p = _proposal(env, env.make_product())
    return f"/proposals/{p}/approve", "approver", "approver", lambda a: {"approver": a, "confirm": "APPROVE v2"}


def _case_proposal_reject(env):
    p = _proposal(env, env.make_product())
    return f"/proposals/{p}/reject", "approver", "reviewer", lambda a: {"reviewer": a}


CASES = [_case_product, _case_draft, _case_draft_approve, _case_draft_reject, _case_review, _case_review_approve,
         _case_review_reject, _case_proposal_approve, _case_proposal_reject]


@pytest.mark.parametrize("case", CASES, ids=lambda c: c.__name__.replace("_case_", ""))
def test_a_caller_cannot_act_under_someone_elses_name(case):
    env = Env()
    path, role, field, body = case(env)
    before = env.conn.execute("SELECT (SELECT COUNT(*) FROM decision_versions), (SELECT COUNT(*) FROM audit_log)").fetchone()[:]

    spoof = env.post(path, role, json=body("Somebody Else"))
    assert spoof.status_code == 403 and spoof.json()["error"]["code"] == "ACTOR_MISMATCH"
    assert field in spoof.json()["error"]["message"] and ACTORS[role] not in spoof.text    # says which field, reveals no names
    after = env.conn.execute("SELECT (SELECT COUNT(*) FROM decision_versions), (SELECT COUNT(*) FROM audit_log)").fetchone()[:]
    assert after == before                                                                 # the spoofed request changed nothing

    honest = env.post(path, role, json=body(ACTORS[role]))                                 # identical request, own name
    assert honest.status_code < 300, honest.text
    event = [e for e in env.events() if e["error_code"] == "ACTOR_MISMATCH"][0]
    assert event["event_type"] == "ACCESS_DENIED" and event["principal_id"] == f"{role}-1"
    assert event["detail"] == {"field": field}


def test_a_key_without_an_actor_acts_under_its_own_id_and_is_still_bound():
    key = generate_key()
    keyless = {"id": "svc-approver", "role": "approver", "sha256": hash_key(key)}          # no "actor" field at all
    env = Env(extra_keys=[keyless])
    assert env.get("/me", headers={"Authorization": f"Bearer {key}"}).json()["actor"] == "svc-approver"
    d = env.make_draft(env.make_product())
    auth = {"Authorization": f"Bearer {key}"}
    spoof = env.client.post(f"/drafts/{d}/approve", headers=auth, json={"approver": "Someone Else", "confirm": "APPROVE v2"})
    assert spoof.status_code == 403 and spoof.json()["error"]["code"] == "ACTOR_MISMATCH"
    ok = env.client.post(f"/drafts/{d}/approve", headers=auth, json={"approver": "svc-approver", "confirm": "APPROVE v2"})
    assert ok.status_code == 200


def test_a_principal_without_a_name_cannot_vouch_for_one():
    from app import api
    from app.hardening import context
    from app.hardening.auth import Principal
    from app.hardening.errors import ApiError
    ctx = context.RequestContext(request_id="req_x" * 3, method="POST", path="/x", client_ip="t")
    ctx.principal = Principal("nameless", None, "admin")
    token = context.activate(ctx)
    try:
        with pytest.raises(ApiError) as e:
            api._actor("Anyone", "approver")
    finally:
        context.deactivate(token)
    assert e.value.code.value == "ACTOR_MISMATCH"


def test_an_empty_name_is_also_a_mismatch_when_authenticated():
    env = Env()
    d = env.make_draft(env.make_product())
    r = env.post(f"/drafts/{d}/approve", "approver", json={"approver": "", "confirm": "APPROVE v2"})
    assert r.status_code == 403 and r.json()["error"]["code"] == "ACTOR_MISMATCH"
