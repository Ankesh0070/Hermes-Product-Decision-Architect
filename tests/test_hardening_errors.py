"""Error contract: one envelope, stable codes, nothing leaked. (docs/API_ERRORS.md)"""
import sqlite3
from pathlib import Path

import pytest

from app import service
from app.api import _call
from app.hardening.errors import DEFAULT_STATUS, EVENT_TYPES, ApiError, ErrorCode
from hardening_support import ACTORS, BLOCK_EV, WARN_EV, Env

DOCS = Path(__file__).resolve().parent.parent / "docs" / "API_ERRORS.md"


@pytest.fixture
def env():
    return Env()


def assert_envelope(r, status, code):
    body = r.json()
    assert r.status_code == status
    assert set(body) == {"error", "detail"}
    err = body["error"]
    assert err["code"] == code and err["status"] == status
    assert err["request_id"] == r.headers["X-Request-ID"]          # the same id in header and body
    assert isinstance(err["message"], str) and err["message"]
    return body


# ---------- the mapping from domain exceptions to codes (unit) ----------
@pytest.mark.parametrize("exc, status, code", [
    (service.NotFound("x"), 404, "NOT_FOUND"),
    (service.Conflict("x"), 409, "CONFLICT"),
    (service.AlreadyDecided("x"), 409, "ALREADY_DECIDED"),
    (service.StaleVersion("x"), 409, "STALE_VERSION"),
    (service.EvidenceBlocked("x"), 409, "EVIDENCE_BLOCKED"),
    (service.InvalidApproval("x"), 422, "INVALID_APPROVAL"),
    (service.WarningsNotAcknowledged("x"), 422, "WARNINGS_NOT_ACKNOWLEDGED"),
    (service.ProposalRejected("x"), 422, "PROPOSAL_REJECTED"),
    (ValueError("x"), 422, "INVALID_INPUT"),
])
def test_domain_exception_to_code(exc, status, code):
    def boom():
        raise exc
    with pytest.raises(ApiError) as e:
        _call(boom)
    assert (e.value.status_code, e.value.code.value, str(e.value.detail)) == (status, code, "x")


def test_most_specific_exception_wins():
    """EvidenceBlocked IS a Conflict, WarningsNotAcknowledged IS an InvalidApproval: the subtype must be reported."""
    assert issubclass(service.EvidenceBlocked, service.Conflict)
    assert issubclass(service.WarningsNotAcknowledged, service.InvalidApproval)
    assert issubclass(service.AlreadyDecided, service.Conflict) and issubclass(service.StaleVersion, service.Conflict)


def test_unknown_exception_is_not_swallowed_by_call():
    with pytest.raises(KeyError):
        _call(lambda: {}["nope"])


def test_success_passes_through_call():
    assert _call(lambda a, b=0: a + b, 1, b=2) == 3


# ---------- the real thing over HTTP ----------
def test_domain_errors_over_http_keep_legacy_detail_and_add_codes(env):
    pid = env.make_product()
    r = env.get("/products/999999", "viewer")
    assert assert_envelope(r, 404, "NOT_FOUND")["detail"] == "product not found"

    dup = env.post("/products", "approver", json=env.product_body("Pricing"))
    body = assert_envelope(dup, 409, "CONFLICT")
    assert body["detail"] == body["error"]["message"] == "a product with this name already exists"

    draft = env.make_draft(pid)
    wrong = env.post(f"/drafts/{draft}/approve", "approver", json=env.approve_body(7))
    body = assert_envelope(wrong, 422, "INVALID_APPROVAL")
    assert "APPROVE v2" in body["detail"]


def test_blocked_warning_and_decided_have_their_own_codes(env):
    pid = env.make_product()
    blocked, warned = env.make_draft(pid), env.make_draft(pid)
    env.add_draft_evidence(blocked, **BLOCK_EV)
    env.add_draft_evidence(warned, **WARN_EV)

    r = env.post(f"/drafts/{blocked}/approve", "approver", json=env.approve_body(2, acknowledge_warnings=True))
    assert "BLOCKED" in assert_envelope(r, 409, "EVIDENCE_BLOCKED")["detail"]

    r = env.post(f"/drafts/{warned}/approve", "approver", json=env.approve_body(2))
    assert "acknowledge_warnings" in assert_envelope(r, 422, "WARNINGS_NOT_ACKNOWLEDGED")["detail"]

    ok = env.post(f"/drafts/{warned}/approve", "approver", json=env.approve_body(2, acknowledge_warnings=True))
    assert ok.status_code == 200
    again = env.post(f"/drafts/{warned}/approve", "approver", json=env.approve_body(3))
    assert_envelope(again, 409, "ALREADY_DECIDED")
    stale = env.post(f"/drafts/{blocked}/reject", "approver", json={"reviewer": ACTORS["approver"]})
    assert stale.status_code == 200
    third = env.make_draft(pid)                                    # based on v2
    assert env.post(f"/drafts/{third}/approve", "approver", json=env.approve_body(3)).status_code == 200


def test_stale_version_has_its_own_code(env):
    pid = env.make_product()
    first, second = env.make_draft(pid), env.make_draft(pid)       # both based on v1
    assert env.post(f"/drafts/{first}/approve", "approver", json=env.approve_body(2)).status_code == 200
    r = env.post(f"/drafts/{second}/approve", "approver", json=env.approve_body(3))
    assert_envelope(r, 409, "STALE_VERSION")


def test_framework_errors_use_the_same_envelope(env):
    assert_envelope(env.get("/no/such/route", "viewer"), 404, "ROUTE_NOT_FOUND")
    assert_envelope(env.request("DELETE", "/products", "viewer"), 405, "METHOD_NOT_ALLOWED")
    assert_envelope(env.get("/products"), 401, "AUTH_REQUIRED")


def test_validation_errors_say_where_and_why_but_never_echo_the_value(env):
    canary = "CANARY-9f3b1c-do-not-echo"
    body = env.product_body()
    body["decision"]["criteria"] = {"operator": ">=", "threshold": canary}
    body["name"] = ""
    r = env.post("/products", "approver", json=body)
    out = assert_envelope(r, 422, "VALIDATION_ERROR")
    assert canary not in r.text
    details = out["error"]["details"]
    assert {tuple(d["loc"]) for d in details} >= {("body", "name"), ("body", "decision", "criteria", "threshold")}
    assert all(set(d) == {"loc", "msg", "type"} for d in details)          # no 'input', 'ctx', 'url'
    assert out["detail"] == details                                         # legacy field keeps its list shape


def _dev_app_with_route(path, fn):
    """Auth disabled (explicit test env), so the extra route needs no policy entry and no global state is touched."""
    e = Env(raise_server_exceptions=False, auth_mode="disabled")
    e.app.add_api_route(path, fn, methods=["GET"])
    return e


def test_unhandled_exception_returns_500_without_internals():
    def boom():
        raise RuntimeError("secret-internal-detail /srv/db")
    quiet = _dev_app_with_route("/__boom", boom)
    r = quiet.get("/__boom")
    out = assert_envelope(r, 500, "INTERNAL_ERROR")
    assert "secret-internal-detail" not in r.text and "RuntimeError" not in r.text and "Traceback" not in r.text
    assert out["error"]["message"] == "Internal server error."
    event = quiet.events(event_type="SERVER_ERROR")[0]
    assert event["request_id"] == r.headers["X-Request-ID"] and event["status"] == 500
    assert event["detail"] == {"exception": "RuntimeError"}                # class name only, never the message


def test_locked_database_is_a_503_with_retry_hint():
    def locked():
        raise sqlite3.OperationalError("database is locked")
    quiet = _dev_app_with_route("/__locked", locked)
    r = quiet.get("/__locked")
    assert_envelope(r, 503, "SERVICE_UNAVAILABLE")
    assert r.headers["Retry-After"] == "1"


# ---------- the catalogue itself ----------
def test_every_code_has_a_status_and_an_event_type():
    assert set(DEFAULT_STATUS) == {c.value for c in ErrorCode}
    assert all(400 <= s < 600 for s in DEFAULT_STATUS.values())
    assert len({c.value for c in ErrorCode}) == len(list(ErrorCode))      # no duplicates
    assert set(EVENT_TYPES) == {"AUTH_FAILED", "ACCESS_DENIED", "RATE_LIMITED", "INPUT_REJECTED",
                                "IDEMPOTENCY_REJECTED", "ACTION_REJECTED", "REQUEST_REJECTED", "SERVER_ERROR",
                                "SUSPICIOUS_INPUT", "OUTPUT_FILTERED", "ROUTE_PROBE"}      # the last three are notices, not failures


def _documented_codes():
    """code -> (status, event) as written in the docs table (| `CODE` | 401 | `EVENT` | text |)."""
    rows = {}
    for line in DOCS.read_text(encoding="utf-8").splitlines():
        cells = [c.strip() for c in line.strip().strip("|").split("|")]
        if line.startswith("|") and len(cells) >= 4 and cells[0].startswith("`") and cells[1].isdigit():
            rows[cells[0].strip("`")] = (int(cells[1]), cells[2].strip("`"))
    return rows


def test_the_error_contract_document_matches_the_code_exactly():
    from app.hardening.errors import _META
    documented = _documented_codes()
    assert set(documented) == {c.value for c in ErrorCode}, "docs/API_ERRORS.md and ErrorCode disagree on which codes exist"
    for code, (status, event) in _META.items():
        assert documented[code.value] == (status, event), f"{code.value}: docs say {documented[code.value]}, code says {(status, event)}"


def test_request_id_is_on_every_response_including_success(env):
    r = env.get("/health")
    assert r.status_code == 200 and r.headers["X-Request-ID"].startswith("req_")
    assert r.headers["X-Content-Type-Options"] == "nosniff" and r.headers["Cache-Control"] == "no-store"
    assert r.headers["X-Frame-Options"] == "DENY"
