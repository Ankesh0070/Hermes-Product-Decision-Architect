"""The API error contract: one envelope, stable machine-readable codes (docs/API_ERRORS.md).

    {"error": {"code": "EVIDENCE_BLOCKED", "message": "...", "status": 409, "request_id": "req_...", "details": [...]},
     "detail": "..."}

`detail` is the pre-hardening field and keeps its old meaning (the message string; for request validation the
list of problems), so existing clients keep working. New clients should switch on `error.code`, never on text.
Codes are part of the public contract: add new ones freely, never rename or reuse one.
"""
from enum import Enum
from http import HTTPStatus
from typing import Any, Optional

from fastapi.exceptions import RequestValidationError
from starlette.exceptions import HTTPException as StarletteHTTPException
from starlette.responses import JSONResponse

from . import context


class ErrorCode(str, Enum):
    # authentication / authorization
    AUTH_REQUIRED = "AUTH_REQUIRED"
    AUTH_INVALID = "AUTH_INVALID"
    AUTH_NOT_CONFIGURED = "AUTH_NOT_CONFIGURED"
    FORBIDDEN = "FORBIDDEN"
    HTTPS_REQUIRED = "HTTPS_REQUIRED"
    ACTOR_MISMATCH = "ACTOR_MISMATCH"
    # traffic and input
    RATE_LIMITED = "RATE_LIMITED"
    PAYLOAD_TOO_LARGE = "PAYLOAD_TOO_LARGE"
    UNSUPPORTED_MEDIA_TYPE = "UNSUPPORTED_MEDIA_TYPE"
    VALIDATION_ERROR = "VALIDATION_ERROR"
    BAD_REQUEST = "BAD_REQUEST"
    # idempotency
    IDEMPOTENCY_KEY_INVALID = "IDEMPOTENCY_KEY_INVALID"
    IDEMPOTENCY_KEY_REQUIRED = "IDEMPOTENCY_KEY_REQUIRED"
    IDEMPOTENCY_KEY_REUSED = "IDEMPOTENCY_KEY_REUSED"
    IDEMPOTENCY_IN_PROGRESS = "IDEMPOTENCY_IN_PROGRESS"
    # routing
    ROUTE_NOT_FOUND = "ROUTE_NOT_FOUND"
    METHOD_NOT_ALLOWED = "METHOD_NOT_ALLOWED"
    # decision-domain rules
    NOT_FOUND = "NOT_FOUND"
    CONFLICT = "CONFLICT"
    ALREADY_DECIDED = "ALREADY_DECIDED"
    STALE_VERSION = "STALE_VERSION"
    EVIDENCE_BLOCKED = "EVIDENCE_BLOCKED"
    WARNINGS_NOT_ACKNOWLEDGED = "WARNINGS_NOT_ACKNOWLEDGED"
    INVALID_APPROVAL = "INVALID_APPROVAL"
    PROPOSAL_REJECTED = "PROPOSAL_REJECTED"
    INVALID_INPUT = "INVALID_INPUT"
    # server side
    INTERNAL_ERROR = "INTERNAL_ERROR"
    SERVICE_UNAVAILABLE = "SERVICE_UNAVAILABLE"
    UPSTREAM_UNAVAILABLE = "UPSTREAM_UNAVAILABLE"


# code -> (default HTTP status, security-event type recorded when the response is an error)
_META = {
    ErrorCode.AUTH_REQUIRED: (401, "AUTH_FAILED"),
    ErrorCode.AUTH_INVALID: (401, "AUTH_FAILED"),
    ErrorCode.AUTH_NOT_CONFIGURED: (503, "AUTH_FAILED"),
    ErrorCode.FORBIDDEN: (403, "ACCESS_DENIED"),
    ErrorCode.HTTPS_REQUIRED: (403, "ACCESS_DENIED"),
    ErrorCode.ACTOR_MISMATCH: (403, "ACCESS_DENIED"),
    ErrorCode.RATE_LIMITED: (429, "RATE_LIMITED"),
    ErrorCode.PAYLOAD_TOO_LARGE: (413, "INPUT_REJECTED"),
    ErrorCode.UNSUPPORTED_MEDIA_TYPE: (415, "INPUT_REJECTED"),
    ErrorCode.VALIDATION_ERROR: (422, "INPUT_REJECTED"),
    ErrorCode.BAD_REQUEST: (400, "INPUT_REJECTED"),
    ErrorCode.IDEMPOTENCY_KEY_INVALID: (400, "IDEMPOTENCY_REJECTED"),
    ErrorCode.IDEMPOTENCY_KEY_REQUIRED: (400, "IDEMPOTENCY_REJECTED"),
    ErrorCode.IDEMPOTENCY_KEY_REUSED: (422, "IDEMPOTENCY_REJECTED"),
    ErrorCode.IDEMPOTENCY_IN_PROGRESS: (409, "IDEMPOTENCY_REJECTED"),
    ErrorCode.ROUTE_NOT_FOUND: (404, "REQUEST_REJECTED"),
    ErrorCode.METHOD_NOT_ALLOWED: (405, "REQUEST_REJECTED"),
    ErrorCode.NOT_FOUND: (404, "ACTION_REJECTED"),
    ErrorCode.CONFLICT: (409, "ACTION_REJECTED"),
    ErrorCode.ALREADY_DECIDED: (409, "ACTION_REJECTED"),
    ErrorCode.STALE_VERSION: (409, "ACTION_REJECTED"),
    ErrorCode.EVIDENCE_BLOCKED: (409, "ACTION_REJECTED"),
    ErrorCode.WARNINGS_NOT_ACKNOWLEDGED: (422, "ACTION_REJECTED"),
    ErrorCode.INVALID_APPROVAL: (422, "ACTION_REJECTED"),
    ErrorCode.PROPOSAL_REJECTED: (422, "ACTION_REJECTED"),
    ErrorCode.INVALID_INPUT: (422, "ACTION_REJECTED"),
    ErrorCode.INTERNAL_ERROR: (500, "SERVER_ERROR"),
    ErrorCode.SERVICE_UNAVAILABLE: (503, "SERVER_ERROR"),
    ErrorCode.UPSTREAM_UNAVAILABLE: (503, "SERVER_ERROR"),
}

DEFAULT_STATUS = {c.value: s for c, (s, _) in _META.items()}
# Events that are not a failed request: something worth an operator's attention happened while the request was served
# (docs/CONFIDENTIALITY.md). They carry categories and field names, never the text.
NOTICE_EVENT_TYPES = ("OUTPUT_FILTERED", "ROUTE_PROBE", "SUSPICIOUS_INPUT")
EVENT_TYPES = tuple(sorted({e for _, e in _META.values()} | set(NOTICE_EVENT_TYPES)))
_EVENT_BY_CODE = {c.value: e for c, (_, e) in _META.items()}


def event_type_for(code: Optional[str]) -> str:
    return _EVENT_BY_CODE.get(code or "", "REQUEST_REJECTED")


class ApiError(StarletteHTTPException):
    """Raise anywhere (endpoint, dependency, middleware) to answer with the standard envelope.
    Subclasses Starlette's HTTPException so FastAPI re-raises it untouched instead of turning it into a 400."""

    def __init__(self, code: ErrorCode, message: str, *, status: Optional[int] = None, details: Any = None,
                 headers: Optional[dict] = None, event_detail: Optional[dict] = None):
        super().__init__(status_code=status or _META[code][0], detail=message, headers=headers)
        self.code = code
        self.details = details
        self.event_detail = event_detail or {}


def error_response(code: ErrorCode, status: int, message: str, *, details: Any = None, headers: Optional[dict] = None,
                   legacy_detail: Any = None, event_detail: Optional[dict] = None) -> JSONResponse:
    ctx = context.current()
    err = {"code": code.value, "message": message, "status": status, "request_id": ctx.request_id if ctx else None}
    if details:
        err["details"] = details
    if ctx is not None:
        ctx.error_code = code.value
        if event_detail:
            ctx.event_detail.update(event_detail)
    return JSONResponse({"error": err, "detail": message if legacy_detail is None else legacy_detail},
                        status_code=status, headers=headers)


# ---------- handlers ----------
_STATUS_TO_CODE = {400: ErrorCode.BAD_REQUEST, 404: ErrorCode.ROUTE_NOT_FOUND, 405: ErrorCode.METHOD_NOT_ALLOWED,
                   413: ErrorCode.PAYLOAD_TOO_LARGE, 415: ErrorCode.UNSUPPORTED_MEDIA_TYPE, 429: ErrorCode.RATE_LIMITED}


async def api_error_handler(request, exc: ApiError):
    return error_response(exc.code, exc.status_code, str(exc.detail), details=exc.details,
                          headers=exc.headers, event_detail=exc.event_detail)


async def http_exception_handler(request, exc: StarletteHTTPException):
    """Framework-raised errors (unknown route, wrong method, unreadable body) get the same envelope."""
    code = _STATUS_TO_CODE.get(exc.status_code,
                               ErrorCode.BAD_REQUEST if exc.status_code < 500 else ErrorCode.INTERNAL_ERROR)
    message = exc.detail if isinstance(exc.detail, str) else HTTPStatus(exc.status_code).phrase
    return error_response(code, exc.status_code, message, headers=exc.headers, legacy_detail=exc.detail)


def _clean_validation_errors(errors) -> list:
    """Keep where and why, never what: the offending value is not echoed back (it may be huge or secret)."""
    out = [{"loc": [p if isinstance(p, (int, str)) else str(p) for p in e.get("loc", ())],
            "msg": str(e.get("msg", "")), "type": str(e.get("type", ""))} for e in errors[:50]]
    if len(errors) > 50:
        out.append({"loc": [], "msg": f"{len(errors) - 50} more problems not shown", "type": "truncated"})
    return out


async def validation_error_handler(request, exc: RequestValidationError):
    problems = _clean_validation_errors(exc.errors())
    return error_response(ErrorCode.VALIDATION_ERROR, 422, "Request validation failed.", details=problems,
                          legacy_detail=problems,
                          event_detail={"fields": [".".join(str(p) for p in e["loc"]) for e in problems[:10]]})


def install_handlers(app) -> None:
    app.add_exception_handler(ApiError, api_error_handler)
    app.add_exception_handler(StarletteHTTPException, http_exception_handler)
    app.add_exception_handler(RequestValidationError, validation_error_handler)
