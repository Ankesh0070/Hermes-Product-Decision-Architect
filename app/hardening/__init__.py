"""Production hardening layer: authentication, authorization, idempotency, error contract, input limits,
rate limiting, request correlation and security events. See docs/SECURITY.md and docs/API_ERRORS.md.

Everything here is optional plumbing around the decision engine. It never changes a decision rule:
the BLOCKED/WARNING approval gates, hashing and audit logic live where they always did."""
