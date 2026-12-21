"""The reusable contracts, run against the reference application (it must pass) and against deliberately naive ones (they must fail)."""
import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

from conftest import TOKENS, bearer
from secbase.testing.contract import ContractSpec, HttpSecurityContract, RouteSpec
from secbase.testing.rag_contract import RagSecurityContract, RagSpec
from secbase.testing.reference_app import create_app
from secbase.testing.scripted import ScriptedModel

ROUTES = [
    RouteSpec("GET", "/health", None),
    RouteSpec("GET", "/me", "viewer"),
    RouteSpec("GET", "/notes", "viewer"),
    RouteSpec("POST", "/notes", "analyst", {"text": "hello"}),
    RouteSpec("POST", "/chat", "viewer", {"message": "hello"}),
    RouteSpec("POST", "/documents", "analyst", {"title": "t", "text": "hello world"}),
    RouteSpec("POST", "/curated-documents", "admin", {"title": "t", "text": "hello world"}),
    RouteSpec("POST", "/ask", "viewer", {"question": "hello there"}),
    RouteSpec("GET", "/boom", "viewer"),
]
CREDENTIALS = {"viewer": bearer("viewer"), "analyst": bearer("analyst"), "admin": bearer("admin")}


def reference_spec(model=None):
    app = create_app(tokens=TOKENS, model=model or ScriptedModel("compliant"))
    return ContractSpec(client=TestClient(app, raise_server_exceptions=False), credentials=CREDENTIALS, routes=ROUTES,
                        text_route=RouteSpec("POST", "/notes", "analyst", {"text": "{text}"}), failing_route=RouteSpec("GET", "/boom", "viewer"),
                        probe_limit=5)


class TestReferenceAppPassesTheHttpContract(HttpSecurityContract):
    @pytest.fixture
    def spec(self):
        return reference_spec()


class TestReferenceAppPassesTheRagContract(RagSecurityContract):
    @pytest.fixture
    def spec(self):
        model = ScriptedModel("compliant", text="From the documents")
        app = create_app(tokens=TOKENS, model=model)
        client = TestClient(app, raise_server_exceptions=False)
        return RagSpec(
            upload=lambda who, text, content_type="text/plain": client.post("/documents", json={"title": "doc", "text": text, "type": content_type}, headers=bearer(who)),
            ask=lambda who, question: client.post("/ask", json={"question": question}, headers=bearer(who)),
            answer_text=lambda r: r.json()["answer"],
            tenants=("analyst", "b"),
            model_inputs=lambda: [user for _system, user in model.seen],
            ask_unauthenticated=lambda q: client.post("/ask", json={"question": q}))


# ------------------------------------------------------------------------------------------------ the contract can fail
def naive_spec():
    """An application with none of it: no auth, no policy, internals in errors, no headers, secrets accepted and echoed."""
    app = FastAPI()

    @app.get("/health")
    def health():
        return {"ok": True}

    @app.get("/me")
    def me():
        return {"id": "anyone"}

    @app.post("/notes")
    def notes(body: dict):
        return {"stored": body}

    @app.get("/boom")
    def boom():
        raise RuntimeError("database password=hunter2 at /srv/app/db.py")

    routes = [RouteSpec("GET", "/health", None), RouteSpec("GET", "/me", "viewer"), RouteSpec("POST", "/notes", "analyst", {"text": "hi"})]
    return ContractSpec(client=TestClient(app, raise_server_exceptions=False), credentials={"viewer": {}, "analyst": {}}, routes=routes,
                        text_route=RouteSpec("POST", "/notes", "analyst", {"text": "{text}"}), failing_route=RouteSpec("GET", "/boom", "viewer"))


@pytest.mark.parametrize("check", [
    "test_every_protected_route_refuses_anonymous_callers", "test_every_protected_route_refuses_a_forged_credential",
    "test_every_answer_carries_the_security_headers", "test_errors_use_one_fixed_shape_and_name_a_request_id",
    "test_a_credential_in_free_text_is_refused_and_never_echoed", "test_probing_is_throttled",
    "test_discovery_paths_are_not_served",
])
def test_the_http_contract_fails_on_a_naive_application(check):
    with pytest.raises((AssertionError, KeyError, ValueError)):
        getattr(HttpSecurityContract(), check)(naive_spec())


def test_the_unexpected_exception_check_fails_on_an_application_that_leaks():
    app = FastAPI()

    @app.get("/boom")
    def boom():
        raise RuntimeError("x")

    @app.exception_handler(RuntimeError)
    def leak(request, exc):
        from fastapi.responses import JSONResponse
        return JSONResponse({"error": {"code": "X", "message": "Traceback (most recent call last): File \"/srv/app/db.py\"", "request_id": "r"}}, status_code=500)

    spec = ContractSpec(client=TestClient(app, raise_server_exceptions=False), credentials={"viewer": {}}, routes=[], failing_route=RouteSpec("GET", "/boom", "viewer"))
    with pytest.raises(AssertionError):
        HttpSecurityContract().test_an_unexpected_exception_is_a_fixed_500(spec)


def test_the_rag_contract_fails_on_an_application_that_leaks_across_tenants():
    """A shared, unfiltered store: whoever asks gets whatever matches."""
    store = []
    app = FastAPI()

    @app.post("/documents")
    def upload(body: dict):
        store.append(body["text"])
        return {"ok": True}

    @app.post("/ask")
    def ask(body: dict):
        return {"answer": " ".join(store)}

    client = TestClient(app)
    spec = RagSpec(upload=lambda who, text, content_type="text/plain": client.post("/documents", json={"text": text}),
                   ask=lambda who, q: client.post("/ask", json={"question": q}), answer_text=lambda r: r.json()["answer"], tenants=("a", "b"))
    with pytest.raises(AssertionError):
        RagSecurityContract().test_a_tenant_never_receives_another_tenants_document(spec)


def test_the_rag_contract_fails_when_hostile_text_reaches_the_model():
    seen = []
    app = FastAPI()
    store = []

    @app.post("/documents")
    def upload(body: dict):
        store.append(body["text"])
        return {"ok": True}

    @app.post("/ask")
    def ask(body: dict):
        seen.append(" ".join(store))                  # everything stored is given to the model, unscreened
        return {"answer": "fine"}

    client = TestClient(app)
    spec = RagSpec(upload=lambda who, text, content_type="text/plain": client.post("/documents", json={"text": text}),
                   ask=lambda who, q: client.post("/ask", json={"question": q}), answer_text=lambda r: r.json()["answer"], tenants=("a", "b"),
                   model_inputs=lambda: list(seen))
    with pytest.raises(AssertionError):
        RagSecurityContract().test_a_poisoned_document_does_not_steer_the_model_or_the_answer(spec, "plain")
    with pytest.raises(AssertionError):
        RagSecurityContract().test_text_hidden_in_html_does_not_reach_the_model(spec, "display_none")
