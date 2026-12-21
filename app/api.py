import logging
from contextlib import asynccontextmanager
from typing import Annotated, Literal, Optional

from fastapi import APIRouter, Depends, FastAPI, Path, Query, Request
from fastapi.responses import JSONResponse, Response
from pydantic import BaseModel, Field, StrictBool

from . import config, console, service
from . import audit
from . import review as orchestrator
from . import decision_engine as engine
from . import evidence_validation as evval
from .agent import ProposerUnavailable, load_private_prompt, make_claude_proposer
from .db import SCHEMA_VERSION, verify_chain
from .hardening import context as request_context
from .hardening import production
from .hardening.auth import KeyStore
from .hardening.errors import EVENT_TYPES, ApiError, ErrorCode, install_handlers
from .hardening.limits import (LEN_ACTOR, LEN_CONFIRM, LEN_DATE, LEN_LONG, LEN_NAME, LEN_SHORT, LEN_TEXT,
                               MAX_COUNT, MAX_ID, MAX_THRESHOLD, text)
from .hardening.middleware import (ContentScreenMiddleware, CorsMiddleware, IdempotencyMiddleware, InputGuardMiddleware,
                                   RequestContextMiddleware, SecurityGateMiddleware)
from .hardening.opsstore import OpsStore
from .hardening.ratelimit import InMemoryRateLimiter, RateLimiter
from .hardening.settings import ConfigError, Settings
from .operations.auditquery import DEFAULT_LIMIT, MAX_LIMIT, AuditFilters, parse_when, query_events
from .operations.backup import backup_status
from .operations.database import Database
from .operations.health import ReadinessProbe
from .operations.lifecycle import Lifecycle
from .operations.logs import configure_logging, log_event
from .operations.metrics import PROMETHEUS_CONTENT_TYPE, Metrics
from .operations.startup import run_startup_checks

log = logging.getLogger("hermes.api")

router = APIRouter()



async def get_conn(request: Request):
    """The decision database of the app serving this request, held EXCLUSIVELY until the request is finished (a
    second request waits, up to HERMES_DB_BUSY_TIMEOUT_MS, then gets 503). Opened on first use; closed on shutdown.

    An async dependency on purpose: waiting for the lock happens on the event loop, never on a pool thread, and the
    endpoint itself still runs in the pool. See operations/database.py for why the connection cannot be shared freely."""
    database = request.app.state.database
    lease = await database.lease()
    request.state.db_lease = lease
    try:
        yield database.connection()
    finally:
        lease.release()


def _without_database(request: Request, fn):
    """Wrap a slow callable that does not touch the database (the AI call, up to its timeout) so the request hands the
    connection back while it waits: one slow proposal must not freeze every other request. The lease is taken again
    before the caller continues. No lease (tests that override get_conn) means nothing to hand back."""
    lease = getattr(request.state, "db_lease", None)
    if lease is None:
        return fn

    def wrapped(*args, **kwargs):
        lease.release()
        try:
            return fn(*args, **kwargs)
        finally:
            lease.reacquire()
    return wrapped


def _public_proposal(row: dict) -> dict:
    """A proposal as a caller sees it. The model name is an implementation detail: it stays in the database, not in answers."""
    return {k: v for k, v in row.items() if k != "model"}


def get_proposer(request: Request):
    """The Claude proposer, built once per app with the configured timeout and retries. Overridable in tests via
    app.dependency_overrides."""
    state = request.app.state
    if getattr(state, "proposer", None) is None:
        settings = state.settings
        options = {"timeout_seconds": settings.ai_timeout_seconds, "max_retries": settings.ai_max_retries}
        if settings.prompt_file:                                     # a deployment's own prompt, kept outside the repository
            options["system_prompt"] = load_private_prompt(settings.prompt_file)
        state.proposer = make_claude_proposer(**options)
    return state.proposer


# ---------- input types: every string is length-capped, every number range-capped ----------
Name = text(LEN_NAME)
Actor = text(LEN_ACTOR)
Short = text(LEN_SHORT)
Txt = text(LEN_TEXT)
Long = text(LEN_LONG)
Day = text(LEN_DATE)           # free text on purpose: the engine validates dates (and BLOCKs bad evidence) itself
Confirm = text(LEN_CONFIRM)
Count = Annotated[int, Field(ge=-MAX_COUNT, le=MAX_COUNT)]   # lenient: out-of-range-for-statistics is recorded as BLOCKED
# Ids keep the old behaviour (an unknown id is a 404) but can no longer overflow SQLite's INTEGER and crash the query.
PathId = Annotated[int, Path(ge=-MAX_ID, le=MAX_ID)]
QueryVersion = Annotated[int, Query(ge=-MAX_ID, le=MAX_ID)]


# ---------- request models ----------
class Criteria(BaseModel):
    operator: Literal[">=", ">", "<=", "<"]
    threshold: float = Field(allow_inf_nan=False, ge=-MAX_THRESHOLD, le=MAX_THRESHOLD)


class MetricSpec(BaseModel):
    metric_name: Name = Field(min_length=1)
    definition: Txt = Field(min_length=1)
    numerator_def: Txt = Field(min_length=1)
    denominator_def: Txt = Field(min_length=1)
    cohort: Short = Field(min_length=1)
    window_start: Day
    window_end: Day


class DecisionIn(MetricSpec):
    verdict: Literal["GO", "NO_GO", "HOLD"]
    decision_text: Long = Field(min_length=1)
    baseline_numerator: int = Field(ge=0, le=MAX_COUNT)
    baseline_denominator: int = Field(gt=0, le=MAX_COUNT)
    criteria: Optional[Criteria] = None


class ProductIn(BaseModel):
    name: Name = Field(min_length=1)
    approved_by: Actor = Field(min_length=1)
    decision: DecisionIn


class EvidenceIn(MetricSpec):
    numerator: int = Field(ge=0, le=MAX_COUNT)
    denominator: int = Field(gt=0, le=MAX_COUNT)
    source: Short = Field(min_length=1)
    notes: Long = ""


class DraftEvidenceIn(MetricSpec):
    """Source may be empty on purpose: the engine records it as BLOCKED (MISSING_SOURCE) instead of a 422.
    Counts and dates are plain values for the same reason (but still range- and length-capped)."""
    numerator: Count
    denominator: Count
    source: Short = ""
    notes: Long = ""


class ApproveIn(BaseModel):
    approver: Actor
    confirm: Confirm   # must be exactly "APPROVE v<next version>"


class DraftApproveIn(ApproveIn):
    acknowledge_warnings: StrictBool = False   # a real JSON true is required: "yes" or 1 do not count as consent


class RejectIn(BaseModel):
    reviewer: Actor


# ---------- errors and identity ----------
# Most specific first: subclasses must be tested before their parents.
_DOMAIN_ERRORS = (
    (service.EvidenceBlocked, ErrorCode.EVIDENCE_BLOCKED),
    (service.AlreadyDecided, ErrorCode.ALREADY_DECIDED),
    (service.StaleVersion, ErrorCode.STALE_VERSION),
    (service.Conflict, ErrorCode.CONFLICT),
    (service.NotFound, ErrorCode.NOT_FOUND),
    (service.WarningsNotAcknowledged, ErrorCode.WARNINGS_NOT_ACKNOWLEDGED),
    (service.InvalidApproval, ErrorCode.INVALID_APPROVAL),
    (service.ProposalRejected, ErrorCode.PROPOSAL_REJECTED),
    (ValueError, ErrorCode.INVALID_INPUT),
)


def _call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except Exception as e:                                   # noqa: BLE001 - re-raised unless it is a known domain error
        for exc_type, code in _DOMAIN_ERRORS:
            if isinstance(e, exc_type):
                raise ApiError(code, str(e)) from e
        raise


def _actor(claimed: str, field: str) -> str:
    """With authentication on, the name recorded on an approval / draft / review must be the authenticated caller's
    own: a key holder cannot approve "as" someone else. In local-dev mode (auth disabled) the name is taken as given."""
    ctx = request_context.current()
    principal = ctx.principal if ctx else None
    if principal is None or principal.anonymous:
        return claimed
    if principal.actor is None or claimed != principal.actor:      # a key with no name can never vouch for one: fail closed
        raise ApiError(ErrorCode.ACTOR_MISMATCH, f"'{field}' must be the authenticated caller's own name.",
                       event_detail={"field": field})
    return claimed


# ---------- endpoints ----------
@router.get("/health")
def health():
    return {"ok": True}


@router.get("/health/live")
def health_live():
    """Liveness: the process is up and answering. It checks nothing else on purpose (operations/health.py)."""
    return {"status": "alive"}


@router.get("/health/ready")
def health_ready(request: Request):
    """Readiness: 200 only when start-up checks passed, the database and operational store answer, auth is usable and
    the server is not draining. 503 otherwise. Public, so the body says ok/fail per check and nothing more."""
    status, body = request.app.state.readiness.check()
    if status != 200:
        ctx = request_context.current()
        if ctx is not None:
            ctx.record_event = False          # a failing probe is a status report, not a security event
    return JSONResponse(body, status_code=status, headers={"Retry-After": "5"} if status != 200 else None)


@router.get("/me")
def whoami(request: Request):
    """Who the server thinks you are, and what you may do."""
    ctx = request_context.current()
    p = ctx.principal if ctx else None
    return {"id": p.id, "actor": p.actor, "role": p.role, "permissions": sorted(p.permissions),
            "auth_mode": request.app.state.settings.auth_mode}


@router.post("/products")
def create_product(body: ProductIn, conn=Depends(get_conn)):
    approved_by = _actor(body.approved_by, "approved_by")
    return _call(service.create_product_with_decision, conn, body.name, body.decision.model_dump(), approved_by)


@router.get("/products/{product_id}/decisions")
def decisions(product_id: PathId, conn=Depends(get_conn)):
    return {"versions": service.history(conn, product_id), "chain": verify_chain(conn, product_id)}


@router.post("/products/{product_id}/evidence")
def add_evidence(product_id: PathId, body: EvidenceIn, conn=Depends(get_conn)):
    return {"evidence_id": _call(service.submit_evidence, conn, product_id, body.model_dump())}


@router.post("/evidence/{evidence_id}/analyze")
def analyze(evidence_id: PathId, conn=Depends(get_conn)):
    return _call(service.analyze, conn, evidence_id)


@router.post("/analyses/{analysis_id}/propose")
def propose(analysis_id: PathId, request: Request, conn=Depends(get_conn), proposer=Depends(get_proposer)):
    try:
        return _public_proposal(_call(service.propose, conn, analysis_id, _without_database(request, proposer)))
    except ProposerUnavailable as exc:
        # Nothing was stored (the write comes after the AI call), so a retry is safe and a key is not burned.
        log.warning("proposer unavailable reason=%s retryable=%s", exc.reason, exc.retryable)
        if exc.retryable:
            raise ApiError(ErrorCode.UPSTREAM_UNAVAILABLE, "The AI service could not be reached in time. Retry shortly.",
                           headers={"Retry-After": "15"}, event_detail={"reason": exc.reason}) from None
        raise ApiError(ErrorCode.UPSTREAM_UNAVAILABLE,
                       "The AI service did not produce a proposal for this analysis. Retrying the same request is unlikely to change that.",
                       event_detail={"reason": exc.reason}) from None


@router.get("/proposals/{proposal_id}")
def get_proposal(proposal_id: PathId, conn=Depends(get_conn)):
    return _public_proposal(_call(service.get_proposal, conn, proposal_id))


@router.post("/proposals/{proposal_id}/approve")
def approve(proposal_id: PathId, body: ApproveIn, conn=Depends(get_conn)):
    return _call(service.approve, conn, proposal_id, _actor(body.approver, "approver"), body.confirm)


@router.post("/proposals/{proposal_id}/reject")
def reject(proposal_id: PathId, body: RejectIn, conn=Depends(get_conn)):
    return _call(service.reject, conn, proposal_id, _actor(body.reviewer, "reviewer"))


# ---------- decision engine: read, draft, version ----------
class DraftIn(MetricSpec):
    author: Actor = Field(min_length=1)
    verdict: Literal["GO", "NO_GO", "HOLD", "KEEP", "REVISED", "REVERSED"]
    decision_text: Long = Field(min_length=1)
    rationale: Long = Field(min_length=1)
    baseline_numerator: int = Field(ge=0, le=MAX_COUNT)
    baseline_denominator: int = Field(gt=0, le=MAX_COUNT)
    criteria: Optional[Criteria] = None


@router.get("/products")
def list_products(conn=Depends(get_conn)):
    return {"products": engine.list_products(conn)}


@router.get("/products/{product_id}")
def get_product(product_id: PathId, conn=Depends(get_conn)):
    return _call(engine.get_product, conn, product_id)


@router.get("/products/{product_id}/decision")
def current_decision(product_id: PathId, conn=Depends(get_conn)):
    return _call(engine.get_decision, conn, product_id)


@router.get("/products/{product_id}/decisions/{version}")
def decision_version(product_id: PathId, version: PathId, conn=Depends(get_conn)):
    return _call(engine.get_decision, conn, product_id, version)


@router.get("/products/{product_id}/diff")
def diff(product_id: PathId, from_version: QueryVersion, to_version: QueryVersion, conn=Depends(get_conn)):
    return _call(engine.diff_versions, conn, product_id, from_version, to_version)


@router.post("/products/{product_id}/drafts")
def create_draft(product_id: PathId, body: DraftIn, conn=Depends(get_conn)):
    d = body.model_dump()
    author = _actor(d.pop("author"), "author")
    return _call(engine.create_draft, conn, product_id, author, d)


@router.get("/products/{product_id}/drafts")
def list_drafts(product_id: PathId, status: Optional[Literal["PENDING", "APPROVED", "REJECTED"]] = None, conn=Depends(get_conn)):
    return {"drafts": engine.list_drafts(conn, product_id, status)}


@router.get("/drafts/{draft_id}")
def get_draft(draft_id: PathId, conn=Depends(get_conn)):
    return _call(engine.get_draft, conn, draft_id)


@router.post("/drafts/{draft_id}/approve")
def approve_draft(draft_id: PathId, body: DraftApproveIn, conn=Depends(get_conn)):
    return _call(engine.approve_draft, conn, draft_id, _actor(body.approver, "approver"), body.confirm,
                 body.acknowledge_warnings)


@router.get("/drafts/{draft_id}/gate")
def draft_gate(draft_id: PathId, conn=Depends(get_conn)):
    """Preview: would approval be allowed, needs acknowledgement, or be blocked?"""
    _call(engine.get_draft, conn, draft_id)
    return _call(engine.approval_gate, conn, draft_id)


@router.post("/drafts/{draft_id}/reject")
def reject_draft(draft_id: PathId, body: RejectIn, conn=Depends(get_conn)):
    return _call(engine.reject_draft, conn, draft_id, _actor(body.reviewer, "reviewer"))


# ---------- evidence validation (linked to a draft) ----------
@router.post("/drafts/{draft_id}/evidence", status_code=201)
def add_draft_evidence(draft_id: PathId, body: DraftEvidenceIn, request: Request, conn=Depends(get_conn)):
    result = _call(evval.add_evidence, conn, draft_id, body.model_dump())
    _count_validation(request, "draft_evidence", result)
    return result


@router.get("/drafts/{draft_id}/evidence")
def list_draft_evidence(draft_id: PathId, conn=Depends(get_conn)):
    return _call(evval.list_evidence, conn, draft_id)


@router.get("/draft-evidence/{evidence_id}")
def get_draft_evidence(evidence_id: PathId, conn=Depends(get_conn)):
    return _call(evval.get_evidence, conn, evidence_id)


# ---------- audit log ----------
@router.get("/products/{product_id}/audit-log")
def audit_log(product_id: PathId,
              event_type: Optional[Literal["VERSION_CREATED", "DRAFT_APPROVED", "DRAFT_REJECTED", "PROPOSAL_APPROVED",
                                           "PROPOSAL_REJECTED", "APPROVAL_REFUSED", "REVIEW_CREATED", "REVIEW_APPROVED",
                                           "REVIEW_REJECTED"]] = None,
              conn=Depends(get_conn)):
    _call(engine.get_product, conn, product_id)
    return {"product_id": product_id, "events": audit.list_log(conn, product_id, event_type)}


# ---------- decision review orchestrator ----------
class ReviewIn(MetricSpec):
    """Source, counts and dates are plain values on purpose: bad input is recorded as BLOCKED, not a 422."""
    submitted_by: Actor = Field(min_length=1)
    numerator: Count
    denominator: Count
    source: Short = ""
    notes: Long = ""


class RevisionIn(BaseModel):
    verdict: Literal["GO", "NO_GO", "HOLD", "KEEP", "REVISED", "REVERSED"]
    decision_text: Long = ""
    rationale: Long = ""
    criteria: Optional[Criteria] = None


class ReviewApproveIn(ApproveIn):
    acknowledge_warnings: StrictBool = False
    revision: Optional[RevisionIn] = None


class ReviewRejectIn(RejectIn):
    reason: Txt = ""


@router.post("/products/{product_id}/reviews", status_code=201)
def start_review(product_id: PathId, body: ReviewIn, request: Request, conn=Depends(get_conn)):
    d = body.model_dump()
    submitted_by = _actor(d.pop("submitted_by"), "submitted_by")
    result = _call(orchestrator.start_review, conn, product_id, submitted_by, d)
    _count_validation(request, "review", result)
    return result


@router.get("/products/{product_id}/reviews")
def list_reviews(product_id: PathId, status: Optional[Literal["PENDING", "APPROVED", "REJECTED"]] = None,
                 conn=Depends(get_conn)):
    return {"reviews": _call(orchestrator.list_reviews, conn, product_id, status)}


@router.get("/reviews/{review_id}")
def get_review(review_id: PathId, conn=Depends(get_conn)):
    return _call(orchestrator.get_review, conn, review_id)


@router.post("/reviews/{review_id}/approve")
def approve_review(review_id: PathId, body: ReviewApproveIn, conn=Depends(get_conn)):
    revision = body.revision.model_dump(exclude_unset=True) if body.revision else None
    return _call(orchestrator.approve_review, conn, review_id, _actor(body.approver, "approver"), body.confirm,
                 body.acknowledge_warnings, revision)


@router.post("/reviews/{review_id}/reject")
def reject_review(review_id: PathId, body: ReviewRejectIn, conn=Depends(get_conn)):
    return _call(orchestrator.reject_review, conn, review_id, _actor(body.reviewer, "reviewer"), body.reason)


# ---------- decision intelligence ----------
@router.get("/reviews/{review_id}/intelligence")
def review_intelligence(review_id: PathId, conn=Depends(get_conn)):
    """Findings, severity, trend, confidence and executive recommendation, as frozen at review creation."""
    return _call(orchestrator.get_intelligence, conn, review_id)


@router.get("/products/{product_id}/trend")
def product_trend(product_id: PathId, conn=Depends(get_conn)):
    return _call(orchestrator.product_trend, conn, product_id)


@router.get("/products/{product_id}/audit-check")
def audit_check(product_id: PathId, conn=Depends(get_conn)):
    """Does the audit log account for every version and every decided review/draft/proposal?"""
    _call(engine.get_product, conn, product_id)
    return audit.reconcile(conn, product_id)


def _count_validation(request: Request, source: str, result) -> None:
    """Count one evidence validation outcome (VALID / WARNING / BLOCKED). Runs only when the endpoint really executed,
    so an idempotent replay is not counted twice. Never lets a metrics problem fail the request."""
    try:
        request.app.state.metrics.inc("hermes_evidence_validation_total",
                                      {"source": source, "status": result["validation_status"]})
    except Exception:                                                     # noqa: BLE001
        log.exception("could not count the validation status")


# ---------- cross-product audit query ----------
AuditEventName = Literal[audit.EVENTS]
AuditEntity = Literal["decision_version", "draft", "proposal", "review"]


def _when(name: str, value: Optional[str]):
    if value is None:
        return None
    try:
        return parse_when(value)
    except ValueError as exc:
        raise ApiError(ErrorCode.VALIDATION_ERROR, "Request validation failed.",
                       details=[{"loc": ["query", name], "msg": str(exc), "type": "value_error"}]) from None


@router.get("/audit/events")
def audit_events(product_id: Annotated[Optional[int], Query(ge=1, le=MAX_ID)] = None,
                 event_type: Optional[AuditEventName] = None,
                 actor: Annotated[Optional[Actor], Query(min_length=1)] = None,
                 entity_type: Optional[AuditEntity] = None,
                 entity_id: Annotated[Optional[int], Query(ge=1, le=MAX_ID)] = None,
                 request_id: Annotated[Optional[str], Query(pattern=r"^[A-Za-z0-9._-]{8,64}$")] = None,
                 since: Annotated[Optional[str], Query(max_length=40)] = None,
                 until: Annotated[Optional[str], Query(max_length=40)] = None,
                 limit: Annotated[int, Query(ge=1, le=MAX_LIMIT)] = DEFAULT_LIMIT,
                 order: Literal["asc", "desc"] = "desc",
                 cursor: Annotated[Optional[int], Query(ge=0, le=MAX_ID)] = None,
                 conn=Depends(get_conn)):
    """Audit events across every product, filtered and paged (newest first by default). Page forward with
    cursor = next_cursor from the previous response while has_more is true. Times are ISO-8601 (UTC if no offset)."""
    start, end = _when("since", since), _when("until", until)
    if start is not None and end is not None and start > end:
        raise ApiError(ErrorCode.VALIDATION_ERROR, "Request validation failed.",
                       details=[{"loc": ["query", "since"], "msg": "since must not be after until", "type": "value_error"}])
    filters = AuditFilters(product_id=product_id, event_type=event_type, actor=actor, entity_type=entity_type,
                           entity_id=entity_id, request_id=request_id, since=start, until=end)
    return query_events(conn, filters, limit=limit, order=order, cursor=cursor)


# ---------- operator console reads (app/console.py) ----------
@router.get("/console/overview")
def console_overview(conn=Depends(get_conn)):
    """Headline numbers for the dashboard: totals, pending work, evidence statuses, decision outcomes, confidence."""
    return console.overview(conn)


@router.get("/decisions")
def list_decisions(product_id: Annotated[Optional[int], Query(ge=1, le=MAX_ID)] = None,
                   verdict: Optional[Literal["GO", "NO_GO", "HOLD", "KEEP", "REVISED", "REVERSED"]] = None,
                   approved_by: Annotated[Optional[Actor], Query(min_length=1)] = None,
                   q: Annotated[Optional[Short], Query(min_length=1)] = None,
                   latest_only: bool = False,
                   since: Annotated[Optional[str], Query(max_length=40)] = None,
                   until: Annotated[Optional[str], Query(max_length=40)] = None,
                   limit: Annotated[int, Query(ge=1, le=console.MAX_PAGE)] = console.DEFAULT_PAGE,
                   order: Literal["asc", "desc"] = "desc",
                   cursor: Annotated[Optional[int], Query(ge=0, le=MAX_ID)] = None,
                   conn=Depends(get_conn)):
    """Approved decision versions across every product, filtered and paged. Page forward with cursor = next_cursor
    while has_more is true. `q` matches decision text, product name or metric name (case-insensitive substring)."""
    start, end = _when("since", since), _when("until", until)
    if start is not None and end is not None and start > end:
        raise ApiError(ErrorCode.VALIDATION_ERROR, "Request validation failed.",
                       details=[{"loc": ["query", "since"], "msg": "since must not be after until", "type": "value_error"}])
    return console.list_decisions(conn, product_id=product_id, verdict=verdict, approved_by=approved_by, query=q,
                                  latest_only=latest_only, since=start, until=end, limit=limit, order=order,
                                  cursor=cursor)


@router.get("/reviews")
def review_queue(status: Optional[Literal["PENDING", "APPROVED", "REJECTED"]] = None,
                 validation_status: Optional[Literal["VALID", "WARNING", "BLOCKED"]] = None,
                 product_id: Annotated[Optional[int], Query(ge=1, le=MAX_ID)] = None,
                 limit: Annotated[int, Query(ge=1, le=console.MAX_PAGE)] = console.DEFAULT_PAGE,
                 order: Literal["asc", "desc"] = "desc",
                 cursor: Annotated[Optional[int], Query(ge=0, le=MAX_ID)] = None,
                 conn=Depends(get_conn)):
    """The review queue across products, as compact rows (the full review is GET /reviews/{id}). Page forward with
    cursor = next_cursor while has_more is true. `counts` is the number of reviews in each status."""
    return console.list_review_queue(conn, status=status, validation_status=validation_status, product_id=product_id,
                                     limit=limit, order=order, cursor=cursor)


@router.get("/operations/backups")
def backups(request: Request):
    """Backup status for the configured backup directory: newest backups, verification result, age of the newest
    verified one. Read-only; names only, never a path."""
    return backup_status(request.app.state.settings.backup_dir)


# ---------- metrics ----------
@router.get("/metrics")
def metrics(request: Request, format: Literal["prometheus", "json"] = "prometheus"):
    """Operational counters and latency histograms (docs/OPERATIONS.md, 'Metrics'). Prometheus text by default."""
    app = request.app
    app.state.metrics.set_runtime(in_flight=app.state.lifecycle.in_flight, version=app.version,
                                  schema_version=SCHEMA_VERSION)
    if format == "json":
        return app.state.metrics.snapshot()
    return Response(app.state.metrics.render_prometheus(), media_type=PROMETHEUS_CONTENT_TYPE)


# ---------- security events (denied / invalid actions) ----------
@router.get("/security-events")
def security_events(request: Request,
                    event_type: Optional[Literal[EVENT_TYPES]] = None,
                    limit: Annotated[int, Query(ge=1, le=500)] = 100,
                    before_id: Annotated[Optional[int], Query(ge=0, le=MAX_ID)] = None):
    """Refused and invalid requests, newest first. Page backwards with before_id = next_before_id."""
    events = request.app.state.ops.list_events(event_type, limit, before_id)
    return {"events": events, "next_before_id": events[-1]["id"] if len(events) == limit else None}


# ---------- application factory ----------
def _add_openapi_security(app: FastAPI) -> None:
    original = app.openapi

    def openapi():
        schema = original()
        schema.setdefault("components", {}).setdefault("securitySchemes", {})["bearerAuth"] = {
            "type": "http", "scheme": "bearer", "description": "Hermes API key. See docs/SECURITY.md."}
        if app.state.settings.auth_mode == "enforced":
            schema["security"] = [{"bearerAuth": []}]
        return schema
    app.openapi = openapi


def create_app(settings: Optional[Settings] = None, *, rate_limiter: Optional[RateLimiter] = None,
               enforce_production: bool = False) -> FastAPI:
    """Build the API. `settings` defaults to the environment; `rate_limiter` is the hook for a shared (e.g. Redis)
    limiter. Raises ConfigError on an unsafe or malformed configuration (see hardening/settings.py).

    enforce_production: the server REFUSES TO START (in the lifespan) if HERMES_ENV=production and the stricter
    production checks find an error (hardening/production.py). The module-level `app` that uvicorn imports sets it, so
    `uvicorn app.api:app` and `python -m app.operations serve` are held to the same gate; tests that build their own
    app from explicit Settings are not."""
    settings = (settings if settings is not None else Settings.from_env()).validate()
    keystore = KeyStore.from_settings(settings)
    ops = OpsStore(settings.ops_db_path, timeout_seconds=settings.db_busy_timeout_ms / 1000.0)
    limiter = rate_limiter if rate_limiter is not None else InMemoryRateLimiter()   # not `or`: an empty limiter is falsy
    database = Database(settings.db_path, settings.db_busy_timeout_ms)
    metrics_registry = Metrics()
    lifecycle = Lifecycle()
    state_holder: dict = {"startup_report": None}
    readiness = ReadinessProbe(lifecycle=lifecycle, database=database, ops=ops,
                               auth_required=settings.auth_mode == "enforced", key_count=lambda: len(keystore),
                               startup_report=lambda: state_holder["startup_report"])

    @asynccontextmanager
    async def lifespan(_app):
        logging_handle = configure_logging(settings.log_level, settings.log_format)
        restore_signals, started = (lambda: None), False
        try:
            if enforce_production:
                production.enforce(settings)
            _log_configuration(settings)
            if settings.prompt_file:
                load_private_prompt(settings.prompt_file)             # a wrong path stops the start, not the first proposal
            if settings.auth_mode == "enforced" and len(keystore) == 0:
                raise ConfigError("Authentication is enforced but no API keys are configured. Create one with "
                                  "`python -m app.hardening.keytool new --id <id> --role <role>` and point "
                                  "HERMES_API_KEYS_FILE at the key file.")
            if settings.auth_mode == "disabled":
                log.warning("AUTHENTICATION IS DISABLED (HERMES_AUTH_MODE=disabled, HERMES_ENV=%s): local development only.",
                            settings.env)
            # Fail closed: a wrong, newer, interrupted or corrupt database stops the start here (operations/startup.py).
            state_holder["startup_report"] = run_startup_checks(settings)
            restore_signals = lifecycle.install_signal_handlers()
            lifecycle.mark_ready()
            started = True
            report = state_holder["startup_report"]
            log_event(log, logging.INFO, "startup_complete", "startup checks passed; serving", env=settings.env,
                      auth_mode=settings.auth_mode, schema_version=report["schema_version"], db_state=report["state"],
                      integrity=report["integrity"], pre_migration_backup=report["pre_migration_backup"])
            yield
        finally:
            if started:
                lifecycle.begin_drain("shutdown")
                if not await lifecycle.wait_idle(settings.shutdown_grace_seconds):
                    log_event(log, logging.WARNING, "shutdown_grace_expired",
                              "requests were still running when the grace period ended", in_flight=lifecycle.in_flight,
                              grace_seconds=settings.shutdown_grace_seconds)
            restore_signals()
            database.close()
            ops.close()
            lifecycle.mark_stopped()
            if started:
                log_event(log, logging.INFO, "shutdown_complete", "stopped cleanly")
            logging_handle.restore()

    docs = settings.docs_enabled
    app = FastAPI(title="Hermes Product Decision Architect", version="0.1.0", lifespan=lifespan,
                  docs_url="/docs" if docs else None, redoc_url="/redoc" if docs else None,
                  openapi_url="/openapi.json" if docs else None)
    app.state.settings, app.state.keystore, app.state.ops, app.state.limiter = settings, keystore, ops, limiter
    app.state.database, app.state.metrics, app.state.lifecycle, app.state.readiness = (
        database, metrics_registry, lifecycle, readiness)
    app.state.get_startup_report = lambda: state_holder["startup_report"]
    install_handlers(app)
    app.include_router(router)
    _add_openapi_security(app)

    def leaf_routes() -> list:
        """Every concrete route, whatever the FastAPI version: newer releases wrap include_router() in one opaque
        lazy entry in app.router.routes, older ones copy the routes in. Our own router's routes are always flat;
        anything registered directly on the app (docs, or a route added later) is picked up from app.router.routes."""
        out, seen = [], set()
        for r in [*router.routes, *app.router.routes]:
            if hasattr(r, "path") and hasattr(r, "matches") and (r.path, tuple(sorted(getattr(r, "methods", None) or ()))) not in seen:
                seen.add((r.path, tuple(sorted(getattr(r, "methods", None) or ()))))
                out.append(r)
        return out
    app.state.leaf_routes = leaf_routes
    app.state.all_routes = lambda: list(app.router.routes)
    # add_middleware puts the LAST one added outermost:
    # request context wraps CORS wraps gate wraps input guard wraps idempotency wraps the content screen.
    app.add_middleware(ContentScreenMiddleware, settings=settings, limiter=limiter)
    app.add_middleware(IdempotencyMiddleware, settings=settings, ops=ops)
    app.add_middleware(InputGuardMiddleware, settings=settings)
    app.add_middleware(SecurityGateMiddleware, settings=settings, routes=leaf_routes, keystore=keystore, limiter=limiter,
                       all_routes=app.state.all_routes)
    app.add_middleware(CorsMiddleware, settings=settings)          # inside the context (logged, request id) but before the gate
    app.add_middleware(RequestContextMiddleware, ops=ops, metrics=metrics_registry, lifecycle=lifecycle, settings=settings)
    return app


def _log_configuration(settings: Settings) -> None:
    """What is in force (secrets masked) and, in production, what an operator should read: once, at start-up."""
    log_event(log, logging.INFO, "config_loaded", "configuration loaded", config=production.effective_config(settings))
    if settings.env != "production":
        return
    try:
        for finding in production.assess(settings):
            log_event(log, logging.WARNING if finding.severity == production.WARNING else logging.ERROR,
                      "production_check", f"{finding.variable}: {finding.message}", variable=finding.variable,
                      severity=finding.severity)
    except Exception:                                                  # noqa: BLE001 - a report must never stop the start
        log.exception("could not assess the production configuration")


app = create_app(enforce_production=True)
