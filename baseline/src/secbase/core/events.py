"""Security events: what happened, to whom, where, with a correlation id, and never the sensitive input.

An event says "a request from principal P to route R carried text that looked like an extraction attempt in fields F" and
nothing more. It never contains the text, the rule that matched, a secret, a prompt, or a stack trace. Whatever a caller
puts in the detail goes through the redaction rules and a length cap first, and a field whose NAME says it is secret is
replaced outright, so a careless call site cannot leak through the log.

    log = SecurityLog(MemorySink(), profile)
    log.record(SUSPICIOUS_INPUT, correlation_id=cid, principal_id="u1", route="POST /chat", fields=["message"], categories=["override"])
"""
import hashlib
import logging
import re
import secrets
import time
from dataclasses import dataclass, field
from typing import Any, Optional, Protocol

from ..profile import DEFAULT, Profile
from . import redaction

# event types (add freely, never rename: dashboards and alerts key on them)
SUSPICIOUS_INPUT = "SUSPICIOUS_INPUT"          # text that looked like an attack on the assistant (flagged, not rejected)
SECRET_REFUSED = "SECRET_REFUSED"              # a credential-shaped text was refused at the door
OUTPUT_WITHHELD = "OUTPUT_WITHHELD"            # the model's answer was refused by the output firewall
OUTPUT_FILTERED = "OUTPUT_FILTERED"            # something was cleaned out of an answer
ROUTE_PROBE = "ROUTE_PROBE"                    # an authenticated caller asked for a path that looks like endpoint discovery
RATE_LIMITED = "RATE_LIMITED"
AUTH_FAILED = "AUTH_FAILED"                  # a request with no, malformed or wrong credentials (reason code only)
AUTHZ_DENIED = "AUTHZ_DENIED"
TOOL_DENIED = "TOOL_DENIED"                    # the model (or a caller) asked for a tool or an argument outside the allow-list
RAG_QUARANTINED = "RAG_QUARANTINED"            # a document or passage was held back from retrieval or from the model
RAG_RELEASED = "RAG_RELEASED"                  # a person reviewed a quarantined chunk and released it
RAG_TENANT_VIOLATION = "RAG_TENANT_VIOLATION"  # retrieval returned something the caller may not see (a bug or an attack)
CITATION_REJECTED = "CITATION_REJECTED"        # an answer cited something that was not retrieved
INTERNAL_ERROR = "INTERNAL_ERROR"
OVERRIDE_ACTIVE = "OVERRIDE_ACTIVE"          # a configuration override is in force (id, owner, expiry; recorded at every start)

SEVERITY = {AUTH_FAILED: "warn", SUSPICIOUS_INPUT: "info", ROUTE_PROBE: "info", RATE_LIMITED: "warn", AUTHZ_DENIED: "warn", SECRET_REFUSED: "warn",
            OUTPUT_FILTERED: "warn", OUTPUT_WITHHELD: "alert", TOOL_DENIED: "alert", RAG_QUARANTINED: "warn", RAG_RELEASED: "warn",
            RAG_TENANT_VIOLATION: "critical", CITATION_REJECTED: "warn", INTERNAL_ERROR: "alert", OVERRIDE_ACTIVE: "warn"}

_SECRET_NAME = re.compile(r"(?i)pass(?:word|wd)?|secret|token|api[_-]?key|authorization|cookie|credential|private[_-]?key|bearer|session")
_MAX_TEXT = 200
_MAX_ITEMS = 20


def new_correlation_id() -> str:
    return "req_" + secrets.token_hex(8)


def summarize_input(text: Any) -> dict:
    """The only description of an input that may go in an event: its size and a short fingerprint (so two events about the
    same text can be matched without keeping the text)."""
    if not isinstance(text, str):
        return {"type": type(text).__name__}
    return {"chars": len(text), "sha256_12": hashlib.sha256(text.encode("utf-8", "replace")).hexdigest()[:12]}


def scrub_fields(value: Any, profile: Profile = DEFAULT, _depth: int = 0) -> Any:
    """A copy of `value` that is safe to log: secret-named fields replaced, strings redacted and capped, lists capped."""
    if _depth > 6:
        return "[TRUNCATED]"
    if isinstance(value, str):
        out = redaction.redact_internal(redaction.redact_secrets(value, profile=profile), profile=profile)
        return out if len(out) <= _MAX_TEXT else out[:_MAX_TEXT] + "...[cut]"
    if isinstance(value, dict):
        return {str(k)[:60]: ("[REDACTED]" if _SECRET_NAME.search(str(k)) else scrub_fields(v, profile, _depth + 1))
                for k, v in list(value.items())[:_MAX_ITEMS]}
    if isinstance(value, (list, tuple, set, frozenset)):
        items = sorted(value, key=str) if isinstance(value, (set, frozenset)) else list(value)
        return [scrub_fields(v, profile, _depth + 1) for v in items[:_MAX_ITEMS]]
    if isinstance(value, (int, float, bool)) or value is None:
        return value
    return type(value).__name__


@dataclass(frozen=True)
class SecurityEvent:
    type: str
    severity: str
    correlation_id: str
    principal_id: Optional[str]
    detail: dict
    at: float = field(default_factory=time.time)

    def as_dict(self) -> dict:
        """The event as plain data, the shape described by spec/events.schema.json."""
        return {"type": self.type, "severity": self.severity, "correlation_id": self.correlation_id,
                "principal_id": self.principal_id, "detail": self.detail, "at": self.at}


class EventSink(Protocol):
    def emit(self, event: SecurityEvent) -> None: ...


class MemorySink:
    """Keeps events in a list: for tests, and for small apps that expose them to an auditor role."""

    def __init__(self, max_events: int = 10_000):
        self.events: list = []
        self._max = max_events

    def emit(self, event: SecurityEvent) -> None:
        self.events.append(event)
        if len(self.events) > self._max:
            del self.events[: len(self.events) - self._max]

    def of_type(self, type_: str) -> list:
        return [e for e in self.events if e.type == type_]


class LoggingSink:
    """One structured line per event through the standard logging module."""

    def __init__(self, logger: Optional[logging.Logger] = None):
        self.logger = logger or logging.getLogger("secbase.security")

    def emit(self, event: SecurityEvent) -> None:
        level = {"info": logging.INFO, "warn": logging.WARNING}.get(event.severity, logging.ERROR)
        self.logger.log(level, "security_event type=%s severity=%s correlation_id=%s principal=%s detail=%s",
                        event.type, event.severity, event.correlation_id, event.principal_id, event.detail)


class SecurityLog:
    """The one place events are made. A failing sink never fails the request."""

    def __init__(self, sink: EventSink, profile: Profile = DEFAULT):
        self.sink = sink
        self.profile = profile

    def record(self, type_: str, *, correlation_id: str, principal_id: Optional[str] = None, **detail) -> SecurityEvent:
        event = SecurityEvent(type_, SEVERITY.get(type_, "warn"), correlation_id[:64],
                              None if principal_id is None else str(principal_id)[:64], scrub_fields(detail, self.profile))
        try:
            self.sink.emit(event)
        except Exception:                                # noqa: BLE001 - observability must never break the request
            logging.getLogger("secbase").exception("security sink failed")
        return event
