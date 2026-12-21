"""The HTTP door: one ASGI middleware that puts the baseline in front of any ASGI application (FastAPI, Starlette, others).

What it does, in the order a request meets it:

  1. a correlation id for the request (a caller's own id is kept only if it is plain);
  2. ROUTE POLICY, default deny: a route with no entry in the policy table is refused, a route added after the table was
     written is refused (`UNLISTED`), and the permission is checked from the authenticated principal before anything runs;
  3. ABUSE CONTROLS: a per-caller rate limit, and a small separate PROBING allowance spent by anything that looks like
     endpoint discovery or an attack on the assistant. Over either, the answer is the ordinary 429;
  4. INPUT SCREEN on JSON bodies: credential-shaped text is refused (422, field names only); text that reads like an
     instruction to an assistant is flagged in a security event (never the text) and left untouched, never rejected;
  5. SAFE ERRORS: an unexpected exception becomes a fixed 500 with the correlation id; the exception text never leaves;
  6. EGRESS FILTER on every JSON answer: anything shaped like a credential is replaced before it leaves;
  7. security headers on every answer.

What it does not do: authenticate (the project supplies `authenticate`), decide roles (the project supplies `authorize`),
look inside streamed answers (they are not buffered: check an answer with OutputGuard before streaming it), or protect a
second process (the default limiter is in-process).
"""
import asyncio
import json
import math
import re
import time
from typing import Any, Callable, Mapping, Optional

from ..core import events, redaction, screening
from ..core.errors import CATALOGUE, PublicError, envelope, exception_label
from ..core.ratelimit import InMemoryRateLimiter, ProbeAllowance, RateLimiter
from ..profile import DEFAULT, Profile
from .discovery import looks_like_discovery

PUBLIC = "public"
UNLISTED = "<unlisted route>"           # a route the resolver cannot name: it has no policy, so it is refused

SECURITY_HEADERS = {
    "x-content-type-options": "nosniff",
    "x-frame-options": "DENY",
    "referrer-policy": "no-referrer",
    "cache-control": "no-store",
    "content-security-policy": "default-src 'none'; frame-ancestors 'none'",
    "permissions-policy": "geolocation=(), microphone=(), camera=()",
}
BODY_METHODS = frozenset({"POST", "PUT", "PATCH"})
_ID = re.compile(r"[A-Za-z0-9._\-]{8,64}")


class RoutePolicy:
    """(method, route template) -> permission name, or PUBLIC. Anything not in the table is refused."""

    def __init__(self, table: Mapping):
        for key, value in table.items():
            if not (isinstance(key, tuple) and len(key) == 2 and isinstance(value, str) and value):
                raise ValueError("a policy entry is (METHOD, template) -> permission")
        self.table = dict(table)

    def get(self, method: str, template: str) -> Optional[str]:
        return self.table.get((method.upper(), template))


def _header(scope, name: str) -> Optional[str]:
    target = name.lower().encode("latin-1")
    for k, v in scope.get("headers", ()):
        if k.lower() == target:
            return v.decode("latin-1")
    return None


def _is_json(content_type) -> bool:
    ctype = (content_type or "").split(";", 1)[0].strip().lower()
    return ctype == "application/json" or ctype.endswith("+json")


class Shield:
    def __init__(self, app, *, policy: RoutePolicy, resolver: Callable[[dict], Optional[str]],
                 authenticate: Callable[[dict], Any], authorize: Callable[[Any, str], bool], log: events.SecurityLog,
                 limiter: Optional[RateLimiter] = None, profile: Profile = DEFAULT, principal_id: Callable[[Any], str] = None,
                 rate_limit_per_minute: int = 0, rate_limit_writes_per_minute: int = 0, probe_limit_per_minute: int = 8,
                 max_body_bytes: int = 256 * 1024, scan_budget_chars: int = 60_000, max_held_response: int = 16 * 1024 * 1024,
                 auth_fail_limit_per_minute: int = 20, public_doc_paths: tuple = (), security_headers: Optional[Mapping] = None,
                 inline_scan_bytes: int = 8 * 1024):
        self.app, self.policy, self.resolver = app, policy, resolver
        self.authenticate, self.authorize, self.log, self.profile = authenticate, authorize, log, profile
        self.limiter = limiter if limiter is not None else InMemoryRateLimiter()      # an empty shared limiter is still the one to use
        self.probes = ProbeAllowance(self.limiter, probe_limit_per_minute)
        self.principal_id = principal_id or (lambda p: str(getattr(p, "id", p)))
        self.rate_read, self.rate_write = rate_limit_per_minute, rate_limit_writes_per_minute
        self.max_body, self.scan_budget, self.max_held = max_body_bytes, scan_budget_chars, max_held_response
        self.auth_fail_limit = auth_fail_limit_per_minute
        self.inline_scan_bytes = inline_scan_bytes
        self.public_doc_paths = frozenset(public_doc_paths)
        self.headers = dict(SECURITY_HEADERS if security_headers is None else security_headers)
        self._logged: dict = {}

    # ------------------------------------------------------------------------------------------ entry
    async def __call__(self, scope, receive, send):
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        cid = _header(scope, "x-request-id") or ""
        cid = cid if _ID.fullmatch(cid) else events.new_correlation_id()
        scope["secbase.correlation_id"] = cid
        out = _Egress(self, scope, send, cid)
        try:
            await self._handle(scope, receive, out, cid)
        except PublicError as err:
            if err.code in ("AUTH_REQUIRED", "AUTH_INVALID"):
                self.log.record(events.AUTH_FAILED, correlation_id=cid, route=f"{scope['method']} {scope['path']}", **err.event)
            await self._send_error(out, err, cid, scope)
        except Exception as exc:                                            # noqa: BLE001 - last line of defence
            if out.started:
                raise                                                       # headers are gone; let the server drop the connection
            self.log.record(events.INTERNAL_ERROR, correlation_id=cid, route=f"{scope['method']} {scope['path']}",
                            exception=exception_label(exc))
            await self._send_error(out, PublicError("INTERNAL_ERROR"), cid, scope)

    async def _handle(self, scope, receive, send, cid: str):
        method, path = scope["method"], scope["path"]
        template = self.resolver(scope)
        principal = None
        permission = self.policy.get(method, template) if template and template != UNLISTED else None
        if permission != PUBLIC:
            try:
                principal = self.authenticate(scope)
                if principal is None:
                    raise PublicError("AUTH_REQUIRED", headers={"WWW-Authenticate": "Bearer"}, event={"reason": "no_principal"})
            except PublicError as err:
                if err.code in ("AUTH_REQUIRED", "AUTH_INVALID"):
                    self._count_auth_failure(scope)                            # per client address: valid keys are never blocked by it
                raise
            pid = self.principal_id(principal)
            if template is None:                                            # authenticated, and the path is no route at all
                self._probe(pid, cid, method, path)
            elif permission is None:                                        # a route nobody wrote a rule for: fail closed
                self.log.record(events.AUTHZ_DENIED, correlation_id=cid, principal_id=pid, reason="no_policy",
                                route=f"{method} {template}")
                raise PublicError("FORBIDDEN")
            elif not self.authorize(principal, permission):
                self.log.record(events.AUTHZ_DENIED, correlation_id=cid, principal_id=pid, reason="permission",
                                route=f"{method} {template}", required=permission)
                raise PublicError("FORBIDDEN")
            send = self._limited(pid, method, cid, send)
            if method in BODY_METHODS and _is_json(_header(scope, "content-type")):
                receive = await self._screened(scope, receive, pid, cid, method, template)
        await self.app(scope, receive, send)

    # ------------------------------------------------------------------------------------------ abuse controls
    def _once_a_minute(self, key: str) -> bool:
        now = time.monotonic()
        last = self._logged.get(key)
        if last is not None and now - last < 60.0:
            return False
        self._logged[key] = now
        if len(self._logged) > 10_000:
            self._logged = {k: t for k, t in self._logged.items() if now - t < 60.0}
        return True

    def _count_auth_failure(self, scope) -> None:
        if self.auth_fail_limit <= 0:
            return
        ip = (scope.get("client") or ("unknown", 0))[0]
        decision = self.limiter.hit(f"authfail:{ip}", self.auth_fail_limit, 60.0)
        if not decision.allowed:
            raise PublicError("RATE_LIMITED", headers={"Retry-After": str(max(1, math.ceil(decision.retry_after)))})

    def _spend_probe(self, pid: str, cid: str, why: str) -> None:
        decision = self.probes.spend(pid)
        if not decision.allowed:
            if self._once_a_minute(f"probe:{pid}"):
                self.log.record(events.RATE_LIMITED, correlation_id=cid, principal_id=pid, scope="probing", why=why)
            raise PublicError("RATE_LIMITED", headers={"Retry-After": str(max(1, math.ceil(decision.retry_after)))})

    def _probe(self, pid: str, cid: str, method: str, path: str) -> None:
        self._spend_probe(pid, cid, "unknown_path")
        if looks_like_discovery(path):
            self.log.record(events.ROUTE_PROBE, correlation_id=cid, principal_id=pid, method=method)

    def _limited(self, pid: str, method: str, cid: str, send):
        read = method in ("GET", "HEAD")
        limit = self.rate_read if read else self.rate_write
        if limit <= 0:
            return send
        decision = self.limiter.hit(f"{pid}:{'read' if read else 'write'}", limit, 60.0)
        if not decision.allowed:
            if self._once_a_minute(f"rate:{pid}:{read}"):
                self.log.record(events.RATE_LIMITED, correlation_id=cid, principal_id=pid, scope="requests", limit=limit)
            raise PublicError("RATE_LIMITED", headers={"Retry-After": str(max(1, math.ceil(decision.retry_after)))})

        async def limited_send(message):
            if message["type"] == "http.response.start":
                headers = list(message.get("headers", ()))
                headers += [(b"x-ratelimit-limit", str(limit).encode()), (b"x-ratelimit-remaining", str(decision.remaining).encode())]
                message = {**message, "headers": headers}
            await send(message)
        return limited_send

    # ------------------------------------------------------------------------------------------ input screen
    async def _screened(self, scope, receive, pid: str, cid: str, method: str, template: Optional[str]):
        chunks, size = [], 0
        while True:
            message = await receive()
            if message["type"] == "http.disconnect":
                return receive
            part = message.get("body", b"")
            size += len(part)
            if size > self.max_body:
                raise PublicError("PAYLOAD_TOO_LARGE", event={"limit": self.max_body})
            chunks.append(part)
            if not message.get("more_body", False):
                break
        body = b"".join(chunks)
        if body:
            try:
                data = json.loads(body)
            except (ValueError, RecursionError):
                data = None                                                 # not JSON: the application's own validation answers
            if data is not None:
                if len(body) > self.inline_scan_bytes:
                    await asyncio.to_thread(self._check_body, data, pid, cid, method, template)      # CPU-bound: keep the event loop free
                else:
                    self._check_body(data, pid, cid, method, template)
        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()
        return replay

    def _check_body(self, data: Any, pid: str, cid: str, method: str, template: Optional[str]) -> None:
        route = f"{method} {template}"
        refused = []
        for path, text in screening.walk(data, ""):
            kinds = redaction.secret_kinds(text, business_text=True, profile=self.profile)
            if kinds:
                refused.append((screening.clean_path(path), kinds))
        if refused:
            self.log.record(events.SECRET_REFUSED, correlation_id=cid, principal_id=pid, route=route,
                            fields=[p for p, _ in refused][:10], shapes=sorted({k for _p, ks in refused for k in ks}))
            raise PublicError("VALIDATION_ERROR", details=[
                {"loc": ["body", *p.split(".")], "msg": "This text looks like a credential (a key, token, password or connection "
                 "string). Remove it and send again.", "type": "secret_shape"} for p, _k in refused[:10]])
        budget, findings = self.scan_budget, []
        for path, text in screening.walk(data, ""):
            if budget <= 0:
                findings.append(screening.Finding(screening.clean_path(path), ("unscreened",), False))
                break
            head = text[:budget]                                            # one huge field cannot spend more than what is left
            budget -= len(head)
            result = screening.screen(head, self.profile)
            cut = result.incomplete or len(head) < len(text)
            if result or cut:
                cats = tuple(sorted(result.categories)) + (("unscreened",) if cut else ())
                findings.append(screening.Finding(screening.clean_path(path), cats, result.encoded))
        if findings:
            self.log.record(events.SUSPICIOUS_INPUT, correlation_id=cid, principal_id=pid, stage="request", route=route,
                            fields=sorted({f.path for f in findings})[:20], categories=sorted({c for f in findings for c in f.categories}),
                            encoded=any(f.encoded for f in findings), count=len(findings))
            if any(c in screening.INSTRUCTION_LIKE for f in findings for c in f.categories):
                self._spend_probe(pid, cid, "instruction_like")        # recorded first: the event is never lost to the 429

    # ------------------------------------------------------------------------------------------ answers
    async def _send_error(self, send, err: PublicError, cid: str, scope) -> None:
        status, _msg = CATALOGUE[err.code]
        body = json.dumps(envelope(err.code, cid, details=err.details), ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        headers = [(b"content-type", b"application/json"), (b"content-length", str(len(body)).encode())]
        headers += [(k.lower().encode("latin-1"), str(v).encode("latin-1")) for k, v in err.headers.items()]
        await send({"type": "http.response.start", "status": status, "headers": headers})
        await send({"type": "http.response.body", "body": body, "more_body": False})


class _Egress:
    """The `send` the application sees: adds the headers, and holds a JSON answer until its secrets are replaced."""

    def __init__(self, shield: Shield, scope, send, cid: str):
        self.shield, self.scope, self.send, self.cid = shield, scope, send, cid
        self.started = False
        self._start: Optional[dict] = None
        self._body: list = []
        self._size = 0

    def _decorate(self, message: dict) -> dict:
        headers = [(k, v) for k, v in message.get("headers", ()) if k.lower() != b"x-request-id"]
        present = {k.lower() for k, _ in headers}
        headers.append((b"x-request-id", self.cid.encode("latin-1")))
        for name, value in self.shield.headers.items():
            if name == "content-security-policy" and self.scope["path"] in self.shield.public_doc_paths:
                continue
            if name.encode("latin-1") not in present:
                headers.append((name.encode("latin-1"), value.encode("latin-1")))
        return {**message, "headers": headers}

    async def __call__(self, message):
        if message["type"] == "http.response.start":
            message = self._decorate(message)
            ctype = next((v.decode("latin-1") for k, v in message["headers"] if k.lower() == b"content-type"), None)
            if _is_json(ctype):
                self._start, self._body, self._size = message, [], 0           # held: nothing has left yet
                return
            self.started = True
        elif message["type"] == "http.response.body" and self._start is not None:
            self._body.append(message.get("body", b""))
            self._size += len(self._body[-1])
            if self._size > self.shield.max_held:
                self._start, self._body = None, []
                raise RuntimeError("response too large to filter")           # fail closed: becomes the fixed 500 before bytes leave
            if message.get("more_body", False):
                return
            start, body = self._start, b"".join(self._body)
            self._start, self._body = None, []
            body = self._filter(body)
            start = {**start, "headers": [(k, (str(len(body)).encode() if k.lower() == b"content-length" else v))
                                          for k, v in start["headers"]]}
            self.started = True
            await self.send(start)
            await self.send({"type": "http.response.body", "body": body, "more_body": False})
            return
        await self.send(message)

    def _filter(self, body: bytes) -> bytes:
        """The last check before a JSON answer leaves. The body is parsed and re-serialised, never patched as text, so it stays
        valid JSON. Only high-confidence shapes are touched (the `business_safe` rules). A body that is not JSON passes."""
        profile = self.shield.profile
        try:
            text = body.decode("utf-8")
            if not redaction.may_contain_secret(text, profile):
                return body
            data = json.loads(text)
            clean = redaction.redact_obj(data, profile=profile)
            if clean == data:
                return body
            self.shield.log.record(events.OUTPUT_FILTERED, correlation_id=self.cid, action="cleaned",
                                   shapes=redaction.find_secrets_in_obj(data, profile=profile))
            return json.dumps(clean, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
        except (ValueError, RecursionError):
            return body
