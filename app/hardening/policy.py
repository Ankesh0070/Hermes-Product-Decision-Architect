"""Who may call what. One table, default deny.

A request is allowed only if its route is listed in ROUTE_POLICY and the caller's role grants the permission
listed there. A route that is missing from the table is refused (fail closed), and a test keeps the table and
the app's real routes in sync, so adding an endpoint without deciding its access rule fails the build.
"""

PUBLIC = "public"            # no credentials needed (liveness probe, and the docs when explicitly enabled)

# ---- permissions ----
SELF_READ = "self:read"
DECISION_READ = "decision:read"
INTELLIGENCE_READ = "intelligence:read"
EVIDENCE_WRITE = "evidence:write"
DRAFT_WRITE = "draft:write"
REVIEW_WRITE = "review:write"
PROPOSAL_WRITE = "proposal:write"        # calls Claude: costs money, so it is its own permission
DECISION_APPROVE = "decision:approve"    # approve OR reject: both are decisions
PRODUCT_CREATE = "product:create"        # stores an initial decision as approved
AUDIT_READ = "audit:read"
SECURITY_READ = "security:read"
METRICS_READ = "metrics:read"            # operational counters: route names, error rates, decision counts (no decision data)

PERMISSIONS = (SELF_READ, DECISION_READ, INTELLIGENCE_READ, EVIDENCE_WRITE, DRAFT_WRITE, REVIEW_WRITE,
               PROPOSAL_WRITE, DECISION_APPROVE, PRODUCT_CREATE, AUDIT_READ, SECURITY_READ, METRICS_READ)

_VIEWER = {SELF_READ, DECISION_READ, INTELLIGENCE_READ}
_ANALYST = _VIEWER | {EVIDENCE_WRITE, DRAFT_WRITE, REVIEW_WRITE, PROPOSAL_WRITE}
_APPROVER = _ANALYST | {DECISION_APPROVE, PRODUCT_CREATE}
_AUDITOR = _VIEWER | {AUDIT_READ, SECURITY_READ, METRICS_READ}

ROLE_PERMISSIONS = {
    "viewer": frozenset(_VIEWER),
    "analyst": frozenset(_ANALYST),
    "approver": frozenset(_APPROVER),
    "auditor": frozenset(_AUDITOR),
    "admin": frozenset(PERMISSIONS),
}
ROLES = tuple(ROLE_PERMISSIONS)

ROUTE_POLICY = {
    # liveness / docs
    ("GET", "/health"): PUBLIC,
    ("GET", "/health/live"): PUBLIC,         # operations: probes have no API key, and answer with no business data
    ("GET", "/health/ready"): PUBLIC,
    ("GET", "/openapi.json"): PUBLIC, ("HEAD", "/openapi.json"): PUBLIC,
    ("GET", "/docs"): PUBLIC, ("HEAD", "/docs"): PUBLIC,
    ("GET", "/docs/oauth2-redirect"): PUBLIC, ("HEAD", "/docs/oauth2-redirect"): PUBLIC,
    ("GET", "/redoc"): PUBLIC, ("HEAD", "/redoc"): PUBLIC,
    # who am I
    ("GET", "/me"): SELF_READ,
    # products and decisions
    ("POST", "/products"): PRODUCT_CREATE,
    ("GET", "/products"): DECISION_READ,
    ("GET", "/products/{product_id}"): DECISION_READ,
    ("GET", "/products/{product_id}/decision"): DECISION_READ,
    ("GET", "/products/{product_id}/decisions"): DECISION_READ,
    ("GET", "/products/{product_id}/decisions/{version}"): DECISION_READ,
    ("GET", "/products/{product_id}/diff"): DECISION_READ,
    # evidence -> analysis -> proposal (AI pipeline)
    ("POST", "/products/{product_id}/evidence"): EVIDENCE_WRITE,
    ("POST", "/evidence/{evidence_id}/analyze"): EVIDENCE_WRITE,
    ("POST", "/analyses/{analysis_id}/propose"): PROPOSAL_WRITE,
    ("GET", "/proposals/{proposal_id}"): DECISION_READ,
    ("POST", "/proposals/{proposal_id}/approve"): DECISION_APPROVE,
    ("POST", "/proposals/{proposal_id}/reject"): DECISION_APPROVE,
    # human drafts and their evidence
    ("POST", "/products/{product_id}/drafts"): DRAFT_WRITE,
    ("GET", "/products/{product_id}/drafts"): DECISION_READ,
    ("GET", "/drafts/{draft_id}"): DECISION_READ,
    ("GET", "/drafts/{draft_id}/gate"): DECISION_READ,
    ("POST", "/drafts/{draft_id}/approve"): DECISION_APPROVE,
    ("POST", "/drafts/{draft_id}/reject"): DECISION_APPROVE,
    ("POST", "/drafts/{draft_id}/evidence"): EVIDENCE_WRITE,
    ("GET", "/drafts/{draft_id}/evidence"): DECISION_READ,
    ("GET", "/draft-evidence/{evidence_id}"): DECISION_READ,
    # decision reviews
    ("POST", "/products/{product_id}/reviews"): REVIEW_WRITE,
    ("GET", "/products/{product_id}/reviews"): DECISION_READ,
    ("GET", "/reviews/{review_id}"): DECISION_READ,
    ("POST", "/reviews/{review_id}/approve"): DECISION_APPROVE,
    ("POST", "/reviews/{review_id}/reject"): DECISION_APPROVE,
    # intelligence
    ("GET", "/reviews/{review_id}/intelligence"): INTELLIGENCE_READ,
    ("GET", "/products/{product_id}/trend"): INTELLIGENCE_READ,
    # audit and security
    ("GET", "/products/{product_id}/audit-log"): AUDIT_READ,
    ("GET", "/products/{product_id}/audit-check"): AUDIT_READ,
    ("GET", "/security-events"): SECURITY_READ,
    ("GET", "/audit/events"): AUDIT_READ,    # cross-product audit query: filters + pagination
    # operator console reads (read-only, bounded, keyset-paged; app/console.py)
    ("GET", "/console/overview"): DECISION_READ,
    ("GET", "/decisions"): DECISION_READ,
    ("GET", "/reviews"): DECISION_READ,
    ("GET", "/operations/backups"): METRICS_READ,
    # operations
    ("GET", "/metrics"): METRICS_READ,
}
