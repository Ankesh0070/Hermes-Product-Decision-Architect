# Architecture

```
 Operator console (Streamlit, ui/)  ──HTTP──>  FastAPI (app/api.py)
                              │
                         app/service.py   (workflow, the only place that writes)
        ┌──────────┬──────────┼───────────────┬───────────────┐
 validation.py  calculations.py  contradictions.py   agent.py (Claude)   db.py (SQLite)
   (code)          (code)           (code)           (LLM, structured)    (+ triggers)
```

## Layers
| Module | Responsibility | Uses LLM? |
|---|---|---|
| `validation.py` | Compare evidence vs decision baseline: metric name/definition, numerator & denominator definition, cohort, window. Output: `COMPARABLE` / `PARTIAL` / `NOT_COMPARABLE` + issues | No |
| `calculations.py` | rates, absolute change (pp), relative change, 95% CI, two-proportion z-test | No |
| `contradictions.py` | Check evidence vs decision criteria (e.g. "ship if conversion >= 12%") and vs decision verdict | No |
| `agent.py` | Claude turns the analysis into a proposal (Hinglish). Structured output, no tools, no web | Yes |
| `service.py` | Orchestrates the flow; enforces guardrails; sole writer | No |
| `decision_engine.py` | Read decisions (latest/version/diff/products), create human-authored drafts, approve/reject drafts | No |
| `db.py` | Connection, schema, hash chain helpers | No |

## Flow
1. `POST /products/{id}/evidence` stores evidence (raw facts, as given).
2. `POST /evidence/{id}/analyze` -> validation + calculation + contradictions -> `analyses` row (deterministic, reproducible).
3. `POST /analyses/{id}/propose` -> Claude -> post-checks (guardrails) -> `proposals` row, status `PENDING`.
4. `POST /proposals/{id}/approve` {approver, confirm: "APPROVE v{N}"} -> inserts `decision_versions` N+1.
   `POST /proposals/{id}/reject` marks proposal `REJECTED`. Nothing else changes.

## Operator console (`ui/`)
`ui/streamlit_app.py` is the single entry point (`st.navigation`); `ui/console_pages/` holds one-line launchers and `ui/hermes_console/`
the code: `client.py` (the only thing that talks to the API: typed methods, error classification, key kept private, an
`Idempotency-Key` on every `POST`), `auth.py` / `identity.py` (sign-in; who the API says you are), `format.py` (pure wording and
row-building functions, unit-tested), `components.py` / `renderers.py` (loading, empty, error and permission-denied states; evidence, comparison
and intelligence widgets) and `views/` (one module per page). It never opens the database or imports `app/`.
Read-only endpoints added for it live in `app/console.py` (`GET /console/overview`, `/decisions`, `/reviews`, `/operations/backups`).
See [CONSOLE.md](CONSOLE.md).

## Guardrails (code, after the LLM)
- Comparability `NOT_COMPARABLE` -> action forced to `NEED_MORE_EVIDENCE`.
- Sample too small (either arm n < MIN_N) -> forced to `NEED_MORE_EVIDENCE`.
- `evidence_ids_cited` must be a subset of the evidence in the analysis, else proposal rejected.
- Proposal stores `base_version`; approve fails with 409 if the latest version moved.
- Claude's text is shown next to the engine's numbers; the engine numbers are the source of truth.

## Immutability
- `decision_versions`, `evidence`, `analyses`: triggers `RAISE(ABORT)` on UPDATE and DELETE.
- Only `proposals.status` can change (PENDING -> APPROVED/REJECTED, once; trigger enforces).
- Each version stores `content_hash = sha256(canonical json + prev_hash)`; `verify_chain()` recomputes.

## Facts / assumptions / calculations
Every proposal has three separate lists:
- **facts**: copied from stored evidence/decision (with evidence id),
- **calculations**: copied from the engine output,
- **assumptions**: anything not proven by data; labelled, never mixed with facts.

## Config
`.env`: `ANTHROPIC_API_KEY` (or `ant auth login`), `HERMES_MODEL`, `HERMES_DB_PATH`, `HERMES_MIN_N`.

## Decision engine (human drafts, reads, diffs)
Two gated ways to create version N+1; both need approver + `APPROVE v{N+1}` and a still-latest base version:

| Path | Created by | Needs evidence/analysis | Approve with |
|---|---|---|---|
| AI proposal | Claude, after analysis | yes | `POST /proposals/{id}/approve` |
| Human draft | a person (`decision_drafts`) | no, but `rationale` is mandatory | `POST /drafts/{id}/approve` |

Draft content is frozen by trigger; status leaves `PENDING` once (APPROVED + `approved_version`, or REJECTED).
Each version reports an `origin`: `BOOTSTRAP` (v1), `HUMAN_DRAFT`, or `AI_PROPOSAL`.
Reads: `GET /products`, `/products/{id}`, `/products/{id}/decision`, `/products/{id}/decisions/{version}`,
`/products/{id}/diff?from_version=&to_version=`, `/products/{id}/drafts`, `/drafts/{id}`.

## Evidence validation engine

`app/evidence_validation.py` (pure code, no LLM). Evidence rows live in `draft_evidence`, linked to a
`decision_drafts` row. `validate_evidence(draft, evidence)` compares metric definition, denominator,
cohort and time window (text: case/whitespace-insensitive, like `validation.py`) and checks source and
counts. Window rule: identical = ok, partial overlap = WARNING, no overlap or bad dates = BLOCKED.
Rows are append-only (triggers); attaching evidence never changes the draft or any decision version.

## Approval workflow and audit

`decision_engine.approval_gate` maps the evidence roll-up to ALLOW / NEEDS_ACKNOWLEDGEMENT / BLOCKED;
`approve_draft` enforces it before writing anything. `service._insert_version` is still the only writer of
`decision_versions`; it now also stores `change_summary` and `draft_evidence_ids_json` and emits a
`VERSION_CREATED` audit row. Both new columns join the content hash only when non-empty, so versions
written before this change still verify. `db.connect` adds the columns to older databases.
Audit rows share the action's transaction (`audit.record` never commits); only a refused approval is
logged in its own transaction, since there is nothing to roll back.

## Decision review orchestrator

`app/review.py` ties the pieces together without adding new maths: `evidence_validation.validate_evidence`
(window mode `successor`), `calculations.compute_change`, `contradictions.detect_contradictions`, the same
VALID / WARNING / BLOCKED gate as draft approval, `service._insert_version` and `audit`. Reviews live in
`decision_reviews` (content frozen by trigger, status leaves PENDING once). `build_result` is a pure function;
`start_review` stores it, `approve_review` is the only writer of a version on this path (one transaction:
version + review status + audit rows). Versions gain a nullable `review_id` (hash-covered when set).
`audit_log` lost its `event_type` CHECK (events are validated in `audit.record`); `db.connect` rebuilds older
tables and keeps their rows.

## Decision intelligence layer

`app/intelligence.py` (pure functions) sits behind `review.start_review`: observations are collected from stored
data, `assess()` builds findings, severity, trend, confidence and the executive recommendation, and the block is
stored inside the review's frozen `result_json`. New statistics live in `calculations.py` (`wilson_interval`,
`trend_test`). `audit.snapshot`-style summaries go into review audit rows and `audit.reconcile` cross-checks the log.
Known gap: draft creation, draft evidence and the AI-proposal pipeline steps (submit / analyze / propose) are not
audited yet; existing tests assert exact audit event lists, so closing that gap needs deliberate test updates.

## Production hardening layer

`app/hardening/` wraps the API without changing the decision engine. Requests pass through four pure-ASGI middlewares
(outermost first), then the FastAPI routes:

```
 request -> RequestContext  : request id, security headers, last-resort 500, access log, security-event recording
         -> SecurityGate    : authenticate (keys.py) -> authorize (policy.py) -> rate limit (ratelimit.py)
         -> InputGuard      : body size (declared and streamed), content type
         -> Idempotency     : claim / replay / release an Idempotency-Key (opsstore.py)
         -> FastAPI routes  : pydantic limits, _actor() name binding, _call() maps domain errors to ApiError codes
```

| Module | Responsibility |
|---|---|
| `settings.py` | Environment -> frozen `Settings`; refuses unsafe combinations (auth disabled in production, both key sources). |
| `auth.py`, `keytool.py` | Key generation, SHA-256 digests, constant-time lookup, expiry, the key-management CLI. |
| `policy.py` | The single `ROUTE_POLICY` table and role -> permission sets. Default deny. A test keeps it equal to the real routes. |
| `ratelimit.py` | `RateLimiter` protocol and the in-memory token bucket. |
| `errors.py` | `ErrorCode` catalogue, `ApiError`, the one error envelope, exception handlers. |
| `limits.py` | Size and range constants shared by models, middleware and docs. |
| `context.py` | Per-request context (a `ContextVar`), so `audit.record` can stamp the request id without importing the web layer. |
| `opsstore.py` | Append-only `security_events` and `idempotency_keys` on **their own** SQLite connection. |
| `middleware.py` | The four middlewares above. A single place (`RequestContext._finish`) records security events. |

Design decisions worth knowing:

* **The ops store is separate from the domain connection.** The middleware runs on the event loop and the endpoints on
  worker threads; one shared connection would let the security layer commit another request's half-finished decision.
* **Correlation ids live in a side table** (`audit_request`, append-only, no foreign key), not a new `audit_log` column, so
  the audit log's layout, and every database written before this layer, is unchanged and migrates by just opening it.
* **Routes are matched from an explicit leaf-route list** (`app.state.leaf_routes`), because recent FastAPI versions hide
  included routes behind a lazy router object.
* **Domain exceptions gained two subclasses** of `Conflict` (`AlreadyDecided`, `StaleVersion`) so the API can report distinct
  codes; messages and statuses are unchanged.
* **`create_app(settings, rate_limiter=...)`** builds an isolated app (tests build many); `app.api:app` is `create_app()`
  from the environment.

## Production operations layer

`app/operations/` adds what running the service needs, on top of the hardening layer and without changing the decision engine.
Full detail and every setting: [OPERATIONS.md](OPERATIONS.md); procedures: [RUNBOOK.md](RUNBOOK.md), [INCIDENT_RESPONSE.md](INCIDENT_RESPONSE.md).

| Module | Responsibility |
|---|---|
| `logs.py` | JSON / text formatters, secret redaction, `configure_logging` (idempotent, restorable), `log_event`. |
| `metrics.py` | In-process registry (counters, gauges, a histogram), bounded cardinality, Prometheus text. `CATALOG` is the single list of metrics. |
| `lifecycle.py` | `STARTING -> READY -> DRAINING -> STOPPED`, in-flight accounting, `wait_idle`, signal handlers. |
| `database.py` | The decision database handle (one lazily opened connection per app, a read-only ping, a clean close). |
| `health.py` | `ReadinessProbe`: the checks behind `/health/ready`, cached for a second, with thin bodies. |
| `integrity.py` | Read-only checks shared by start-up, backup and `check`: SQLite integrity, hash chains, row counts. |
| `startup.py` | Fail-closed start-up: crash recovery, read-only integrity check, backup-then-migrate, version checks. |
| `backup.py` | Online backup with a manifest, verification, retention, and restore that never deletes. |
| `auditquery.py` | `GET /audit/events`: validated filters, keyset pagination, fully parameterised SQL. |
| `cli.py` | `python -m app.operations <backup|check|check-config|list-backups|migrate|restore|restore-drill|serve|verify-backup>`; writes `operator-audit.jsonl` for the four that change state. |

Where it plugs in: `RequestContextMiddleware` (the outermost one) counts in-flight requests, refuses new writes while draining,
writes the access log line and updates the metrics, all in one place (`_finish`); `create_app` builds the `Database`,
`Metrics`, `Lifecycle` and `ReadinessProbe`, runs the start-up checks in the lifespan, and tears everything down in order.

Design decisions worth knowing:

* **Fail closed, and say why.** A database that is newer, interrupted, unreadable, or fails its hash chains stops the start;
  nothing is "fixed" silently. The refusal never modifies the file (the check reads it read-only, before `connect()` can re-create a trigger).
* **A schema version stamp** (`PRAGMA user_version`, `db.SCHEMA_VERSION`) lets an old build refuse a newer database and lets start-up decide, before touching anything, whether to back up and migrate.
* **Backups are verified artefacts**, not copies: manifest + checksum + re-verification before any restore. An unverified backup is kept but can never be restored or pruned.
* **Probes are public and thin; reasons go to the log.** Liveness checks nothing but the event loop, so a busy database cannot cause a restart storm.
* **Metrics labels are templates, never values**: no person, key, product or URL ever becomes a label.
* **`get_conn` reads `app.state.database`** (it used to be a module global), so every app instance owns and closes its own connection.
* **A hot journal is recovered, not refused**: a read-only open cannot recover one, so start-up copies the crash image and lets SQLite roll back.


## Production readiness layer (v1.0)

Nothing in the decision engine changed. This layer closes the gaps between "the code is correct" and "it can be run, and
recovered, by someone who did not write it". It adds to the two layers above rather than replacing them.

```
 start      : load settings -> production gate (production.py: errors refuse, warnings log) -> start-up checks
              (integrity, hash chain, schema shape) -> migrate (backup first) -> serve
 request    : RequestContext (id, trusted-proxy address, headers, CORS preflight, HTTPS refusal, last-resort 500)
              -> SecurityGate -> InputGuard -> Idempotency -> route
                   route -> DbLease (one connection, taken in turn, bounded wait) -> domain code
                   route -> proposer (bounded AI call, failure -> 503 UPSTREAM_UNAVAILABLE, nothing stored)
 operator   : CLI (backup / restore / migrate / restore-drill) -> operator-audit.jsonl beside the backups
 console    : sign in with a person's key -> session with idle and maximum age -> API
```

| Module | Responsibility |
|---|---|
| `hardening/production.py` | `assess(settings, env)` returns findings (error / warning); `enforce` refuses to start on errors; `effective_config` and `report` describe the configuration with every secret removed; `KNOWN_VARIABLES` drives typo detection. |
| `hardening/network.py` | `ProxyTrust`: which peers may say what the client address and scheme were (right-to-left `X-Forwarded-For`, believed only from configured peers), and whether a trusted proxy reported plain http. |
| `hardening/middleware.py` | `SECURITY_HEADERS` on every answer, the HTTPS refusal, the CORS allow-list and preflight, and `_database_unavailable` (SQLite failures become `503 SERVICE_UNAVAILABLE` with no SQLite text). |
| `operations/database.py` (`DbLease`) | The shared decision connection is handed out in turn with a bounded wait (`HERMES_DB_BUSY_TIMEOUT_MS`); released while the AI service is called. |
| `operations/logs.py` (`scrub_fields`) | Secret-shaped values and secret-named fields are removed from every log record before it is formatted. |
| `agent.py` (`ProposerUnavailable`) | One exception for "the AI service did not answer", with a fixed `reason` and a `retryable` flag; the provider's own text is dropped. |
| `operations/integrity.py` (`shape_problems`) | Compares the live schema with the one this build creates: missing tables, columns, append-only triggers, and triggers that no longer `RAISE`. |
| `operations/cli.py` | `check-config`, `restore-drill`, and the operator audit trail. |
| `ui/hermes_console/auth.py` | Session start/expiry on a replaceable monotonic clock; no development shortcuts in production. |
| `deploy/production.env.example` | The reviewed production profile; a test keeps it a clean configuration. |

Design decisions worth knowing:

* **The gate belongs to the app, not the launcher.** `uvicorn app.api:app` imports the same `create_app`, so the refusal sits
  there; a deployment cannot bypass it by choosing a different way to start.
* **Production is judged only when asked for.** `HERMES_ENV=development|test` gets one warning, so the 1,300 existing tests and
  local work are unchanged, and nothing weaker can be mistaken for production.
* **Proxy headers are believed only from configured peers**, and the address list is read from the right: believing
  `X-Forwarded-For` from anyone would let a caller choose the address the login throttle sees.
* **One connection, used in turn, not a pool.** SQLite has one writer; a pool would add connections without adding throughput and
  would make the "approve once" guarantee depend on locking rather than on a single place. The lease is released while the AI is
  called, so a slow provider cannot block unrelated requests.
* **Dependencies are bounded one by one, not by a global deadline.** Cancelling a handler mid-write invites the duplicate a retry
  then causes. The database wait, the AI timeout and retries, and the ops store timeout are each bounded and tested.
* **A failed dependency never leaves a trace that blocks the retry.** The 503 stores nothing, and the idempotency key is released, so the same
  request can simply be sent again.
* **The schema is part of the integrity check.** A valid hash chain proves the *rows* are intact; it says nothing about whether
  the protections that keep them intact are still there, so start-up, `check`, backup verification and the restore drill all look.
* **No fake integrations.** There is no SSO, no secret manager, no proxy included; the deployment guide says what Hermes assumes
  and the known-limitations lists say what is missing.

## Confidentiality layer (black-box security)

Nothing in the decision engine changed. This layer decides what may be seen, and treats every text written by a person as data. It
adds stages around the existing flow; full design, guarantees and limits: [CONFIDENTIALITY.md](CONFIDENTIALITY.md).

```
 request  : ... -> SecurityGate (route policy, also for a route it cannot name; probe check for unknown paths)
              -> InputGuard -> Idempotency -> ContentScreen (refuse credentials; flag instruction-like text; never reads the model)
 propose  : service.propose -> _defend_input (redact secrets, withhold instruction-like text, strip hidden characters)
              -> agent (fixed prompt + untrusted-data envelope; toolguard allow-list; no tools) -> provider
              -> outputguard.inspect (withhold leaks, clean markup) -> guardrails (existing) -> a PENDING proposal
 response : RequestContext egress filter (secret shapes replaced in every JSON answer)
```

| Module | Responsibility |
|---|---|
| `app/hardening/redaction.py` | One set of secret and internal-detail patterns, used for logs, events, model input and output, and responses. |
| `app/hardening/promptdefense.py` | Normalisation, decoding, multilingual detection, quarantine of instruction-like text in the model's context. |
| `app/hardening/outputguard.py` | The model's answer: leak detection against the protected prompt, markup cleaning, size limits. |
| `app/hardening/toolguard.py` | The closed list of arguments a provider request may carry; the (empty) tool allow-list. |
| `app/hardening/middleware.py` | `ContentScreenMiddleware`, the probe check, the egress filter, `UNLISTED_ROUTE` fail-closed. |
| `app/agent.py` | The untrusted-data envelope, `HERMES_PROMPT_FILE`, the one place a model is called. |

Decisions: **flag, do not reject** business text at the door (a detector that blocks teaches people to work around it, and the
model never sees flagged text anyway); **one generic refusal** whichever internal check fired; **the model's answer is
never trusted**, so it is checked like any other input; and **authority never comes from text**: only a role plus an exact
confirmation phrase changes a decision.
