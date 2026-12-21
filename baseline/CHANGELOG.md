# Changelog

Versions follow semantic versioning. Event type names (`core/events.py`) and error codes (`core/errors.py`) are part of the
public interface: dashboards and clients key on them, so they are added to and never renamed.

## 0.1.0

First release. Extracted from the security work of the Hermes Product Decision Architect and generalised.

- `core`: redaction (business-safe and loose rule tiers), windowed prompt-injection screening, untrusted-data envelope, output
  firewall, tool allow-list and runner, model-request policy, in-process rate limiter and probing allowance, security events,
  fixed error envelope. Standard library only.
- `http`: ASGI `Shield` (default-deny route policy, authentication, authorisation, body limits, input screening, egress filter,
  probing throttle, safe errors, security headers), Starlette route resolver and `policy_gaps`.
- `rag`: ingestion (type sniffing, hidden-text removal, screening before cleaning, quarantine, reviewer release), secure
  retriever (server-side tenant filter, second check, cache keyed per tenant), context builder, citation verification, answer
  leak guard. In-memory backend only.
- `pipeline`: `SecureChat` and `SecureRag`.
- `testing`: attack and benign corpora, scripted model, reference application, reusable HTTP and RAG contract tests.
- `cli`: `python -m secbase check`.
- `templates` and `docs`: adoption checklist, threat model template, `SECURITY.md`, CI job, test templates, deployment checklist.

Known limits are listed in `docs/BASELINE.md` section 4 and `docs/TESTING.md` section 5.
