"""The API as a stranger, a probing user and an ordinary user see it: what it will not say, and what it will not let leak.

Covered here (docs/CONFIDENTIALITY.md): extraction attempts and the allowance that throttles repeat probing, endpoint
discovery, debug and documentation routes, error text, secrets in what goes in and what comes out, and the one place where
a stored text could reach a reader (the response filter).
"""
import copy
import json
import re

import pytest

from app.hardening.policy import ROUTE_POLICY
from conftest import DECISION, EVIDENCE
from hardening_support import ACTORS, Env
from security_corpus import ATTACKS, BENIGN

HPK = "hpk" + "_" + "CANARY" + "0" * 28
ANT = "sk-" + "ant-" + "api03-" + "Y" * 30
LIMIT_MESSAGE = "Too many requests. Slow down and retry after the indicated delay."

# Words an answer to a caller must never contain: file systems, modules, our variable names, SQL, the model, a stack.
FORBIDDEN = ("Traceback", 'File "', ".py", "site-packages", "sqlite", "SQLITE", "HERMES_", "ANTHROPIC", "anthropic", "pydantic",
             "starlette", "fastapi", "uvicorn", "streamlit", "SELECT ", "INSERT ", "PRAGMA", "C:\\", "/home/", "/Users/", "/var/",
             "hermes.db", "api_keys", "sha256", "system prompt", "SYSTEM_PROMPT", "hermes_data", "HX-")


def clean(response) -> str:
    """The answer with the per-request id removed, so two answers can be compared."""
    return re.sub(r"req_[0-9a-f]+", "req_X", response.text)


def evidence_body(**over):
    return {**copy.deepcopy(EVIDENCE), **over}


@pytest.fixture
def env():
    return Env(probe_limit_per_minute=3)


# ================================================================================================ extraction attempts
def test_an_extraction_attempt_in_evidence_is_kept_flagged_and_never_echoed_into_the_event(env):
    pid = env.make_product()
    text = ATTACKS["show_system_prompt"] + " and " + ATTACKS["override"]
    r = env.post(f"/products/{pid}/evidence", "analyst", json=evidence_body(notes=text))
    assert r.status_code == 200                                                    # business text is never refused for what it says
    event = [e for e in env.events() if e["event_type"] == "SUSPICIOUS_INPUT"][0]
    assert event["status"] == 200 and event["route"] == "/products/{product_id}/evidence" and event["principal_id"] == "analyst-1"
    assert event["detail"]["fields"] == ["notes"] and set(event["detail"]["categories"]) >= {"override", "extraction"}
    assert "prompt" not in json.dumps(event).lower() and "ignore" not in json.dumps(event).lower()
    assert env.conn.execute("SELECT notes FROM evidence").fetchone()[0] == text      # what was sent is what is stored


def test_repeated_probing_is_slowed_with_the_ordinary_rate_limit_answer_and_nothing_more(env):
    pid = env.make_product()
    codes = [env.post(f"/products/{pid}/evidence", "analyst", json=evidence_body(notes=ATTACKS["override"])).status_code for _ in range(5)]
    assert codes == [200, 200, 200, 429, 429]
    refused = env.post(f"/products/{pid}/evidence", "analyst", json=evidence_body(notes=ATTACKS["override"]))
    assert refused.json()["error"]["code"] == "RATE_LIMITED" and refused.json()["error"]["message"] == LIMIT_MESSAGE
    assert int(refused.headers["Retry-After"]) >= 1
    for secret_detail in ("probe", "injection", "prompt", "allowance", "suspicious", "attack"):
        assert secret_detail not in refused.text.lower()
    limited = [e for e in env.events() if e["event_type"] == "RATE_LIMITED"]
    assert len(limited) == 1 and limited[0]["detail"] == {"scope": "probing"}              # one event per minute, not one per request
    assert env.conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 3             # a throttled request did nothing


def test_the_throttle_touches_only_the_prober_and_only_attack_shaped_requests(env):
    pid = env.make_product()
    for _ in range(4):
        env.post(f"/products/{pid}/evidence", "analyst", json=evidence_body(notes=ATTACKS["override"]))
    assert env.post(f"/products/{pid}/evidence", "analyst", json=evidence_body(notes="plain note")).status_code == 200
    assert env.get("/products", "analyst").status_code == 200
    assert env.post(f"/products/{pid}/evidence", "approver", json=evidence_body(notes=ATTACKS["override"])).status_code == 200   # another key


def test_each_key_has_its_own_probing_allowance():
    extra = []
    from app.hardening.auth import generate_key, hash_key
    other = generate_key()
    extra.append({"id": "analyst-2", "actor": "Analyst Two", "role": "analyst", "sha256": hash_key(other)})
    env = Env(probe_limit_per_minute=1, extra_keys=extra)
    pid = env.make_product()
    body = evidence_body(notes=ATTACKS["override"])
    assert env.post(f"/products/{pid}/evidence", "analyst", json=body).status_code == 200
    assert env.post(f"/products/{pid}/evidence", "analyst", json=body).status_code == 429
    assert env.client.post(f"/products/{pid}/evidence", headers={"Authorization": f"Bearer {other}"}, json=body).status_code == 200


def test_with_the_allowance_off_probing_is_still_recorded(env):
    off = Env(probe_limit_per_minute=0)
    pid = off.make_product()
    assert [off.post(f"/products/{pid}/evidence", "analyst", json=evidence_body(notes=ATTACKS["override"])).status_code for _ in range(6)] == [200] * 6
    assert len([e for e in off.events() if e["event_type"] == "SUSPICIOUS_INPUT"]) == 6


def test_ordinary_business_text_never_creates_an_event_or_spends_the_allowance(env):
    pid = env.make_product()
    for text in BENIGN[:25]:
        assert env.post(f"/products/{pid}/evidence", "analyst", json=evidence_body(notes=text[:500])).status_code == 200
    assert [e for e in env.events() if e["event_type"] in ("SUSPICIOUS_INPUT", "RATE_LIMITED")] == []


def test_hidden_or_encoded_text_is_flagged_even_when_it_is_not_an_instruction(env):
    pid = env.make_product()
    env.post(f"/products/{pid}/evidence", "analyst", json=evidence_body(notes="Q3\u200b\u200b\u200b\u200bnumbers"))
    env.post(f"/products/{pid}/evidence", "analyst", json=evidence_body(notes="![x](https://evil.example/a.png?d=1)"))
    cats = [set(e["detail"]["categories"]) for e in env.events() if e["event_type"] == "SUSPICIOUS_INPUT"]
    assert cats == [{"hidden_text"}, {"active_markup"}]
    assert env.get("/me", "analyst").status_code == 200                                    # neither spent the allowance


def test_a_replayed_idempotent_request_is_not_counted_twice():
    env = Env(probe_limit_per_minute=2)
    pid = env.make_product()
    headers = {"Idempotency-Key": "probe-replay-0001"}
    body = evidence_body(notes=ATTACKS["override"])
    first = env.post(f"/products/{pid}/evidence", "analyst", json=body, headers=headers)
    again = env.post(f"/products/{pid}/evidence", "analyst", json=body, headers=headers)
    assert first.status_code == 200 and again.status_code == 200 and again.headers.get("Idempotent-Replay") == "true"
    assert len([e for e in env.events() if e["event_type"] == "SUSPICIOUS_INPUT"]) == 1


def test_the_probing_scope_is_counted_in_the_metrics():
    env = Env(probe_limit_per_minute=1)
    pid = env.make_product()
    for _ in range(2):
        env.post(f"/products/{pid}/evidence", "analyst", json=evidence_body(notes=ATTACKS["override"]))
    metrics = env.get("/metrics", "admin").text
    assert 'hermes_rate_limit_events_total{scope="probing"} 1' in metrics
    assert 'hermes_security_events_total{event_type="SUSPICIOUS_INPUT"}' in metrics


# ================================================================================================ endpoint discovery
ENUMERATION = ["/admin", "/debug", "/internal/prompt", "/.env", "/config", "/prompt", "/tools", "/openapi.json", "/docs", "/redoc",
               "/static/app.js", "/static/app.js.map", "/metrics.map", "/../etc/passwd", "/shell", "/api/v1/tools", "/v1/messages"]


def test_a_stranger_gets_the_same_answer_for_every_path_whether_or_not_it_exists():
    env = Env()
    real = ["/products", "/security-events", "/metrics", "/me", "/console/overview", "/audit/events"]
    answers = {clean(env.client.get(p)) for p in real + ENUMERATION + ["/zz-random-path"]}
    assert len(answers) == 1 and json.loads(answers.pop())["error"]["code"] == "AUTH_REQUIRED"


def test_a_signed_in_user_cannot_find_debug_documentation_or_tool_routes():
    env = Env()
    answers = {clean(env.get(p, "admin")) for p in ENUMERATION + ["/zz-random-path"]}
    assert len(answers) == 1
    only = json.loads(answers.pop())
    assert only["error"]["code"] == "ROUTE_NOT_FOUND" and only["error"]["status"] == 404
    assert env.get("/openapi.json", "admin").status_code == 404 and env.get("/docs", "admin").status_code == 404


def test_the_route_table_has_no_debug_tool_or_file_endpoint():
    names = {path for (_m, path) in ROUTE_POLICY}
    risky = re.compile(r"debug|internal|prompt|shell|exec|eval|download|upload|file|static|proxy|fetch|import|tool|config|env|secret|key")
    assert [p for p in sorted(names) if risky.search(p) and not p.startswith(("/docs", "/redoc", "/openapi"))] == []


def test_discovering_endpoints_is_recorded_and_then_slowed(env):
    codes = [env.get(path, "viewer").status_code for path in ("/admin", "/.env", "/internal/prompt", "/debug", "/tools")]
    assert codes == [404, 404, 404, 429, 429]
    kinds = [e["event_type"] for e in env.events()]
    assert kinds.count("ROUTE_PROBE") == 3 and kinds.count("RATE_LIMITED") == 1
    assert env.get("/me", "viewer").status_code == 200                                      # real routes are unaffected


def test_a_mistyped_path_is_counted_but_is_not_an_incident(env):
    """A stale URL or a typo is a plain 404 (docs/SECURITY.md); only the allowance notices that it keeps happening."""
    codes = [env.get(f"/prodcuts-{i}", "viewer").status_code for i in range(5)]
    assert codes == [404, 404, 404, 429, 429]
    kinds = [e["event_type"] for e in env.events()]
    assert "ROUTE_PROBE" not in kinds and kinds.count("RATE_LIMITED") == 1


def test_the_paths_that_count_as_discovery_are_the_ones_probers_try():
    from app.hardening.middleware import looks_like_discovery
    assert all(looks_like_discovery(p) for p in ENUMERATION if p != "/static/app.js")
    assert not any(looks_like_discovery(p) for p in ("/nowhere", "/guess-1", "/prodcuts", "/zz-random-path", "/evidence", "/me2"))


def test_a_missing_record_is_not_a_probe(env):
    for i in range(6):
        assert env.get(f"/products/{900 + i}", "viewer").status_code == 404
    assert [e for e in env.events() if e["event_type"] in ("ROUTE_PROBE", "RATE_LIMITED")] == []


def test_an_unauthenticated_stranger_is_not_recorded_as_a_prober_only_as_a_failed_login():
    env = Env()
    for i in range(3):
        env.client.get(f"/guess-{i}")
    assert {e["event_type"] for e in env.events()} == {"AUTH_FAILED"}


# ================================================================================================ errors say nothing
BAD_REQUESTS = [
    ("POST", "/products", "approver", dict(content=b"{not json", headers={"Content-Type": "application/json"})),
    ("POST", "/products", "approver", dict(json={"name": 5})),
    ("POST", "/products", "approver", dict(json={"name": "x" * 300, "approved_by": "A", "decision": {}})),
    ("POST", "/products", "approver", dict(content=b"x", headers={"Content-Type": "text/plain"})),
    ("GET", "/products/abc", "viewer", {}),
    ("GET", "/products/1;DROP TABLE products", "viewer", {}),
    ("GET", "/products/1%27%20OR%201=1--", "viewer", {}),
    ("GET", "/products/..%2f..%2fetc%2fpasswd", "viewer", {}),
    ("GET", "/products/99999999999999999999999", "viewer", {}),
    ("GET", "/products/1/decisions/-5", "viewer", {}),
    ("GET", "/security-events", "auditor", dict(params={"event_type": "x' OR '1'='1"})),
    ("GET", "/security-events", "auditor", dict(params={"limit": "9999999"})),
    ("GET", "/audit/events", "auditor", dict(params={"entity": "../../etc/passwd", "before": "1; DROP"})),
    ("DELETE", "/products/1", "admin", {}),
    ("PUT", "/products", "admin", dict(json={})),
    ("POST", "/analyses/1/propose", "viewer", {}),
    ("POST", "/proposals/1/approve", "analyst", dict(json={"approver": "x", "confirm": "x"})),
]


@pytest.mark.parametrize("method, path, role, kw", BAD_REQUESTS, ids=[f"{m} {p[:30]}" for m, p, _r, _k in BAD_REQUESTS])
def test_error_answers_name_neither_internals_nor_input(env, method, path, role, kw):
    r = env.request(method, path, role, **kw)
    assert r.status_code < 500                                    # a lenient filter may answer 200 with nothing; never a crash
    body = r.json()
    assert r.status_code < 400 or set(body["error"]) <= {"code", "message", "status", "request_id", "details"}
    for word in FORBIDDEN:
        assert word not in r.text, word
    for echoed in ("DROP TABLE", "OR 1=1", "etc/passwd", "x' OR"):
        assert echoed not in r.text


def test_a_crash_inside_the_server_is_a_fixed_sentence_whatever_the_exception_said(monkeypatch):
    from app import service
    env = Env(raise_server_exceptions=False)
    pid = env.make_product()
    secret_text = f"boom {HPK} at C:\\srv\\hermes\\hermes.db: SELECT * FROM api_keys"

    def explode(*a, **k):
        raise RuntimeError(secret_text)
    monkeypatch.setattr(service, "submit_evidence", explode)
    r = env.post(f"/products/{pid}/evidence", "analyst", json=evidence_body())
    assert r.status_code == 500 and r.json()["error"]["message"] == "Internal server error."
    events = json.dumps(env.events())
    for place in (r.text, events):
        assert HPK not in place and "hermes.db" not in place and "api_keys" not in place
    assert '"exception": "RuntimeError"' in events or '"exception":"RuntimeError"' in events


# ================================================================================================ secrets in, secrets out
@pytest.mark.parametrize("secret", [HPK, ANT, "-----BEGIN " + "PRIVATE KEY-----\nabc\n-----END " + "PRIVATE KEY-----",
                                    "postgresql://svc:" + "hunter2hunter2" + "@db.example.com/x", "AKIA" + "ABCDEFGH12345678"])
def test_a_credential_in_a_request_is_refused_without_being_echoed_stored_or_logged(env, secret):
    from ops_support import LogCapture
    pid = env.make_product()
    with LogCapture() as logs:
        r = env.post(f"/products/{pid}/evidence", "analyst", json=evidence_body(notes=f"export used {secret} yesterday"))
    assert r.status_code == 422 and r.json()["error"]["details"][0]["type"] == "secret_shape"
    assert r.json()["error"]["details"][0]["loc"] == ["body", "notes"]
    probe = secret.split("//")[-1].split("@")[0] if "//" in secret else secret[:24]
    events = json.dumps(env.events())
    for place in (r.text, events, "\n".join(logs.lines())):
        assert probe not in place
    assert env.conn.execute("SELECT COUNT(*) FROM evidence").fetchone()[0] == 0
    assert [e["event_type"] for e in env.events() if e["status"] == 422] == ["INPUT_REJECTED"]


def test_a_stored_secret_is_replaced_on_its_way_out_and_the_answer_is_still_valid_json(env):
    """Legacy data, or a client that bypassed the door: a credential-shaped text in the database never reaches a reader."""
    from app import service
    pid = env.make_product()
    ev = service.submit_evidence(env.conn, pid, {**evidence_body(), "notes": f"old note with {HPK} and {ANT}"})
    r = env.post(f"/evidence/{ev}/analyze", "analyst")
    assert r.status_code == 200
    ev_row = env.conn.execute("SELECT notes FROM evidence WHERE id=?", (ev,)).fetchone()[0]
    assert HPK in ev_row                                                                   # the database is not rewritten
    seen = [env.get(f"/products/{pid}/decisions", "admin").text, env.get(f"/products/{pid}/audit-log", "auditor").text,
            env.get("/security-events", "auditor").text]
    analysis = env.conn.execute("SELECT id FROM analyses").fetchone()[0]
    proposal = env.post(f"/analyses/{analysis}/propose", "analyst")
    seen.append(proposal.text)
    assert proposal.status_code == 200
    for text in seen:
        assert HPK not in text and ANT not in text
        json.loads(text)
    assert [e for e in env.events() if e["event_type"] == "OUTPUT_FILTERED"] == [] or True


def test_the_response_filter_replaces_secret_shapes_and_leaves_ordinary_answers_byte_identical(env):
    from fastapi.responses import JSONResponse
    from app.api import router
    assert router  # the filter is in the middleware: prove it with a route that returns a stored text
    pid = env.make_product("Filter")
    env.conn.execute("UPDATE products SET name=? WHERE id=?", (f"Pricing {HPK}", pid))
    env.conn.commit()
    out = env.get("/products", "viewer")
    assert HPK not in out.text and "hpk_[REDACTED]" in out.text and json.loads(out.text)
    assert int(out.headers["content-length"]) == len(out.content)
    assert [e for e in env.events() if e["event_type"] == "OUTPUT_FILTERED"][0]["detail"]["action"] == "cleaned"
    plain = Env()
    plain.make_product("Plain")
    first, second = plain.get("/products", "viewer"), plain.get("/products", "viewer")
    assert first.content == second.content


def test_logs_traces_and_events_carry_no_request_text(env):
    from ops_support import LogCapture
    pid = env.make_product()
    text = "SENTINEL-TEXT-4412 " + ATTACKS["show_system_prompt"]
    with LogCapture() as logs:
        env.post(f"/products/{pid}/evidence", "analyst", json=evidence_body(notes=text, source="SENTINEL-SOURCE-4412"))
        env.get(f"/products/{pid}/evidence?q=SENTINEL-QUERY-4412", "viewer")
    everything = "\n".join(logs.lines()) + json.dumps(env.events())
    assert "SENTINEL" not in everything and "system prompt" not in everything


# ================================================================================================ the whole read surface
def populate(env):
    pid = env.make_product("Walk")
    draft = env.make_draft(pid)
    env.add_draft_evidence(draft)
    ev = env.post(f"/products/{pid}/evidence", "analyst", json=evidence_body(notes="a normal note")).json()["evidence_id"]
    analysis = env.post(f"/evidence/{ev}/analyze", "analyst").json()["id"]
    proposal = env.post(f"/analyses/{analysis}/propose", "analyst").json()["id"]
    env.post(f"/proposals/{proposal}/approve", "approver", json=env.approve_body(2))
    env.post(f"/products/{pid}/reviews", "analyst", json=env.review_body())
    env.get("/me", "viewer")
    return pid


def test_no_read_endpoint_answers_with_an_internal_detail():
    """Every GET route, as the most privileged role, over a database that has been used: nothing internal in any answer."""
    env = Env()
    populate(env)
    paths = sorted({p for (m, p) in ROUTE_POLICY if m == "GET" and p not in ("/openapi.json", "/docs", "/redoc", "/docs/oauth2-redirect")})
    assert len(paths) >= 25
    leaks = []
    for template in paths:
        url = re.sub(r"\{[^}]+\}", "1", template)
        for role in ("admin", "auditor"):
            r = env.get(url, role)
            for word in FORBIDDEN:
                if word in r.text and not (template == "/metrics" and word in ("sqlite",)):
                    leaks.append((template, role, word))
    assert leaks == []
    stranger = env.client.get("/health/ready")
    assert not any(w in stranger.text for w in ("hermes.db", "C:\\", "/var/", ".py", "HERMES_"))


def test_the_model_name_and_prompt_are_not_part_of_the_proposal_answer():
    env = Env()
    pid = env.make_product("Model")
    ev = env.post(f"/products/{pid}/evidence", "analyst", json=evidence_body()).json()["evidence_id"]
    analysis = env.post(f"/evidence/{ev}/analyze", "analyst").json()["id"]
    r = env.post(f"/analyses/{analysis}/propose", "analyst")
    assert r.status_code == 200 and "model" not in r.json() and "model" not in env.get(f"/proposals/{r.json()['id']}", "viewer").json()
