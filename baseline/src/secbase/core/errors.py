"""Errors that tell a caller what they can act on and an attacker nothing.

Every failure that reaches a caller is one of a small, fixed set of messages with a stable code and the request's correlation
id (so the operator can find the log line). Nothing else is ever put in an answer: no exception text, no module or file name,
no SQL, no prompt, no variable name, no reason that would tell a prober whether something internal exists.

A request for something the caller may not see answers exactly like a request for something that does not exist, wherever
the application can afford it (`not_found_or_forbidden`).
"""
from typing import Optional

# code -> (HTTP status, the message). Messages are fixed; they are not built from input.
CATALOGUE = {
    "AUTH_REQUIRED": (401, "Authentication required."),
    "AUTH_INVALID": (401, "The credentials are invalid or have expired."),
    "FORBIDDEN": (403, "You are not allowed to do this."),
    "NOT_FOUND": (404, "Not found."),
    "RATE_LIMITED": (429, "Too many requests. Retry after the indicated delay."),
    "VALIDATION_ERROR": (422, "Request validation failed."),
    "PAYLOAD_TOO_LARGE": (413, "The request is too large."),
    "UPSTREAM_UNAVAILABLE": (503, "The assistant could not produce an answer. Try again later."),
    "INTERNAL_ERROR": (500, "Internal server error."),
}


class PublicError(Exception):
    """An error that is safe to show. `code` must be in CATALOGUE; `details` is for field-level validation messages only."""

    def __init__(self, code: str, *, details: Optional[list] = None, headers: Optional[dict] = None, event: Optional[dict] = None):
        if code not in CATALOGUE:
            raise ValueError(f"unknown error code {code!r}")
        self.code = code
        self.status = CATALOGUE[code][0]
        self.details = details
        self.headers = headers or {}
        self.event = event or {}             # for the security log only, never sent to the caller
        super().__init__(code)


def envelope(code: str, correlation_id: str, *, details: Optional[list] = None) -> dict:
    status, message = CATALOGUE[code]
    body = {"error": {"code": code, "message": message, "status": status, "request_id": correlation_id}}
    if details:
        body["error"]["details"] = details
    return body


def exception_label(exc: BaseException) -> str:
    """What may be logged about an unexpected exception next to the correlation id: its class, never its text (the text can
    carry data, a path, a query or a secret)."""
    return type(exc).__name__
