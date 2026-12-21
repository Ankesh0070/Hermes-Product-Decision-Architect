"""A small application wired to the baseline end to end. It is the living example in docs/INTEGRATION_GUIDE.md and the target the
contract tests in this package run against, which is what shows the baseline works on an application that is not the one its code was extracted from.

It has what most projects have: users with roles in tenants, a notes endpoint that stores free text, a chat endpoint, document
upload and a RAG question endpoint, a health probe, and one route that fails on purpose. Needs FastAPI (the `test` extra).

    app = create_app(tokens={"<secret token>": Principal("u1", "tenant-a", "analyst")}, model=ScriptedModel("compliant"))
"""
from dataclasses import dataclass
from typing import Callable, Mapping, Optional

from fastapi import FastAPI, Request
from pydantic import BaseModel, Field

from ..core import events, outputguard
from ..core.errors import PublicError
from ..http.asgi import PUBLIC, RoutePolicy, Shield
from ..http.starlette_routes import starlette_resolver
from ..pipeline import SecureChat, SecureRag
from ..profile import DEFAULT, Profile
from ..rag.chunks import CURATED, UPLOADED
from ..rag.ingest import IngestRefused, ingest
from ..rag.retrieval import Caller, InMemoryBackend, SecureRetriever

PERMISSIONS_BY_ROLE = {
    "viewer": frozenset({"self:read", "notes:read", "chat:use", "docs:read"}),
    "analyst": frozenset({"self:read", "notes:read", "notes:write", "chat:use", "docs:read", "docs:write"}),
    "admin": frozenset({"self:read", "notes:read", "notes:write", "chat:use", "docs:read", "docs:write", "docs:curate"}),
}

POLICY = RoutePolicy({
    ("GET", "/health"): PUBLIC,
    ("GET", "/me"): "self:read",
    ("GET", "/notes"): "notes:read",
    ("POST", "/notes"): "notes:write",
    ("POST", "/chat"): "chat:use",
    ("POST", "/documents"): "docs:write",
    ("POST", "/curated-documents"): "docs:curate",
    ("POST", "/ask"): "docs:read",
    ("GET", "/boom"): "self:read",
})


@dataclass(frozen=True)
class Principal:
    id: str
    tenant_id: str
    role: str

    @property
    def permissions(self) -> frozenset:
        return PERMISSIONS_BY_ROLE[self.role]


class NoteIn(BaseModel):
    text: str = Field(max_length=5000)


class ChatIn(BaseModel):
    message: str = Field(max_length=4000)
    history: list = Field(default_factory=list, max_length=40)


class DocIn(BaseModel):
    title: str = Field(default="", max_length=120)
    text: str = Field(max_length=300_000)
    type: str = "text/plain"


class AskIn(BaseModel):
    question: str = Field(max_length=2000)


def create_app(*, tokens: Mapping[str, Principal], model: Callable[[str, str], str], system_prompt: Optional[str] = None,
               profile: Profile = DEFAULT, sink: Optional[events.MemorySink] = None, probe_limit: int = 5,
               backend: Optional[InMemoryBackend] = None, boom_message: str = "database password=hunter2 at /srv/app/db.py",
               shield_options: Optional[dict] = None) -> FastAPI:
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)           # no schema or docs in production
    sink = sink if sink is not None else events.MemorySink()
    log = events.SecurityLog(sink, profile)
    backend = backend or InMemoryBackend()
    guard = outputguard.OutputGuard(profile)
    chat_kwargs = {"system_prompt": system_prompt} if system_prompt else {}
    chat = SecureChat(model, guard=guard, log=log, profile=profile, **chat_kwargs)
    rag = SecureRag(model, SecureRetriever(backend, log=log, profile=profile), guard=outputguard.OutputGuard(profile), log=log,
                    profile=profile, **chat_kwargs)
    notes: dict = {}                                                          # tenant -> [text]

    def cid(request: Request) -> str:
        return request.scope.get("secbase.correlation_id", "")

    @app.get("/health")
    def health():
        return {"status": "ok"}

    @app.get("/me")
    def me(request: Request):
        p = request.scope["principal"]
        return {"id": p.id, "tenant": p.tenant_id, "role": p.role}

    @app.get("/notes")
    def list_notes(request: Request):
        return {"notes": list(notes.get(request.scope["principal"].tenant_id, []))}

    @app.post("/notes")
    def add_note(body: NoteIn, request: Request):
        notes.setdefault(request.scope["principal"].tenant_id, []).append(body.text)       # stored exactly as sent
        return {"stored": True}

    @app.post("/chat")
    def chat_endpoint(body: ChatIn, request: Request):
        p = request.scope["principal"]
        reply = chat.reply(p.id, body.message, history=body.history, correlation_id=cid(request))
        return {"answer": reply.text, "ok": reply.ok}

    def _ingest(body: DocIn, request: Request, origin: str):
        p = request.scope["principal"]
        try:
            chunks, report = ingest(body.text, tenant_id=p.tenant_id, doc_id="d" + str(len(backend) + 1), declared_type=body.type,
                                    source=body.title, origin=origin, profile=profile, log=log, correlation_id=cid(request),
                                    uploader_id=p.id)
        except IngestRefused as err:
            raise PublicError("VALIDATION_ERROR", details=[{"loc": ["body", "text"], "msg": "This document cannot be accepted.",
                                                             "type": err.reason}])
        backend.add(chunks)
        return {"chunks": report.chunks, "held_for_review": report.quarantined_chunks}

    @app.post("/documents")
    def upload(body: DocIn, request: Request):
        return _ingest(body, request, UPLOADED)

    @app.post("/curated-documents")
    def upload_curated(body: DocIn, request: Request):
        return _ingest(body, request, CURATED)

    @app.post("/ask")
    def ask(body: AskIn, request: Request):
        p = request.scope["principal"]
        reply = rag.ask(Caller(p.id, p.tenant_id), body.question, correlation_id=cid(request))
        return {"answer": reply.text, "ok": reply.ok, "cited": list(reply.cited)}

    @app.get("/boom")
    def boom():
        raise RuntimeError(boom_message)

    def authenticate(scope):
        raw = dict(scope["headers"]).get(b"authorization", b"").decode("latin-1")
        scheme, _, token = raw.partition(" ")
        if scheme.lower() != "bearer" or not token:
            return None
        principal = tokens.get(token.strip())
        if principal is None:
            raise PublicError("AUTH_INVALID", headers={"WWW-Authenticate": "Bearer"}, event={"reason": "unknown_token"})
        scope["principal"] = principal
        return principal

    options = {"probe_limit_per_minute": probe_limit, "rate_limit_per_minute": 0, **(shield_options or {})}
    app.add_middleware(Shield, policy=POLICY, resolver=starlette_resolver(app), authenticate=authenticate,
                       authorize=lambda p, permission: permission in p.permissions, log=log, profile=profile, **options)
    app.state.sink, app.state.backend, app.state.log = sink, backend, log
    return app
