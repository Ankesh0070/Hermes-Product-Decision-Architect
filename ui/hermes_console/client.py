"""HTTP client for the Hermes API, used by the operator console. No Streamlit imports.

What it guarantees:
  * every failure becomes an ApiProblem with a `kind` the UI can act on (signed_out, denied, not_found, invalid,
    conflict, rate_limited, unavailable, server, unexpected), the API's stable error code and its request id;
  * the API key is held privately: it is never in repr(), in an error message, in a log line or in a URL;
  * every POST carries an Idempotency-Key, so a retry after a timeout replays the first answer instead of acting twice;
  * the transport is replaceable (`http=`): any object with requests-style `.request(method, url, ...)`, which lets the
    tests drive the console against the real API in-process.
"""
import uuid
from typing import Any, Optional

import requests

DEFAULT_TIMEOUT = 30
MODEL_TIMEOUT = 300                       # POST /analyses/{id}/propose calls a language model and can take minutes

KIND_BY_STATUS = {400: "invalid", 401: "signed_out", 403: "denied", 404: "not_found", 409: "conflict",
                  413: "invalid", 415: "invalid", 422: "invalid", 429: "rate_limited", 503: "unavailable"}
PROBLEM_KINDS = ("signed_out", "denied", "not_found", "invalid", "conflict", "rate_limited", "unavailable", "server",
                 "unexpected")


class ApiProblem(Exception):
    """A request that did not succeed. `message` comes from the API's own error envelope, but the API can echo what the caller sent,
    so the console shows it only through format.md()."""

    def __init__(self, kind: str, message: str, *, status: Optional[int] = None, code: Optional[str] = None,
                 request_id: Optional[str] = None, retry_after: Optional[int] = None, details: Any = None):
        super().__init__(message)
        self.kind, self.message, self.status, self.code = kind, message, status, code
        self.request_id, self.retry_after, self.details = request_id, retry_after, details

    def __repr__(self) -> str:
        return f"ApiProblem({self.kind}, status={self.status}, code={self.code}, request_id={self.request_id})"


def new_idempotency_key() -> str:
    return "console-" + uuid.uuid4().hex                 # 8-128 chars of [A-Za-z0-9._:-], as the API requires


def kind_for(status: int) -> str:
    if status in KIND_BY_STATUS:
        return KIND_BY_STATUS[status]
    return "server" if status >= 500 else "unexpected"


def _retry_after(headers) -> Optional[int]:
    try:
        return max(0, int(headers.get("Retry-After")))
    except (TypeError, ValueError, AttributeError):
        return None


class ApiClient:
    def __init__(self, base_url: str, api_key: Optional[str] = None, *, http=None, timeout: float = DEFAULT_TIMEOUT):
        self._base = base_url.rstrip("/")
        self._key = (api_key or "").strip() or None
        self._http = http if http is not None else requests.Session()
        self._timeout = timeout

    # ---- identity of the client itself ----
    @property
    def has_key(self) -> bool:
        return self._key is not None

    def __repr__(self) -> str:                           # the key must never leak through a log line or a traceback
        return f"ApiClient(base_url={self._base!r}, key={'set' if self._key else 'none'})"

    __str__ = __repr__

    def __getstate__(self):                              # a pickled/copied client carries no key
        raise TypeError("ApiClient holds a credential and cannot be serialised")

    @property
    def host(self) -> str:
        return self._base.split("://", 1)[-1]

    def _scrub(self, text: str) -> str:
        return text.replace(self._key, "[hidden]") if self._key and text else text

    # ---- the one request path ----
    def request(self, method: str, path: str, *, params: Optional[dict] = None, json: Any = None,
                idempotency_key: Optional[str] = None, timeout: Optional[float] = None, auth: bool = True,
                accept: tuple = (200, 201)) -> tuple:
        """Returns (status, body). Raises ApiProblem unless the status is in `accept`."""
        headers = {"Accept": "application/json"}
        if auth and self._key:
            headers["Authorization"] = f"Bearer {self._key}"
        if method.upper() == "POST":
            headers["Idempotency-Key"] = idempotency_key or new_idempotency_key()
        query = {k: ("true" if v is True else "false" if v is False else v)
                 for k, v in (params or {}).items() if v is not None and v != ""}
        try:
            response = self._http.request(method, self._base + path, headers=headers, params=query or None, json=json,
                                          timeout=timeout or self._timeout)
        except requests.Timeout:
            raise ApiProblem("unavailable", "The API did not answer in time.", code="TIMEOUT") from None
        except requests.RequestException:
            raise ApiProblem("unavailable", "The API cannot be reached.", code="UNREACHABLE") from None
        body = self._json(response)
        if response.status_code in accept:
            if body is None:
                raise ApiProblem("unexpected", "The API answered with something that is not JSON.",
                                 status=response.status_code)
            return response.status_code, body
        raise self._problem(response, body)

    @staticmethod
    def _json(response) -> Any:
        try:
            return response.json()
        except ValueError:
            return None

    def _problem(self, response, body) -> ApiProblem:
        status = response.status_code
        envelope = body.get("error") if isinstance(body, dict) and isinstance(body.get("error"), dict) else {}
        message = envelope.get("message") or (body.get("detail") if isinstance(body, dict) and isinstance(body.get("detail"), str) else None)
        request_id = envelope.get("request_id") or response.headers.get("X-Request-ID")
        return ApiProblem(kind_for(status), self._scrub(str(message or f"The API answered HTTP {status}."))[:500],
                          status=status, code=envelope.get("code"), request_id=request_id,
                          retry_after=_retry_after(response.headers), details=envelope.get("details"))

    def get(self, path: str, **params) -> Any:
        return self.request("GET", path, params=params)[1]

    def post(self, path: str, body: Optional[dict] = None, *, idempotency_key: Optional[str] = None,
             timeout: Optional[float] = None) -> Any:
        return self.request("POST", path, json=body if body is not None else {}, idempotency_key=idempotency_key,
                            timeout=timeout)[1]

    # ---- identity and health ----
    def me(self) -> dict:
        return self.get("/me")

    def live(self) -> tuple:
        return self.request("GET", "/health/live", auth=False)

    def ready(self) -> tuple:
        """(status, body): a 503 is an answer, not an error: it says which check is failing."""
        return self.request("GET", "/health/ready", auth=False, accept=(200, 503))

    # ---- console reads ----
    def overview(self) -> dict:
        return self.get("/console/overview")

    def decisions(self, **filters) -> dict:
        return self.get("/decisions", **filters)

    def review_queue(self, **filters) -> dict:
        return self.get("/reviews", **filters)

    def backups(self) -> dict:
        return self.get("/operations/backups")

    # ---- products and decisions ----
    def products(self) -> dict:
        return self.get("/products")

    def product(self, product_id: int) -> dict:
        return self.get(f"/products/{int(product_id)}")

    def decision(self, product_id: int, version: Optional[int] = None) -> dict:
        """The latest approved decision, or one specific version."""
        if version is None:
            return self.get(f"/products/{int(product_id)}/decision")
        return self.get(f"/products/{int(product_id)}/decisions/{int(version)}")

    def history(self, product_id: int) -> dict:
        return self.get(f"/products/{int(product_id)}/decisions")

    def diff(self, product_id: int, from_version: int, to_version: int) -> dict:
        return self.get(f"/products/{int(product_id)}/diff", from_version=int(from_version), to_version=int(to_version))

    def trend(self, product_id: int) -> dict:
        return self.get(f"/products/{int(product_id)}/trend")

    def audit_check(self, product_id: int) -> dict:
        return self.get(f"/products/{int(product_id)}/audit-check")

    # ---- evidence and reviews ----
    def draft_evidence_item(self, evidence_id: int) -> dict:
        return self.get(f"/draft-evidence/{int(evidence_id)}")

    def review(self, review_id: int) -> dict:
        return self.get(f"/reviews/{int(review_id)}")

    def approve_review(self, review_id: int, body: dict, *, idempotency_key: Optional[str] = None) -> dict:
        return self.post(f"/reviews/{int(review_id)}/approve", body, idempotency_key=idempotency_key)

    def reject_review(self, review_id: int, reviewer: str, reason: str, *, idempotency_key: Optional[str] = None) -> dict:
        return self.post(f"/reviews/{int(review_id)}/reject", {"reviewer": reviewer, "reason": reason},
                         idempotency_key=idempotency_key)

    # ---- audit, security, metrics ----
    def audit_events(self, **filters) -> dict:
        return self.get("/audit/events", **filters)

    def security_events(self, **filters) -> dict:
        return self.get("/security-events", **filters)

    def metrics(self) -> dict:
        return self.get("/metrics", format="json")

    # ---- workbench (the original three-tab flows) ----
    def create_product(self, body: dict, *, idempotency_key: Optional[str] = None) -> dict:
        return self.post("/products", body, idempotency_key=idempotency_key)

    def submit_evidence(self, product_id: int, body: dict) -> dict:
        return self.post(f"/products/{int(product_id)}/evidence", body)

    def analyze(self, evidence_id: int) -> dict:
        return self.post(f"/evidence/{int(evidence_id)}/analyze")

    def propose(self, analysis_id: int) -> dict:
        return self.post(f"/analyses/{int(analysis_id)}/propose", timeout=MODEL_TIMEOUT)

    def proposal(self, proposal_id: int) -> dict:
        return self.get(f"/proposals/{int(proposal_id)}")

    def approve_proposal(self, proposal_id: int, approver: str, confirm: str) -> dict:
        return self.post(f"/proposals/{int(proposal_id)}/approve", {"approver": approver, "confirm": confirm})

    def reject_proposal(self, proposal_id: int, reviewer: str) -> dict:
        return self.post(f"/proposals/{int(proposal_id)}/reject", {"reviewer": reviewer})
