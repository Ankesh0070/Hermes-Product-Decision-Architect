"""Per-request context shared by the middleware, the audit log and the endpoints.

Deliberately imports nothing from the rest of the app, so `audit.py` can read the request id
without creating an import cycle. The context is a mutable object kept in a ContextVar:
Starlette copies the context into worker threads, so sync endpoints see the same object.
"""
import contextvars
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Optional

_REQUEST_ID_RE = re.compile(r"[A-Za-z0-9._-]{8,64}")


def new_request_id() -> str:
    return "req_" + secrets.token_hex(12)


def sanitize_request_id(value: Optional[str]) -> str:
    """Keep a caller-supplied correlation id only when it is short and made of safe characters.
    Anything else is replaced, so a header can never inject newlines or markup into logs and audit rows."""
    if value and _REQUEST_ID_RE.fullmatch(value):
        return value
    return new_request_id()


@dataclass
class RequestContext:
    request_id: str
    method: str
    path: str
    client_ip: str
    started: float = field(default_factory=time.perf_counter)   # perf_counter: monotonic resolution is ~16 ms on Windows
    route: Optional[str] = None            # route template, e.g. /drafts/{draft_id}/approve
    principal: Any = None                  # hardening.auth.Principal once known
    status: Optional[int] = None
    error_code: Optional[str] = None       # set by error_response(): drives the security event
    event_detail: dict = field(default_factory=dict)
    record_event: bool = True              # a layer sets False to suppress a duplicate/noisy event
    idempotent_replay: bool = False
    # Things worth a security event that did not make the request fail (text that looked like an attack on the AI, a model
    # answer that was held back). Each is (event_type, detail); the request-context layer writes them when the request ends.
    notices: list = field(default_factory=list)


_current: contextvars.ContextVar = contextvars.ContextVar("hermes_request_context", default=None)


def current() -> Optional[RequestContext]:
    return _current.get()


def current_request_id() -> Optional[str]:
    ctx = _current.get()
    return ctx.request_id if ctx else None


MAX_NOTICES = 20                              # one request cannot write an unbounded number of events


def notice(event_type: str, **detail) -> None:
    """Record a security observation against the request being served (a no-op outside a request: a CLI run, a test that
    calls the service directly). `detail` must hold only coarse facts (field names, categories, counts), never user text."""
    ctx = _current.get()
    if ctx is not None and len(ctx.notices) < MAX_NOTICES:
        ctx.notices.append((event_type, detail))


def activate(ctx: RequestContext):
    return _current.set(ctx)


def deactivate(token) -> None:
    _current.reset(token)
