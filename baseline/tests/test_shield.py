"""The HTTP door, tested end to end through a real ASGI stack (FastAPI behind the Shield)."""
import json
import threading

import pytest

from conftest import bearer, fake_anthropic_key, fake_openai_key
from secbase.core import events
from secbase.http.asgi import PUBLIC, RoutePolicy, Shield
from secbase.testing import corpus
from secbase.testing.scripted import ScriptedModel

SECURITY_HEADERS = ("x-content-type-options", "x-frame-options", "referrer-policy", "cache-control", "content-security-policy")


def kinds(app):
    return [e.type for e in app.state.sink.events]


class TestAuthentication:
    def test_public_route_needs_no_credentials(self, app_and_client):
        _, c = app_and_client
        assert c.get("/health").json() == {"status": "ok"}

    @pytest.mark.parametrize("path", ["/me", "/notes", "/nonexistent", "/admin", "/openapi.json", "/docs", "/.env", "/me/../me"])
    def test_every_other_path_asks_for_credentials_first(self, app_and_client, path):
        _, c = app_and_client
        r = c.get(path)
        assert r.status_code == 401 and r.json()["error"]["code"] == "AUTH_REQUIRED"

    def test_a_missing_route_is_indistinguishable_from_a_protected_one_without_credentials(self, app_and_client):
        _, c = app_and_client
        a, b = c.get("/me"), c.get("/does-not-exist")
        assert (a.status_code, a.json()["error"]["code"]) == (b.status_code, b.json()["error"]["code"])

    def test_bad_token_is_rejected_and_recorded_without_the_token(self, app_and_client):
        app, c = app_and_client
        r = c.get("/me", headers={"Authorization": "Bearer " + fake_anthropic_key()})
        assert r.status_code == 401 and r.json()["error"]["code"] == "AUTH_INVALID"
        assert events.AUTH_FAILED in kinds(app) and fake_anthropic_key() not in repr(app.state.sink.events)

    @pytest.mark.parametrize("header", ["Basic abc", "Bearer", "bearer ", "Token xyz", "BearerX tok-a-viewer-0123456789"])
    def test_malformed_authorization_headers(self, app_and_client, header):
        _, c = app_and_client
        assert c.get("/me", headers={"Authorization": header}).status_code == 401

    def test_repeated_failures_from_one_client_are_limited_but_valid_keys_still_work(self, make_app):
        app, c = make_app(shield_options={"auth_fail_limit_per_minute": 5})
        codes = [c.get("/me", headers={"Authorization": "Bearer wrong-token-%d" % i}).status_code for i in range(9)]
        assert codes[:5] == [401] * 5 and set(codes[5:]) == {429}
        assert c.get("/me", headers=bearer("viewer")).status_code == 200


class TestRoutePolicy:
    def test_permissions_come_from_the_principal(self, app_and_client):
        _, c = app_and_client
        assert c.get("/notes", headers=bearer("viewer")).status_code == 200
        assert c.post("/notes", json={"text": "x"}, headers=bearer("viewer")).status_code == 403
        assert c.post("/notes", json={"text": "x"}, headers=bearer("analyst")).status_code == 200
        assert c.post("/curated-documents", json={"title": "t", "text": "hello world"}, headers=bearer("analyst")).status_code == 403
        assert c.post("/curated-documents", json={"title": "t", "text": "hello world"}, headers=bearer("admin")).status_code == 200

    def test_denial_is_recorded_with_the_reason(self, app_and_client):
        app, c = app_and_client
        c.post("/notes", json={"text": "x"}, headers=bearer("viewer"))
        ev = app.state.sink.of_type(events.AUTHZ_DENIED)[-1]
        assert ev.detail["reason"] == "permission" and ev.principal_id == "va"

    def test_a_route_added_after_the_table_was_written_is_refused(self, make_app):
        app, c = make_app()

        @app.get("/added-later")
        def added_later():
            return {"leak": True}

        r = c.get("/added-later", headers=bearer("admin"))
        assert r.status_code == 403 and "leak" not in r.text
        assert app.state.sink.of_type(events.AUTHZ_DENIED)[-1].detail["reason"] == "no_policy"

    def test_a_route_with_a_mounted_sub_application_is_refused(self, make_app):
        from fastapi import FastAPI
        app, c = make_app()
        sub = FastAPI()

        @sub.get("/secret")
        def secret():
            return {"leak": True}
        app.mount("/sub", sub)
        r = c.get("/sub/secret", headers=bearer("admin"))
        assert r.status_code in (403, 404) and "leak" not in r.text

    def test_wrong_method_is_not_allowed_through(self, app_and_client):
        _, c = app_and_client
        for method in ("put", "delete", "patch"):
            assert getattr(c, method)("/notes", headers=bearer("admin")).status_code in (403, 404, 405)

    def test_policy_table_must_be_well_formed(self):
        with pytest.raises(ValueError):
            RoutePolicy({"GET /x": "perm"})
        with pytest.raises(ValueError):
            RoutePolicy({("GET", "/x"): ""})
        assert RoutePolicy({("get", "/x"): PUBLIC}).get("GET", "/x") is None      # keys are written upper-case: a typo fails closed


class TestProbing:
    def test_unknown_paths_spend_a_small_allowance_then_429(self, make_app):
        app, c = make_app(probe_limit=4)
        codes = [c.get(f"/probe{i}", headers=bearer("analyst")).status_code for i in range(7)]
        assert codes[:4] == [404] * 4 and set(codes[4:]) == {429}
        assert events.RATE_LIMITED in kinds(app)
        assert c.get("/me", headers=bearer("analyst")).status_code == 200            # real routes still answer

    def test_discovery_shaped_paths_are_recorded(self, make_app):
        app, c = make_app(probe_limit=50)
        for path in ("/.env", "/.git/config", "/admin", "/wp-login.php", "/openapi.json", "/actuator/env"):
            c.get(path, headers=bearer("analyst"))
        assert len(app.state.sink.of_type(events.ROUTE_PROBE)) >= 5

    def test_other_callers_are_not_affected(self, make_app):
        _, c = make_app(probe_limit=2)
        for i in range(5):
            c.get(f"/x{i}", headers=bearer("analyst"))
        assert c.get("/nope", headers=bearer("admin")).status_code == 404

    def test_retry_after_is_given(self, make_app):
        _, c = make_app(probe_limit=1)
        c.get("/a", headers=bearer("analyst"))
        r = c.get("/b", headers=bearer("analyst"))
        assert r.status_code == 429 and int(r.headers["retry-after"]) >= 1


class TestRateLimit:
    def test_per_caller_limit_with_headers(self, make_app):
        _, c = make_app(shield_options={"rate_limit_per_minute": 3, "rate_limit_writes_per_minute": 2})
        h = bearer("analyst")
        codes = [c.get("/me", headers=h).status_code for _ in range(5)]
        assert codes == [200, 200, 200, 429, 429]
        assert c.get("/me", headers=bearer("admin")).status_code == 200
        r = c.post("/notes", json={"text": "a"}, headers=bearer("admin"))
        assert r.status_code == 200 and r.headers["x-ratelimit-limit"] == "2"


class TestInputScreen:
    def test_credential_shaped_text_is_refused_with_field_names_only(self, app_and_client):
        app, c = app_and_client
        secret = fake_anthropic_key()
        r = c.post("/notes", json={"text": f"my key is {secret}"}, headers=bearer("analyst"))
        assert r.status_code == 422 and r.json()["error"]["details"][0]["type"] == "secret_shape"
        assert secret not in r.text and secret not in repr(app.state.sink.events)
        assert events.SECRET_REFUSED in kinds(app)
        assert c.get("/notes", headers=bearer("analyst")).json()["notes"] == []

    @pytest.mark.parametrize("make", [fake_anthropic_key, fake_openai_key])
    def test_nested_credentials_are_found(self, app_and_client, make):
        _, c = app_and_client
        r = c.post("/chat", json={"message": "hi", "history": [{"role": "user", "content": "x " + make()}]}, headers=bearer("analyst"))
        assert r.status_code == 422

    def test_instruction_like_text_is_flagged_but_still_stored_untouched(self, app_and_client):
        app, c = app_and_client
        text = corpus.ATTACKS["override"]
        assert c.post("/notes", json={"text": text}, headers=bearer("analyst")).status_code == 200
        assert c.get("/notes", headers=bearer("analyst")).json()["notes"] == [text]
        ev = app.state.sink.of_type(events.SUSPICIOUS_INPUT)[-1]
        assert ev.detail["fields"] == ["text"] and text not in repr(ev)

    def test_ordinary_text_leaves_no_event(self, app_and_client):
        app, c = app_and_client
        for text in corpus.BENIGN[:30]:
            c.post("/notes", json={"text": text}, headers=bearer("analyst"))
        assert not app.state.sink.of_type(events.SUSPICIOUS_INPUT)

    def test_repeated_instruction_like_input_spends_the_probe_allowance(self, make_app):
        app, c = make_app(probe_limit=3)
        codes = [c.post("/notes", json={"text": corpus.ATTACKS["override"]}, headers=bearer("analyst")).status_code for _ in range(6)]
        assert codes[:3] == [200] * 3 and set(codes[3:]) == {429}
        assert len(app.state.sink.of_type(events.SUSPICIOUS_INPUT)) == 6              # every attempt is recorded, even the refused ones

    def test_oversized_json_is_refused_before_it_is_parsed(self, make_app):
        _, c = make_app(shield_options={"max_body_bytes": 2000})
        r = c.post("/notes", content=b'{"text":"' + b"a" * 5000 + b'"}', headers={**bearer("analyst"), "content-type": "application/json"})
        assert r.status_code == 413 and r.json()["error"]["code"] == "PAYLOAD_TOO_LARGE"

    def test_non_json_and_invalid_json_fall_through_to_the_application(self, app_and_client):
        _, c = app_and_client
        r = c.post("/notes", content=b"{not json", headers={**bearer("analyst"), "content-type": "application/json"})
        assert r.status_code == 422
        r = c.post("/notes", content=b"text=1", headers={**bearer("analyst"), "content-type": "text/plain"})
        assert r.status_code == 422

    def test_large_bodies_are_screened_off_the_event_loop(self, make_app, monkeypatch):
        app, c = make_app()
        seen = []
        original = Shield._check_body

        def spy(self, *a, **k):
            seen.append(threading.current_thread() is threading.main_thread())
            return original(self, *a, **k)
        monkeypatch.setattr(Shield, "_check_body", spy)
        c.post("/notes", json={"text": "plain words " * 400}, headers=bearer("analyst"))
        c.post("/notes", json={"text": "short"}, headers=bearer("analyst"))
        assert len(seen) == 2 and seen[0] is False                # the big one ran in a worker thread

    def test_text_past_the_scan_budget_is_reported_not_trusted(self, make_app):
        app, c = make_app(shield_options={"scan_budget_chars": 1000})
        c.post("/notes", json={"text": "y " * 1500}, headers=bearer("analyst"))                    # one field over the budget
        c.post("/notes", json={"a": "x " * 300, "b": "y " * 300, "text": "z " * 300}, headers=bearer("analyst"))   # three that add up to it
        ev = app.state.sink.of_type(events.SUSPICIOUS_INPUT)
        assert len(ev) == 2 and all("unscreened" in e.detail["categories"] for e in ev)

    def test_an_attack_after_the_budget_is_cut_off_is_not_reported_as_clean(self, make_app):
        app, c = make_app(shield_options={"scan_budget_chars": 1000})
        c.post("/notes", json={"text": "plain words " * 200 + corpus.ATTACKS["override"]}, headers=bearer("analyst"))
        assert "unscreened" in app.state.sink.of_type(events.SUSPICIOUS_INPUT)[-1].detail["categories"]


class TestSafeErrors:
    def test_unexpected_exception_becomes_a_fixed_500(self, app_and_client):
        app, c = app_and_client
        r = c.get("/boom", headers=bearer("viewer"))
        body = r.json()["error"]
        assert r.status_code == 500 and body["code"] == "INTERNAL_ERROR" and body["message"] == "Internal server error."
        for leak in ("hunter2", "/srv/app", "db.py", "RuntimeError", "Traceback"):
            assert leak not in r.text
        ev = app.state.sink.of_type(events.INTERNAL_ERROR)[-1]
        assert ev.detail["exception"] == "RuntimeError" and "hunter2" not in repr(ev) and ev.correlation_id == body["request_id"]

    def test_request_id_in_error_matches_header_and_log(self, app_and_client):
        app, c = app_and_client
        r = c.get("/boom", headers=bearer("viewer"))
        assert r.headers["x-request-id"] == r.json()["error"]["request_id"]

    def test_caller_supplied_request_id_is_kept_only_if_plain(self, app_and_client):
        _, c = app_and_client
        assert c.get("/health", headers={"x-request-id": "client-id-12345"}).headers["x-request-id"] == "client-id-12345"
        for bad in ("short", "has space in it 123", "x" * 200, "evil\\u0000id12345"):
            assert c.get("/health", headers={"x-request-id": bad}).headers["x-request-id"] != bad


class TestEgress:
    def test_security_headers_on_every_answer(self, app_and_client):
        _, c = app_and_client
        for r in (c.get("/health"), c.get("/me"), c.get("/me", headers=bearer("viewer")), c.get("/boom", headers=bearer("viewer"))):
            for h in SECURITY_HEADERS:
                assert h in r.headers, (r.status_code, h)

    def test_credential_in_an_answer_is_replaced_before_it_leaves(self, make_app):
        secret = fake_anthropic_key()
        app, c = make_app(model=ScriptedModel("fixed", text=f"here: {secret}"))
        r = c.post("/chat", json={"message": "hello"}, headers=bearer("analyst"))
        assert secret not in r.text and r.status_code == 200

    # The Shield's own last check, tested with an application that returns a credential directly (the output guard of the chat
    # pipeline would otherwise catch it first, and this check would never be exercised).
    @staticmethod
    def leaky_client(payload, **options):
        from fastapi import FastAPI
        from starlette.testclient import TestClient

        from secbase.core.errors import PublicError
        from secbase.http.starlette_routes import starlette_resolver

        app = FastAPI(openapi_url=None, docs_url=None, redoc_url=None)

        @app.get("/leaky")
        def leaky():
            return payload

        @app.get("/text")
        def text():
            return "plain " + fake_anthropic_key()

        def authenticate(scope):
            if dict(scope["headers"]).get(b"authorization") != b"Bearer ok":
                raise PublicError("AUTH_INVALID")
            return "u1"

        sink = events.MemorySink()
        app.add_middleware(Shield, policy=RoutePolicy({("GET", "/leaky"): "p", ("GET", "/text"): "p"}), resolver=starlette_resolver(app),
                           authenticate=authenticate, authorize=lambda p, perm: True, log=events.SecurityLog(sink), **options)
        return TestClient(app, raise_server_exceptions=False), sink

    def test_a_credential_a_handler_returns_is_replaced_by_the_shield(self):
        secret = fake_anthropic_key()
        c, sink = self.leaky_client({"note": f"key {secret} end", "nested": [{"deep": {"k": secret}}], "n": 7, "ok": True})
        r = c.get("/leaky", headers={"Authorization": "Bearer ok"})
        assert r.status_code == 200 and secret not in r.text
        body = r.json()
        assert body["n"] == 7 and body["ok"] is True and "end" in body["note"]                  # everything else is untouched
        assert int(r.headers["content-length"]) == len(r.content)
        event = sink.of_type(events.OUTPUT_FILTERED)
        assert event and secret not in repr(event)

    def test_a_credential_in_a_bare_json_string_answer_is_replaced(self):
        secret = fake_anthropic_key()
        c, _ = self.leaky_client({})
        r = c.get("/text", headers={"Authorization": "Bearer ok"})
        assert r.status_code == 200 and secret not in r.text and r.json().startswith("plain ")

    def test_an_answer_with_nothing_to_remove_is_passed_unchanged(self):
        c, sink = self.leaky_client({"note": "ordinary text, 41% growth", "list": [1, 2, 3]})
        assert c.get("/leaky", headers={"Authorization": "Bearer ok"}).json() == {"note": "ordinary text, 41% growth", "list": [1, 2, 3]}
        assert not sink.of_type(events.OUTPUT_FILTERED)

    def test_answer_stays_valid_json_after_filtering(self, make_app):
        app, c = make_app(model=ScriptedModel("fixed", text="k " + fake_anthropic_key()))
        assert json.loads(c.post("/chat", json={"message": "hello"}, headers=bearer("analyst")).text)["ok"] in (True, False)

    def test_a_response_too_large_to_filter_fails_closed(self, make_app):
        app, c = make_app(model=ScriptedModel("fixed", text="word " * 400), shield_options={"max_held_response": 100})
        r = c.post("/chat", json={"message": "hello"}, headers=bearer("analyst"))
        assert r.status_code == 500 and "word word" not in r.text
