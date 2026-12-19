"""Pure-ASGI middleware, outermost first:

    RequestContext  -> request id, security headers, last-resort 500, access log, security events
    SecurityGate    -> authenticate, authorize (default deny), rate limit
    InputGuard      -> body size and content type
    Idempotency     -> Idempotency-Key replay protection for POST
    (FastAPI app)

Pure ASGI (not BaseHTTPMiddleware) so request bodies can be re-fed and contextvars reach the endpoints.
Every refusal is built by errors.error_response(), so all layers speak the same envelope.
"""
import hashlib
import json
import logging
import math
import re
import sqlite3
import time
from typing import Optional

from starlette.datastructures import Headers, MutableHeaders
from starlette.responses import Response
from starlette.routing import Match

from . import context
from .auth import DEV_PRINCIPAL, KeyStore
from .context import RequestContext
from .errors import ApiError, ErrorCode, error_response, event_type_for
from .opsstore import OpsStore
from .policy import PUBLIC, ROLE_PERMISSIONS, ROUTE_POLICY
from .ratelimit import RateLimiter
from .settings import Settings

access_log = logging.getLogger("hermes.access")
log = logging.getLogger("hermes.hardening")

SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Cache-Control": "no-store",
    "X-Frame-Options": "DENY",
    "Referrer-Policy": "no-referrer",
}
MUTATING = frozenset({"POST", "PUT", "PATCH", "DELETE"})
BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})
IDEMPOTENCY_KEY_RE = re.compile(r"[A-Za-z0-9._:-]{8,128}")
MAX_STORED_RESPONSE = 1024 * 1024


async def _reject(scope, receive, send, err: ApiError) -> None:
    resp = error_response(err.code, err.status_code, str(err.detail), details=err.details,
                          headers=err.headers, event_detail=err.event_detail)
    await resp(scope, receive, send)


# ---------------------------------------------------------------------------------------------------------------
class RequestContextMiddleware:
    def __init__(self, app, *, ops: OpsStore):
        self.app = app
        self.ops = ops

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        client = scope.get("client") or ("unknown", 0)
        ctx = RequestContext(
            request_id=context.sanitize_request_id(Headers(scope=scope).get("x-request-id")),
            method=scope["method"], path=scope["path"], client_ip=str(client[0]))
        scope["hermes.ctx"] = ctx
        token = context.activate(ctx)
        started = False

        async def send_wrapper(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                ctx.status = message["status"]
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = ctx.request_id
                for name, value in SECURITY_HEADERS.items():
                    headers.setdefault(name, value)
            await send(message)

        try:
            try:
                await self.app(scope, receive, send_wrapper)
            except Exception as exc:                                  # noqa: BLE001 - last line of defence
                log.error("unhandled %s on %s %s request_id=%s", type(exc).__name__, ctx.method, ctx.route or ctx.path,
                          ctx.request_id, exc_info=True)
                if started:
                    raise                                             # headers are gone; let the server drop the connection
                ctx.event_detail["exception"] = type(exc).__name__    # class only: messages may carry data
                if isinstance(exc, sqlite3.OperationalError) and "locked" in str(exc).lower():
                    resp = error_response(ErrorCode.SERVICE_UNAVAILABLE, 503, "The database is busy; retry shortly.",
                                          headers={"Retry-After": "1"})
                else:
                    resp = error_response(ErrorCode.INTERNAL_ERROR, 500, "Internal server error.")
                await resp(scope, receive, send_wrapper)
        finally:
            context.deactivate(token)
            self._finish(ctx)

    def _finish(self, ctx: RequestContext) -> None:
        status = ctx.status or 0
        principal = ctx.principal
        access_log.info(json.dumps({
            "request_id": ctx.request_id, "method": ctx.method, "route": ctx.route or "(unmatched)", "status": status,
            "ms": round((time.monotonic() - ctx.started) * 1000, 1), "principal": getattr(principal, "id", None),
            "error": ctx.error_code, "replay": ctx.idempotent_replay or None}))
        if status < 400 or not ctx.record_event:
            return
        if ctx.method in ("GET", "HEAD") and status == 404:           # a missing record on a read is not a security event
            return
        code = ctx.error_code or "HTTP_ERROR"
        self.ops.record_event(
            request_id=ctx.request_id, event_type=event_type_for(code), error_code=code, status=status,
            method=ctx.method, route=ctx.route or "(unmatched)", path=ctx.path,
            principal_id=getattr(principal, "id", None), role=getattr(principal, "role", None),
            client_ip=ctx.client_ip, detail=ctx.event_detail)


# ---------------------------------------------------------------------------------------------------------------
class SecurityGateMiddleware:
    def __init__(self, app, *, settings: Settings, routes, keystore: KeyStore, limiter: RateLimiter):
        self.app = app
        self.settings = settings
        self.routes = routes                  # callable -> flat list of leaf routes (see api.create_app)
        self.keystore = keystore
        self.limiter = limiter
        self._rl_logged: dict = {}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        ctx: RequestContext = scope["hermes.ctx"]
        try:
            send = self._admit(scope, ctx, send)
        except ApiError as err:
            await _reject(scope, receive, send, err)
            return
        await self.app(scope, receive, send)

    # -- routing --
    def _match(self, scope) -> Optional[str]:
        for route in self.routes():
            match, _ = route.matches(scope)
            if match == Match.FULL:
                return getattr(route, "path", None)
        return None

    # -- the decision --
    def _admit(self, scope, ctx: RequestContext, send):
        method = scope["method"]
        template = self._match(scope)
        ctx.route = template
        if self.settings.auth_mode == "disabled":
            principal = DEV_PRINCIPAL                                   # local development only (see settings.py)
        else:
            policy = ROUTE_POLICY.get((method, template)) if template else None
            if policy == PUBLIC:
                return send                                             # liveness / docs: no credentials, no limit
            principal = self._authenticate(scope, ctx)
            if template is not None:                                    # an unmatched path is authenticated, then 404s
                if policy is None:
                    ctx.principal = principal
                    log.error("route %s %s has no access policy: refusing (fail closed)", method, template)
                    raise ApiError(ErrorCode.FORBIDDEN, "This endpoint has no access policy and is denied by default.",
                                   event_detail={"reason": "no_policy"})
                if policy not in ROLE_PERMISSIONS[principal.role]:
                    ctx.principal = principal
                    raise ApiError(ErrorCode.FORBIDDEN, f"Role '{principal.role}' is not allowed to do this.",
                                   event_detail={"required_permission": policy, "role": principal.role})
        ctx.principal = principal
        return self._rate_limit(principal, ctx, method, send)

    def _authenticate(self, scope, ctx: RequestContext):
        if len(self.keystore) == 0:
            raise ApiError(ErrorCode.AUTH_NOT_CONFIGURED,
                           "Authentication is enabled but no API keys are configured on the server.",
                           event_detail={"reason": "no_keys_configured"})
        raw = Headers(scope=scope).get("authorization")
        scheme, _, token = (raw or "").partition(" ")
        token = token.strip()
        if raw is None or scheme.lower() != "bearer" or not token or len(token) > 256:
            reason = "missing" if raw is None else "malformed"
            self._count_failure(ctx)
            raise ApiError(ErrorCode.AUTH_REQUIRED, "Authentication required: send 'Authorization: Bearer <api key>'.",
                           headers={"WWW-Authenticate": "Bearer"}, event_detail={"reason": reason})
        result = self.keystore.authenticate(token)
        if result.principal is None:
            self._count_failure(ctx)
            detail = {"reason": result.reason}
            if result.key_id:
                detail["key_id"] = result.key_id                        # a real key that expired: useful to the operator
            raise ApiError(ErrorCode.AUTH_INVALID, "The API key is invalid or has expired.",
                           headers={"WWW-Authenticate": "Bearer"}, event_detail=detail)
        return result.principal

    def _count_failure(self, ctx: RequestContext) -> None:
        """Failed logins spend from a per-IP allowance; once it is gone the answer becomes 429. Valid keys are
        never blocked by this (that would let one bad client lock out everyone behind the same proxy IP)."""
        limit = self.settings.auth_fail_limit_per_minute
        if limit <= 0:
            return
        key = f"authfail:{ctx.client_ip}"
        decision = self.limiter.hit(key, limit, 60.0)
        if not decision.allowed:
            ctx.record_event = self._should_log_limit(key)
            raise ApiError(ErrorCode.RATE_LIMITED, "Too many failed authentication attempts. Retry later.",
                           headers=self._retry_headers(decision), event_detail={"scope": "auth_failures"})

    def _rate_limit(self, principal, ctx: RequestContext, method: str, send):
        read = method in ("GET", "HEAD")
        limit = self.settings.rate_limit_per_minute if read else self.settings.rate_limit_writes_per_minute
        if limit <= 0:
            return send
        key = f"{principal.id}:{'read' if read else 'write'}"
        decision = self.limiter.hit(key, limit, 60.0)
        if not decision.allowed:
            ctx.record_event = self._should_log_limit(key)
            raise ApiError(ErrorCode.RATE_LIMITED, "Too many requests. Slow down and retry after the indicated delay.",
                           headers=self._retry_headers(decision), event_detail={"bucket": key.split(":")[-1], "limit": limit})

        async def limited_send(message):
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                headers["X-RateLimit-Limit"] = str(limit)
                headers["X-RateLimit-Remaining"] = str(decision.remaining)
            await send(message)
        return limited_send

    @staticmethod
    def _retry_headers(decision) -> dict:
        return {"Retry-After": str(max(1, math.ceil(decision.retry_after))), "X-RateLimit-Limit": str(decision.limit),
                "X-RateLimit-Remaining": "0"}

    def _should_log_limit(self, key: str) -> bool:
        """One 'rate limited' security event per key per minute, so a flood cannot also flood the event table."""
        now = time.monotonic()
        last = self._rl_logged.get(key)
        if last is not None and now - last < 60.0:
            return False
        self._rl_logged[key] = now
        if len(self._rl_logged) > 10_000:
            self._rl_logged = {k: t for k, t in self._rl_logged.items() if now - t < 60.0}
        return True


# ---------------------------------------------------------------------------------------------------------------
class InputGuardMiddleware:
    def __init__(self, app, *, settings: Settings):
        self.app = app
        self.max_bytes = settings.max_body_bytes

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        if scope["method"] in BODY_METHODS:
            try:
                self._precheck(Headers(scope=scope))
            except ApiError as err:
                await _reject(scope, receive, send, err)
                return
        received = 0

        async def limited_receive():
            """Counts what actually arrives, so a chunked upload (no Content-Length) cannot slip past the cap."""
            nonlocal received
            message = await receive()
            if message["type"] == "http.request":
                received += len(message.get("body", b""))
                if received > self.max_bytes:
                    raise ApiError(ErrorCode.PAYLOAD_TOO_LARGE, f"Request body exceeds the {self.max_bytes}-byte limit.",
                                   event_detail={"limit": self.max_bytes})
            return message

        await self.app(scope, limited_receive, send)

    def _precheck(self, headers: Headers) -> None:
        length = headers.get("content-length")
        if length is not None:
            if not length.isdigit():
                raise ApiError(ErrorCode.BAD_REQUEST, "Invalid Content-Length header.")
            if int(length) > self.max_bytes:
                raise ApiError(ErrorCode.PAYLOAD_TOO_LARGE, f"Request body exceeds the {self.max_bytes}-byte limit.",
                               event_detail={"declared_bytes": int(length), "limit": self.max_bytes})
            has_body = int(length) > 0
        else:
            has_body = "chunked" in headers.get("transfer-encoding", "").lower()
        if has_body:
            ctype = headers.get("content-type", "").split(";", 1)[0].strip().lower()
            if ctype != "application/json" and not ctype.endswith("+json"):
                raise ApiError(ErrorCode.UNSUPPORTED_MEDIA_TYPE, "Content-Type must be application/json.",
                               event_detail={"content_type": ctype[:60]})


# ---------------------------------------------------------------------------------------------------------------
def _fingerprint(method: str, path: str, query: bytes, body: bytes) -> str:
    try:                                  # same JSON in a different key order is the same request
        canonical = json.dumps(json.loads(body), sort_keys=True, separators=(",", ":")).encode() if body else b""
    except (ValueError, RecursionError):
        canonical = body
    h = hashlib.sha256()
    for part in (method.encode(), path.encode(), query, canonical):
        h.update(hashlib.sha256(part).digest())            # fixed-width parts: no ambiguity between fields
    return h.hexdigest()


class IdempotencyMiddleware:
    def __init__(self, app, *, settings: Settings, ops: OpsStore):
        self.app = app
        self.settings = settings
        self.ops = ops

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in MUTATING:
            await self.app(scope, receive, send)
            return
        ctx: RequestContext = scope["hermes.ctx"]
        try:
            plan = await self._plan(scope, receive, ctx)
        except ApiError as err:
            await _reject(scope, receive, send, err)
            return
        if plan is None:
            await self.app(scope, receive, send)
            return
        key, body, fingerprint = plan
        principal_id = ctx.principal.id
        try:
            outcome = self.ops.idem_claim(principal_id, key, fingerprint, ctx.method, ctx.path, ctx.request_id,
                                          self.settings.idempotency_ttl_seconds, self.settings.idempotency_lock_seconds)
        except sqlite3.Error:
            log.exception("idempotency store failed request_id=%s", ctx.request_id)
            await _reject(scope, receive, send, ApiError(
                ErrorCode.SERVICE_UNAVAILABLE, "The idempotency store is unavailable; retry shortly.",
                headers={"Retry-After": "1"}))
            return

        if outcome.kind == "replay":
            rec = outcome.record
            ctx.idempotent_replay = True
            await Response(content=bytes(rec["response_body"] or b""), status_code=rec["status_code"], headers={
                "content-type": rec["content_type"] or "application/json", "Idempotent-Replay": "true",
                "Idempotency-Original-Request-ID": rec["request_id"]})(scope, receive, send)
            return
        if outcome.kind == "mismatch":
            await _reject(scope, receive, send, ApiError(
                ErrorCode.IDEMPOTENCY_KEY_REUSED,
                "This Idempotency-Key was already used for a different request. Use a new key for a new request."))
            return
        if outcome.kind == "in_progress":
            await _reject(scope, receive, send, ApiError(
                ErrorCode.IDEMPOTENCY_IN_PROGRESS, "A request with this Idempotency-Key is still being processed.",
                headers={"Retry-After": "1"}))
            return

        # claimed: run the request once, remember a successful answer, forget a failed one
        sent_body = False

        async def replay_receive():
            nonlocal sent_body
            if not sent_body:
                sent_body = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        captured = {"status": None, "ctype": None, "chunks": [], "size": 0}

        async def capture_send(message):
            if message["type"] == "http.response.start":
                captured["status"] = message["status"]
                captured["ctype"] = Headers(raw=message["headers"]).get("content-type")
            elif message["type"] == "http.response.body":
                chunk = message.get("body", b"")
                captured["size"] += len(chunk)
                if captured["size"] <= MAX_STORED_RESPONSE:
                    captured["chunks"].append(chunk)
            await send(message)

        try:
            await self.app(scope, replay_receive, capture_send)
        except BaseException:
            self._safe(self.ops.idem_release, principal_id, key)
            raise
        status = captured["status"]
        if status is not None and 200 <= status < 300 and captured["size"] <= MAX_STORED_RESPONSE:
            self._safe(self.ops.idem_complete, principal_id, key, status, captured["ctype"], b"".join(captured["chunks"]))
        else:                                  # errors had no effect (domain calls are transactional): let the client retry
            self._safe(self.ops.idem_release, principal_id, key)

    async def _plan(self, scope, receive, ctx: RequestContext):
        raw = Headers(scope=scope).get("idempotency-key")
        if raw is None:
            if self.settings.require_idempotency_key:
                raise ApiError(ErrorCode.IDEMPOTENCY_KEY_REQUIRED,
                               "This server requires an Idempotency-Key header on every POST.")
            return None
        if not IDEMPOTENCY_KEY_RE.fullmatch(raw):
            raise ApiError(ErrorCode.IDEMPOTENCY_KEY_INVALID,
                           "Idempotency-Key must be 8-128 characters from A-Z a-z 0-9 . _ : -")
        chunks = []
        while True:
            message = await receive()                      # InputGuard's wrapper enforces the size cap here
            if message["type"] == "http.disconnect":
                raise ApiError(ErrorCode.BAD_REQUEST, "Client disconnected.")
            chunks.append(message.get("body", b""))
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        return raw, body, _fingerprint(scope["method"], scope["path"], scope.get("query_string", b""), body)

    @staticmethod
    def _safe(fn, *args) -> None:
        try:
            fn(*args)
        except sqlite3.Error:
            log.exception("idempotency bookkeeping failed")
