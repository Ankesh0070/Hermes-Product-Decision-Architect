# Changelog

Versions follow semantic versioning. Event type names (`core/events.py`) and error codes (`core/errors.py`) are part of the
public interface: dashboards and clients key on them, so they are added to and never renamed.

## Unreleased

- `core.tools.ToolDenied` has a new attribute, `handler_ran`: True when `ToolRunner` had already called the handler, so the refused or failed call may have done something. Reasons, events and control flow are unchanged.
- Rules as data (Phase 1, first slice): the redaction rules are now `spec/rules/redaction.json`, versioned (`MANIFEST.json`, ruleset 1.0.0, SHA-256 per file) and read by `secbase.rules`, which refuses a file that does not match the manifest. Behaviour is unchanged: a golden record made from the old code (`spec/conformance/redaction_cases.json`, 56 cases, test secrets built from `spec/fakes.json`) and an equality proof of the compiled patterns pass. `tools/sync_spec.py` keeps the manifest and the package copy in step and enforces the version policy; see `docs/RULES.md` and `docs/PHASE1_PLAN.md`.
- Rules as data (Phase 1, second slice): the screening rules are `spec/rules/screening.json` (ruleset 1.1.0): 81 instruction-like rules in a dozen languages, the detectors and the two folding tables, and the project's own rules as templates. Behaviour is unchanged: a golden record made from the old module (`spec/conformance/screening_cases.json`, 310 cases and 14 quarantine cases, every rule fired by at least one) and an equality proof of 445 compiled patterns plus a sweep of every code point for the invisible-character patterns.
- Licence: Apache-2.0 (`LICENSE`, `pyproject.toml`). Names of projects and people are removed from the folder; a test keeps it that way.
- `config`: a project is described by one JSON file (`secbase.config.json`): vocabulary (the `Profile`), roles, routes, limits,
  tools, RAG options, audit sinks and deployment target. Unknown keys are errors; a setting weaker than the secure default is an
  error unless the file lists an override (id from a fixed catalogue, reason, owner, expiry). Overrides expire, are limited by
  environment, and are recorded as `OVERRIDE_ACTIVE` at every start. See `docs/CONFIG.md`.
- `Guard`: builds the Shield, tool runner, authorisation by role order and RAG options from a configuration. Refuses to start
  with an expired override, or with `rate_store: external` and no shared limiter.
- `spec/`: `config.schema.json`, `events.schema.json` and `conformance/config_cases.json` describe the format for other
  languages and editors; every implementation must give the same errors and warnings for the same cases.
- `secbase init --kind <kind>` and `secbase validate-config FILE [--strict]`. `check` is unchanged.
- New event type `OVERRIDE_ACTIVE` (added, nothing renamed). `SecurityEvent.as_dict()`.
- Fix: `Shield` replaced a shared rate limiter that was still empty with a private one (an empty limiter is falsy), so counters
  were split and an external store was never used. The same pattern in the reference application's sink. Regression test added.

## 0.1.0

First release. Extracted from the security work of a decision-agent application and generalised.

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
