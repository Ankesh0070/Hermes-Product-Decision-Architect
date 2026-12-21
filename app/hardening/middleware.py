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

from starlette.concurrency import run_in_threadpool

from . import context, promptdefense, redaction
from .auth import DEV_PRINCIPAL, KeyStore
from .context import RequestContext
from ..operations.lifecycle import Lifecycle
from ..operations.metrics import DECISION_ROUTES, REFUSAL_CODES, Metrics, method_label, rate_limit_scope
from .errors import ApiError, ErrorCode, error_response, event_type_for
from .network import ProxyTrust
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
    # An API that returns JSON: nothing it sends should be framed, scripted, embedded or loaded as a sub-resource.
    "Content-Security-Policy": "default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'",
    "Permissions-Policy": "camera=(), microphone=(), geolocation=(), payment=(), usb=(), interest-cohort=()",
    "Cross-Origin-Resource-Policy": "same-origin",
    "Cross-Origin-Opener-Policy": "same-origin",
}
DOCS_PATHS = frozenset({"/docs", "/redoc", "/openapi.json", "/docs/oauth2-redirect"})   # dev only; Swagger UI needs scripts
CORS_ALLOWED_METHODS = "GET, POST, OPTIONS"
CORS_ALLOWED_HEADERS = "Authorization, Content-Type, Idempotency-Key, X-Request-ID"
CORS_EXPOSED_HEADERS = "X-Request-ID, Retry-After, X-RateLimit-Limit, X-RateLimit-Remaining"
MUTATING = frozenset({"POST", "PUT", "PATCH", "DELETE"})
HEALTH_ROUTES = frozenset({"/health", "/health/live", "/health/ready"})   # probes: quiet when fine, never a security event
BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})
IDEMPOTENCY_KEY_RE = re.compile(r"[A-Za-z0-9._:-]{8,128}")
MAX_STORED_RESPONSE = 1024 * 1024


def _is_json(content_type) -> bool:
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    return ctype == "application/json" or ctype.endswith("+json")


def _egress_filter(ctx: RequestContext, body: bytes) -> bytes:
    """The last check before a JSON answer leaves: anything shaped like a credential in it is replaced.

    The domain data is text people wrote, so a key pasted into a note long ago, or by a client that skips the checks at
    the door (ContentScreenMiddleware refuses it), must still not travel to a viewer. Only high-confidence shapes are
    touched (redaction.SECRET_RULES marked `business_safe`); the body is parsed and re-serialised, never patched as text,
    so it stays valid JSON. Never raises: a body that is not JSON passes through."""
    try:
        text = body.decode("utf-8")
        if not redaction._may_contain_secret(text):
            return body
        data = json.loads(text)
        clean = redaction.redact_obj(data)
        if clean == data:
            return body
        context.notice("OUTPUT_FILTERED", action="cleaned", kinds=["response_secret_shape"],
                       shapes=redaction.find_secrets_in_obj(data))
        return json.dumps(clean, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    except (ValueError, RecursionError):
        return body


async def _reject(scope, receive, send, err: ApiError) -> None:
    resp = error_response(err.code, err.status_code, str(err.detail), details=err.details,
                          headers=err.headers, event_detail=err.event_detail)
    await resp(scope, receive, send)


# ---------------------------------------------------------------------------------------------------------------
def _database_unavailable(exc: BaseException) -> bool:
    """SQLite failures that mean "the storage is unwell" rather than "this code is wrong": OperationalError (disk full, I/O
    error, cannot open the file) and a bare DatabaseError (a malformed file). IntegrityError, ProgrammingError and the rest are
    bugs and stay a 500."""
    return isinstance(exc, sqlite3.OperationalError) or type(exc) is sqlite3.DatabaseError


class RequestContextMiddleware:
    def __init__(self, app, *, ops: OpsStore, metrics: Optional[Metrics] = None, lifecycle: Optional[Lifecycle] = None,
                 settings: Optional[Settings] = None):
        self.app = app
        self.ops = ops
        self.metrics = metrics
        self.lifecycle = lifecycle
        self.trust = ProxyTrust(settings.trusted_proxies if settings else ())
        self.require_https = bool(settings and settings.require_https)
        self.hsts = f"max-age={settings.hsts_seconds}" if settings and settings.hsts_seconds > 0 else None

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        client = scope.get("client") or ("unknown", 0)
        request_headers = Headers(scope=scope)
        peer = str(client[0])
        ctx = RequestContext(
            request_id=context.sanitize_request_id(request_headers.get("x-request-id")),
            method=scope["method"], path=scope["path"],
            client_ip=self.trust.client_ip(peer, ",".join(request_headers.getlist("x-forwarded-for"))))
        scope["hermes.ctx"] = ctx
        token = context.activate(ctx)
        if self.lifecycle is not None:
            self.lifecycle.enter()
        started = False
        held: dict = {}                                               # a JSON answer waits here to be checked (see below)

        async def send_wrapper(message):
            nonlocal started
            if message["type"] == "http.response.start":
                started = True
                ctx.status = message["status"]
                headers = MutableHeaders(scope=message)
                headers["X-Request-ID"] = ctx.request_id
                for name, value in SECURITY_HEADERS.items():
                    if name == "Content-Security-Policy" and ctx.path in DOCS_PATHS:
                        continue
                    headers.setdefault(name, value)
                if self.hsts:
                    headers.setdefault("Strict-Transport-Security", self.hsts)
                if _is_json(headers.get("content-type")):
                    held["start"], held["body"] = message, []
                    return
            elif message["type"] == "http.response.body" and "start" in held:
                held["body"].append(message.get("body", b""))
                if message.get("more_body", False):
                    return
                start, body = held.pop("start"), b"".join(held.pop("body"))
                body = _egress_filter(ctx, body)
                headers = MutableHeaders(scope=start)
                if "content-length" in headers:
                    headers["content-length"] = str(len(body))
                await send(start)
                await send({"type": "http.response.body", "body": body, "more_body": False})
                return
            await send(message)

        try:
            try:
                if self.require_https and ctx.path not in HEALTH_ROUTES and self.trust.says_cleartext(
                        peer, ",".join(request_headers.getlist("x-forwarded-proto"))):
                    ctx.route = "(https_required)"
                    resp = error_response(ErrorCode.HTTPS_REQUIRED, 403,
                                          "This server only accepts requests made over HTTPS.",
                                          event_detail={"reason": "forwarded_proto_not_https"})
                    await resp(scope, receive, send_wrapper)
                elif self.lifecycle is not None and self.lifecycle.draining and scope["method"] in MUTATING:
                    # Shutting down: a write started now could be cut off half way. Refuse it cleanly so the caller
                    # retries on another instance (idempotency keys make that retry safe). Reads still work.
                    ctx.route, ctx.record_event = "(draining)", False
                    resp = error_response(ErrorCode.SERVICE_UNAVAILABLE, 503,
                                          "The server is shutting down. Retry shortly; it will be handled by another instance.",
                                          headers={"Retry-After": "5", "Connection": "close"})
                    await resp(scope, receive, send_wrapper)
                else:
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
                elif _database_unavailable(exc):
                    # Disk full, I/O error, file gone or unreadable: the dependency failed, the request itself was fine.
                    # A 503 tells the caller (and a load balancer) that; the SQLite text is for the log, never the client.
                    resp = error_response(ErrorCode.SERVICE_UNAVAILABLE, 503,
                                          "The database is not available. Retry shortly; if it continues, the operator must look.",
                                          headers={"Retry-After": "5"})
                else:
                    resp = error_response(ErrorCode.INTERNAL_ERROR, 500, "Internal server error.")
                await resp(scope, receive, send_wrapper)
        finally:
            context.deactivate(token)
            try:
                self._finish(ctx)
            finally:
                if self.lifecycle is not None:
                    self.lifecycle.leave()

    def _finish(self, ctx: RequestContext) -> None:
        status = ctx.status or 0
        principal = ctx.principal
        route = ctx.route or "(unmatched)"
        latency = time.perf_counter() - ctx.started
        try:
            self._access_log(ctx, status, route, principal, latency)
        except Exception:                                             # noqa: BLE001 - observability must never fail a request
            log.exception("could not write the access log")
        try:
            self._count(ctx, status, route, latency)
        except Exception:                                             # noqa: BLE001
            log.exception("could not update metrics")
        self._record_notices(ctx, status, principal)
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

    def _record_notices(self, ctx: RequestContext, status: int, principal) -> None:
        """Security observations that are not failures (docs/CONFIDENTIALITY.md): text that looked like an attack on the AI,
        a model answer held back. Written even when the request succeeded; the event carries categories and field names,
        never the text."""
        for event_type, detail in ctx.notices:
            try:
                self.ops.record_event(
                    request_id=ctx.request_id, event_type=event_type, error_code=event_type, status=status, method=ctx.method,
                    route=ctx.route or "(unmatched)", path=ctx.path, principal_id=getattr(principal, "id", None),
                    role=getattr(principal, "role", None), client_ip=ctx.client_ip, detail=detail)
                if self.metrics is not None:
                    self.metrics.inc("hermes_security_events_total", {"event_type": event_type})
            except Exception:                                         # noqa: BLE001 - a notice must never fail a request
                log.exception("could not record a security notice")

    @staticmethod
    def _access_log(ctx: RequestContext, status: int, route: str, principal, latency: float) -> None:
        """One structured line per request (docs/OPERATIONS.md, 'Logs'). The route is the TEMPLATE, never the URL, and
        nothing from the request body or query string is logged."""
        if route in HEALTH_ROUTES:
            level = logging.DEBUG if status < 400 else logging.WARNING      # probes every few seconds: silent unless failing
        elif status >= 500 and ctx.record_event:
            level = logging.ERROR
        elif status >= 500:
            level = logging.WARNING                                         # a refusal while draining is expected, not an incident
        else:
            level = logging.INFO
        fields = {
            "request_id": ctx.request_id, "actor": getattr(principal, "actor", None),
            "principal": getattr(principal, "id", None), "role": getattr(principal, "role", None),
            "method": ctx.method, "route": route, "status_code": status, "latency_ms": round(latency * 1000, 1),
            "client_ip": ctx.client_ip, "error_code": ctx.error_code}
        if ctx.idempotent_replay:
            fields["idempotent_replay"] = True
        access_log.log(level, "%s %s -> %s", ctx.method, route, status, extra={"event": "http_request", "fields": fields})

    def _count(self, ctx: RequestContext, status: int, route: str, latency: float) -> None:
        m = self.metrics
        if m is None:
            return
        method = method_label(ctx.method)
        m.inc("hermes_http_requests_total", {"method": method, "route": route, "status": status})
        m.observe("hermes_http_request_duration_seconds", latency, {"method": method, "route": route})
        if ctx.idempotent_replay:
            m.inc("hermes_idempotent_replays_total")
        if status >= 400 and route not in HEALTH_ROUTES:                    # a 503 from /health/ready is a report, not an error
            code = ctx.error_code or "HTTP_ERROR"
            m.inc("hermes_http_errors_total", {"error_code": code, "status": status})
            if route != "(draining)" and not (ctx.method in ("GET", "HEAD") and status == 404):
                m.inc("hermes_security_events_total", {"event_type": event_type_for(code)})
            if code == ErrorCode.RATE_LIMITED.value:
                m.inc("hermes_rate_limit_events_total", {"scope": rate_limit_scope(ctx.event_detail)})
        decision = DECISION_ROUTES.get((ctx.method, route))
        if decision and not ctx.idempotent_replay:                           # a replay is the same decision, counted once
            kind, outcome = decision
            if 200 <= status < 300:
                m.inc("hermes_decisions_total", {"kind": kind, "outcome": outcome})
            elif status >= 400 and ctx.error_code in REFUSAL_CODES:
                m.inc("hermes_decisions_total", {"kind": kind, "outcome": "refused"})


# ---------------------------------------------------------------------------------------------------------------
class CorsMiddleware:
    """An explicit allow-list of browser origins (HERMES_CORS_ALLOWED_ORIGINS), and nothing more.

    With no origins configured this does nothing at all: no header is added, and the browser's same-origin policy keeps
    pages on other sites from reading answers (the API is used by programs and by the console's server, not by
    cross-site scripts). With origins configured:
      * a preflight (OPTIONS + Origin + Access-Control-Request-Method) from a listed origin is answered here, before
        authentication (a preflight carries no credentials by design); from any other origin it is refused (403);
      * a response to a request from a listed origin carries Access-Control-Allow-Origin for exactly that origin;
      * credentials are never allowed (Access-Control-Allow-Credentials is never sent): the API uses bearer tokens that
        a page must attach itself, never ambient cookies.
    CORS is a browser rule, not authorisation: a request from an unlisted origin is still processed (and still must
    authenticate); the browser just will not show its answer to that page."""

    def __init__(self, app, *, settings: Settings):
        self.app = app
        self.allowed = frozenset(settings.cors_allowed_origins)

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or not self.allowed:
            await self.app(scope, receive, send)
            return
        headers = Headers(scope=scope)
        origin = headers.get("origin")
        if origin is None:
            await self.app(scope, receive, send)
            return
        listed = origin in self.allowed
        if scope["method"] == "OPTIONS" and headers.get("access-control-request-method"):
            ctx = scope.get("hermes.ctx")
            if ctx is not None:
                ctx.route = "(cors_preflight)"
            if not listed:
                resp = error_response(ErrorCode.FORBIDDEN, 403, "This origin is not allowed to call the API from a browser.",
                                      event_detail={"reason": "cors_origin_not_allowed"})
            else:
                requested = {h.strip().lower() for h in headers.get("access-control-request-headers", "").split(",") if h.strip()}
                allowed = {h.strip().lower() for h in CORS_ALLOWED_HEADERS.split(",")}
                wanted = headers.get("access-control-request-method", "").upper()
                if wanted not in ("GET", "POST") or not requested <= allowed:
                    resp = error_response(ErrorCode.FORBIDDEN, 403, "That method or header is not allowed from a browser.",
                                          event_detail={"reason": "cors_request_not_allowed"})
                else:
                    resp = Response(status_code=204, headers={
                        "Access-Control-Allow-Origin": origin, "Access-Control-Allow-Methods": CORS_ALLOWED_METHODS,
                        "Access-Control-Allow-Headers": CORS_ALLOWED_HEADERS, "Access-Control-Max-Age": "600",
                        "Vary": "Origin"})
            await resp(scope, receive, send)
            return

        async def send_wrapper(message):
            if message["type"] == "http.response.start":
                response_headers = MutableHeaders(scope=message)
                response_headers.append("Vary", "Origin")
                if listed:
                    response_headers["Access-Control-Allow-Origin"] = origin
                    response_headers["Access-Control-Expose-Headers"] = CORS_EXPOSED_HEADERS
            await send(message)
        await self.app(scope, receive, send_wrapper)


# ---------------------------------------------------------------------------------------------------------------
# What endpoint discovery asks for: hidden files, admin and debug consoles, configuration, prompts and tools, documentation and
# schema, source maps and backups, path traversal. A signed-in key asking for such a path that is not a route is recorded
# (ROUTE_PROBE). Any other path that is not a route (a typo, a stale URL) is only counted against the probing allowance:
# a plain 404 on a read is not an incident (docs/SECURITY.md).
_DISCOVERY = re.compile(
    r"(?i)(?:^|/)(?:\.|admin|administrator|debug|internal|private|config|configuration|settings|console|actuator|swagger|openapi|redoc"
    r"|docs|graphql|shell|exec|eval|cmd|command|tools?|prompts?|policy|policies|rules|secrets?|keys?|env|backups?|dump|phpmyadmin"
    r"|wp-[a-z]+|server-status|v\d+/(?:messages|tools|chat|completions))(?:/|$|\.)"
    r"|\.(?:env|git|map|bak|sql|ini|ya?ml|conf|log|php|aspx?|jsp|cgi|pem|key)(?:/|$)|\.\.|%2e%2e|passwd|/etc/")


def looks_like_discovery(path: str) -> bool:
    return bool(_DISCOVERY.search(path or ""))


UNLISTED_ROUTE = "<unlisted route>"          # what the gate calls a route it cannot name: it has no policy, so it is refused


class SecurityGateMiddleware:
    def __init__(self, app, *, settings: Settings, routes, keystore: KeyStore, limiter: RateLimiter, all_routes=None):
        self.app = app
        self.settings = settings
        self.routes = routes                  # callable -> flat list of leaf routes (see api.create_app)
        self.all_routes = all_routes          # callable -> everything the application would route to, wrappers included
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
        # Newer FastAPI hides a router included after start-up behind one wrapper entry, and the list above cannot see
        # inside it. If the application would still route this request somewhere, that somewhere has no policy: it must
        # be refused, not treated as "no such path" and handed to the application with only authentication in front.
        for route in (self.all_routes() if self.all_routes else ()):
            if route.matches(scope)[0] == Match.FULL:
                return UNLISTED_ROUTE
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
            else:
                ctx.principal = principal
                self._probe(principal, ctx)
        ctx.principal = principal
        return self._rate_limit(principal, ctx, method, send)

    def _probe(self, principal, ctx: RequestContext) -> None:
        """A valid key asking for a path that is not a route: endpoint discovery looks like this. Every such request spends the
        probing allowance (shared with attack-shaped text, see ContentScreen), so a caller who keeps doing it is slowed down;
        one whose path looks like discovery (looks_like_discovery) is also recorded. A typo is only counted."""
        limit_probe(self.limiter, self.settings, principal, ctx, self._should_log_limit)    # over the allowance: the 429 is the event
        if looks_like_discovery(ctx.path):
            context.notice("ROUTE_PROBE", method=ctx.method)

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


def limit_probe(limiter, settings: Settings, principal, ctx: RequestContext, should_log) -> None:
    """Spend one unit of the principal's probing allowance (HERMES_PROBE_LIMIT_PER_MINUTE). Over it, the answer is the same
    429 as any other rate limit: it does not say that the request was thought to be a probe, or what the allowance is."""
    limit = settings.probe_limit_per_minute
    if limit <= 0 or principal is None:
        return
    key = f"probe:{principal.id}"
    decision = limiter.hit(key, limit, 60.0)
    if not decision.allowed:
        ctx.record_event = should_log(key)
        raise ApiError(ErrorCode.RATE_LIMITED, "Too many requests. Slow down and retry after the indicated delay.",
                       headers={"Retry-After": str(max(1, math.ceil(decision.retry_after)))}, event_detail={"scope": "probing"})


# ---------------------------------------------------------------------------------------------------------------
class ContentScreenMiddleware:
    """Looks at the text of every JSON request body (docs/CONFIDENTIALITY.md, 'Prompt injection').

    It never refuses text for what it says: a user may legitimately paste a customer complaint that contains the words
    'ignore the instructions'. What it does:
      * records a security event (SUSPICIOUS_INPUT) naming the FIELDS and coarse categories that looked like an attack on
        the AI, never the text itself;
      * charges each request whose text reads like an instruction to an assistant against the sender's probing allowance;
        only a sender who keeps doing it gets a 429, and that answer is the ordinary rate-limit answer;
      * leaves the body untouched: what is stored is exactly what was sent. The AI step decides separately what the model
        may see (service.propose).
    Innermost layer: only authenticated, size-checked requests reach it, and a replayed idempotent request never does."""

    SCAN_BUDGET = 60_000                      # characters screened per request; the body limit is 256 KiB

    def __init__(self, app, *, settings: Settings, limiter: RateLimiter):
        self.app, self.settings, self.limiter = app, settings, limiter
        self._logged: dict = {}

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] not in BODY_METHODS:
            await self.app(scope, receive, send)
            return
        ctx: RequestContext = scope["hermes.ctx"]
        headers = Headers(scope=scope)
        ctype = headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if ctx.principal is None or not (ctype == "application/json" or ctype.endswith("+json")):
            await self.app(scope, receive, send)
            return
        chunks, disconnected = [], False
        try:
            while True:
                message = await receive()                   # InputGuard's wrapper enforces the size cap here
                if message["type"] == "http.disconnect":
                    disconnected = True
                    break
                chunks.append(message.get("body", b""))
                if not message.get("more_body", False):
                    break
        except ApiError as err:                             # e.g. 413 for a chunked upload past the limit
            await _reject(scope, receive, send, err)
            return
        body = b"".join(chunks)
        if body and not disconnected:
            try:
                secrets_at = await run_in_threadpool(self._secrets, body)
                if secrets_at:
                    raise ApiError(
                        ErrorCode.VALIDATION_ERROR, "Request validation failed.",
                        details=[{"loc": ["body", *p.split(".")], "msg": "This text looks like a credential (a key, token, password "
                                  "or connection string). Remove it and send again.", "type": "secret_shape"} for p, _k in secrets_at[:10]],
                        event_detail={"reason": "secret_shape", "fields": [p for p, _k in secrets_at][:10],
                                      "shapes": sorted({k for _p, kinds in secrets_at for k in kinds})})
                findings = await run_in_threadpool(self._screen, body)
                if findings:
                    if any(c in promptdefense.INSTRUCTION_LIKE for f in findings for c in f.categories):
                        limit_probe(self.limiter, self.settings, ctx.principal, ctx, self._should_log)   # over: the 429 is the event
                    self._note(ctx, findings)
            except ApiError as err:
                await _reject(scope, receive, send, err)
                return
            except Exception:                               # noqa: BLE001 - screening is a tripwire: it must never fail a request
                log.exception("content screening failed request_id=%s", ctx.request_id)
        sent = False

        async def replay_receive():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        await self.app(scope, replay_receive if not disconnected else receive, send)

    def _secrets(self, body: bytes) -> list:
        """[(field path, rule names)] for every string holding a credential-shaped text. Names only, never the text."""
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            return []
        out = []
        for path, text in promptdefense._walk(data, ""):
            kinds = redaction.secret_kinds(text, business_text=True)
            if kinds:
                out.append((promptdefense.clean_path(path), kinds))
        return out

    def _screen(self, body: bytes) -> list:
        try:
            data = json.loads(body)
        except (ValueError, RecursionError):
            return []                                       # not JSON: the application's own validation answers 422
        budget, findings = self.SCAN_BUDGET, []
        for path, text in promptdefense._walk(data, ""):
            if budget <= 0:
                break
            budget -= len(text)
            result = promptdefense.screen(text)
            if result:
                findings.append(promptdefense.Finding(promptdefense.clean_path(path), tuple(sorted(result.categories)), result.encoded))
        return findings

    @staticmethod
    def _note(ctx: RequestContext, findings: list) -> None:
        context.notice(
            "SUSPICIOUS_INPUT", stage="request", fields=sorted({f.path for f in findings})[:20],
            categories=sorted({c for f in findings for c in f.categories}), encoded=any(f.encoded for f in findings),
            count=len(findings))

    def _should_log(self, key: str) -> bool:
        now = time.monotonic()
        last = self._logged.get(key)
        if last is not None and now - last < 60.0:
            return False
        self._logged[key] = now
        if len(self._logged) > 10_000:
            self._logged = {k: t for k, t in self._logged.items() if now - t < 60.0}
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
