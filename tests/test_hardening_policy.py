"""Authorization: the policy table, the role matrix, and default deny."""
import pytest

from app.hardening.policy import PERMISSIONS, PUBLIC, ROLE_PERMISSIONS, ROLES, ROUTE_POLICY
from hardening_support import Env

ALL = {"viewer", "analyst", "approver", "auditor", "admin"}
WRITERS = {"analyst", "approver", "admin"}
DECIDERS = {"approver", "admin"}
AUDIT = {"auditor", "admin"}

# The access rules, written down independently of policy.py: the table must agree with this specification.
WHO_MAY = {
    ("GET", "/me"): ALL,
    ("GET", "/products"): ALL,
    ("GET", "/products/{product_id}/decision"): ALL,
    ("GET", "/products/{product_id}/diff"): ALL,
    ("GET", "/drafts/{draft_id}/gate"): ALL,
    ("GET", "/reviews/{review_id}/intelligence"): ALL,
    ("GET", "/products/{product_id}/trend"): ALL,
    ("GET", "/products/{product_id}"): ALL,
    ("GET", "/products/{product_id}/decisions"): ALL,
    ("GET", "/products/{product_id}/decisions/{version}"): ALL,
    ("GET", "/products/{product_id}/drafts"): ALL,
    ("GET", "/products/{product_id}/reviews"): ALL,
    ("GET", "/drafts/{draft_id}"): ALL,
    ("GET", "/drafts/{draft_id}/evidence"): ALL,
    ("GET", "/draft-evidence/{evidence_id}"): ALL,
    ("GET", "/proposals/{proposal_id}"): ALL,
    ("GET", "/reviews/{review_id}"): ALL,
    ("POST", "/products"): DECIDERS,
    ("POST", "/products/{product_id}/evidence"): WRITERS,
    ("POST", "/evidence/{evidence_id}/analyze"): WRITERS,
    ("POST", "/analyses/{analysis_id}/propose"): WRITERS,
    ("POST", "/products/{product_id}/drafts"): WRITERS,
    ("POST", "/drafts/{draft_id}/evidence"): WRITERS,
    ("POST", "/products/{product_id}/reviews"): WRITERS,
    ("POST", "/drafts/{draft_id}/approve"): DECIDERS,
    ("POST", "/drafts/{draft_id}/reject"): DECIDERS,
    ("POST", "/reviews/{review_id}/approve"): DECIDERS,
    ("POST", "/reviews/{review_id}/reject"): DECIDERS,
    ("POST", "/proposals/{proposal_id}/approve"): DECIDERS,
    ("POST", "/proposals/{proposal_id}/reject"): DECIDERS,
    ("GET", "/products/{product_id}/audit-log"): AUDIT,
    ("GET", "/products/{product_id}/audit-check"): AUDIT,
    ("GET", "/security-events"): AUDIT,
    ("GET", "/audit/events"): AUDIT,          # operations milestone: cross-product audit query
    ("GET", "/metrics"): AUDIT,               # operations milestone: auditor and admin only (no dedicated monitor role)
    ("GET", "/console/overview"): ALL,        # operator-console milestone: read-only views for any signed-in role
    ("GET", "/decisions"): ALL,
    ("GET", "/reviews"): ALL,
    ("GET", "/operations/backups"): AUDIT,    # same audience as /metrics
}


def role_may(role, method, template):
    return ROUTE_POLICY[(method, template)] in ROLE_PERMISSIONS[role]


@pytest.fixture(scope="module")
def env():
    return Env(enable_docs=True)


def concrete_routes(env):
    """(method, template) for every real route, as the app itself reports them."""
    return sorted({(m, r.path) for r in env.app.state.leaf_routes() for m in r.methods})


# ======================= the table is complete and honest =======================
def test_every_real_route_has_an_access_rule(env):
    missing = [r for r in concrete_routes(env) if r not in ROUTE_POLICY]
    assert missing == [], f"routes without an access rule (they would be denied by default): {missing}"


def test_no_rule_points_at_a_route_that_does_not_exist(env):
    stale = [k for k in ROUTE_POLICY if k not in set(concrete_routes(env))]
    assert stale == []


def test_every_rule_names_a_known_permission_or_public():
    assert {v for v in ROUTE_POLICY.values() if v != PUBLIC} <= set(PERMISSIONS)
    assert {k for k, v in ROUTE_POLICY.items() if v == PUBLIC} <= {
        (m, p) for p in ("/health", "/health/live", "/health/ready", "/docs", "/redoc", "/openapi.json",
                         "/docs/oauth2-redirect") for m in ("GET", "HEAD")}


def test_every_role_only_holds_known_permissions_and_admin_holds_all():
    assert set(ROLES) == ALL
    assert all(perms <= set(PERMISSIONS) for perms in ROLE_PERMISSIONS.values())
    assert ROLE_PERMISSIONS["admin"] == set(PERMISSIONS)


def test_the_written_specification_covers_every_protected_route(env):
    protected = {r for r in concrete_routes(env) if ROUTE_POLICY[r] != PUBLIC and r[0] != "HEAD"}
    assert protected == set(WHO_MAY), f"spec and app disagree: {protected ^ set(WHO_MAY)}"


@pytest.mark.parametrize("route", sorted(WHO_MAY))
def test_the_table_matches_the_written_specification(route):
    assert {r for r in ROLES if role_may(r, *route)} == WHO_MAY[route]


def test_separation_of_duties_by_design():
    """The people who prepare a decision, approve it and audit it are different roles."""
    assert not role_may("analyst", "POST", "/drafts/{draft_id}/approve")
    assert not role_may("approver", "GET", "/products/{product_id}/audit-log")          # approvers cannot read their own trail
    assert not role_may("auditor", "POST", "/products/{product_id}/drafts")
    assert not role_may("viewer", "POST", "/products/{product_id}/evidence")
    assert role_may("auditor", "GET", "/products/{product_id}/decision")


# ======================= and the server really enforces it =======================
def test_matrix_over_http_every_role_on_every_route(env):
    checked = 0
    for method, template in concrete_routes(env):
        if ROUTE_POLICY[(method, template)] == PUBLIC or method == "HEAD":
            continue
        url = template.replace("{", "").replace("}", "")
        for part in ("product_id", "draft_id", "review_id", "evidence_id", "analysis_id", "proposal_id", "version"):
            url = url.replace(part, "1")
        for role in ROLES:
            kw = {"json": {}} if method == "POST" else {}
            r = env.request(method, url, role, **kw)
            if role_may(role, method, template):
                assert r.status_code not in (401, 403), (role, method, template, r.status_code, r.text)
            else:
                assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN", (role, method, template, r.status_code)
            checked += 1
    assert checked > 150


def test_denied_requests_do_nothing_and_say_why(env):
    before = env.conn.execute("SELECT COUNT(*) FROM products").fetchone()[0]
    r = env.post("/products", "viewer", json=env.product_body("Nope"))
    assert r.status_code == 403
    assert "viewer" in r.json()["error"]["message"] and "product:create" not in r.text
    assert env.conn.execute("SELECT COUNT(*) FROM products").fetchone()[0] == before
    event = [e for e in env.events() if e["error_code"] == "FORBIDDEN"][-1]
    assert event["event_type"] == "ACCESS_DENIED" and event["detail"] == {"required_permission": "product:create", "role": "viewer"}


def test_denial_happens_before_the_body_is_even_parsed(env):
    """A viewer posting garbage gets 403, not a 422 that would confirm the shape of the endpoint."""
    r = env.post("/products", "viewer", content=b"{not json", headers={"content-type": "application/json"})
    assert r.status_code == 403


def test_a_route_without_an_access_rule_is_denied_by_default():
    env = Env()
    env.app.add_api_route("/brand-new-endpoint", lambda: {"leaked": True}, methods=["GET"])
    for role in ROLES:                                                  # even admin: the rule must be written first
        r = env.get("/brand-new-endpoint", role)
        assert r.status_code == 403 and r.json()["error"]["code"] == "FORBIDDEN" and "leaked" not in r.text
    assert env.get("/brand-new-endpoint").status_code == 401           # and an anonymous caller learns nothing
    event = env.events(event_type="ACCESS_DENIED")[0]
    assert event["detail"] == {"reason": "no_policy"} and event["route"] == "/brand-new-endpoint"


def test_unknown_paths_need_a_key_before_they_even_say_404():
    env = Env()
    assert env.get("/definitely/not/here").status_code == 401           # no route enumeration for strangers
    assert env.get("/definitely/not/here", "viewer").status_code == 404
