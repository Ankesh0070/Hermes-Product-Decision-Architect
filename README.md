# Hermes Product Decision Architect

Naya product evidence aaye to Hermes purane **approved** decision se compare karta hai, metric definition /
cohort / denominator / time window validate karta hai, change calculate karta hai, contradictions pakadta hai,
revision propose karta hai, **explicit approval** maangta hai, aur tabhi naya **immutable versioned** record save karta hai.

- Maths aur validation **code** karta hai (reproducible). Claude sirf proposal likhta hai (structured, Hinglish).
- Approval ke bina koi decision nahi badalta. Purana version kabhi edit/delete nahi hota (DB triggers + hash chain).
- Docs: [PRD](docs/PRD.md) | [Architecture](docs/ARCHITECTURE.md) | [Schema](app/schema.sql) |
  [Security model](docs/SECURITY.md) | [API error contract](docs/API_ERRORS.md) | [Operator console](docs/CONSOLE.md) |
  [Deployment guide](docs/DEPLOYMENT.md) | [Operations](docs/OPERATIONS.md) | [Runbook](docs/RUNBOOK.md) |
  [Incident response](docs/INCIDENT_RESPONSE.md)

## Setup
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env      # phir ANTHROPIC_API_KEY bharo, ya: ant auth login
```

## Run
The API **requires an API key by default** (see [Production hardening](#production-hardening)). Create one, then start
(`python -m app.operations serve` is the production way: JSON logs, start-up checks, graceful shutdown; see
[Production operations](#production-operations-and-observability)):
```powershell
python -m app.hardening.keytool new --id me --role admin --actor "Your Name"   # prints the key once + a JSON entry
# save the entry as keys.json ({"keys": [ ...entry... ]}; git-ignored), then in .env:
#   HERMES_API_KEYS_FILE=keys.json
uvicorn app.api:app --reload          # API (docs page is off while auth is enforced; see HERMES_ENABLE_DOCS)
streamlit run ui/streamlit_app.py     # operator console: sign in with the key it printed (see "Operator console" below)
```
Local-only shortcut with **no** authentication (refused unless you set both, so it cannot happen by accident):
```powershell
$env:HERMES_ENV="development"; $env:HERMES_AUTH_MODE="disabled"; uvicorn app.api:app --reload   # http://127.0.0.1:8000/docs
```

## Tests
```powershell
pytest                                 # offline, fake Claude
$env:RUN_LIVE="1"; pytest tests/test_live_eval.py -s    # real Claude (paid)
python scripts/check_repo_hygiene.py   # no secrets / .env / database files tracked by git (also runs in CI)
```

## Flow
`POST /products` (v1) -> `POST /products/{id}/evidence` -> `POST /evidence/{id}/analyze` ->
`POST /analyses/{id}/propose` -> `POST /proposals/{id}/approve` `{approver, confirm: "APPROVE v2"}`

## Decision engine (human drafts)
`POST /products/{id}/drafts` -> `POST /drafts/{id}/approve` `{approver, confirm: "APPROVE v2"}`.
Read: `GET /products`, `/products/{id}/decision`, `/products/{id}/decisions/{version}`, `/products/{id}/diff?from_version=1&to_version=2`.

## Known limits (v0.1)
- Sirf proportion metrics (numerator/denominator). Mean/revenue metrics abhi nahi.
- Metric text strict compare hota hai (case/whitespace ignore). Paraphrase ko mismatch maana jata hai: sahi hai to baseline wording mein dobara submit karo.
- Criteria (e.g. `>= 0.12`) approve par carry forward hota hai; badalna ho to naya product/decision v1 se.
- Auth ab hai (API keys + roles), lekin login/SSO nahi, roles global hain (per-product nahi), aur rate limiter per-process hai. Poori list: [docs/SECURITY.md](docs/SECURITY.md#11-known-limitations).

## Evidence validation (linked to a draft)

Evidence can be attached to a PENDING decision draft: `POST /drafts/{id}/evidence`, list with
`GET /drafts/{id}/evidence`. Each record is checked against the draft and gets a status:

| Status | Meaning |
|---|---|
| `VALID` | no issues |
| `WARNING` | usable, human should look (e.g. `TIME_WINDOW_PARTIAL`) |
| `BLOCKED` | not usable: `MISSING_SOURCE`, `DENOMINATOR_MISMATCH`, `COHORT_MISMATCH`, `METRIC_DEFINITION_MISMATCH`, `TIME_WINDOW_MISMATCH` (no overlap), `WINDOW_INVALID`, `INVALID_COUNTS` |

Blocked evidence is still stored (flagged), never dropped. Records are append-only.

## Approval workflow, versions and audit log

Draft approval is gated by the worst status of the evidence attached to the draft
(`GET /drafts/{id}/gate` previews it):

| Evidence | Gate | Approval |
|---|---|---|
| none, or all `VALID` | `ALLOW` | normal (`APPROVE v{n}` phrase) |
| any `WARNING` | `NEEDS_ACKNOWLEDGEMENT` | only with `"acknowledge_warnings": true` (else 422) |
| any `BLOCKED` | `BLOCKED` | refused (409), no override. Reject and write a new draft with correct evidence |

Each approved version stores approver, timestamp, evidence ids (`draft_evidence_ids`) and an
engine-generated `change_summary` (what changed vs the previous version, plus the draft's reason).
All of it is covered by the hash chain and frozen by triggers.

`audit_log` (append-only, `GET /products/{id}/audit-log?event_type=`) records `VERSION_CREATED`,
`DRAFT_APPROVED`, `DRAFT_REJECTED`, `PROPOSAL_APPROVED`, `PROPOSAL_REJECTED` and `APPROVAL_REFUSED`
(gate refusals). Rows are written in the same transaction as the action. The AI-proposal path keeps
its own comparability guardrails; the evidence gate applies to human drafts.

## Decision Review Orchestrator (new evidence -> reviewed, approved new version)

One workflow for "new evidence arrived for an existing decision":

1. `POST /products/{id}/reviews` submits the evidence. The engine validates it against the current approved
   decision, compares it, calculates the change (two-proportion z-test) and detects contradictions.
   The structured result is stored with the review. **No decision changes yet.**
2. The review result carries `evidence_status` (VALID / WARNING / BLOCKED), `gate`, `calculation`,
   `contradictions` and a `recommendation`: `NO_CHANGE`, `REVISE_RECOMMENDED`, `NEED_MORE_EVIDENCE`
   or `FIX_EVIDENCE` (BLOCKED evidence is stored but not calculated).
3. `POST /reviews/{id}/approve` routes through the gate: VALID allowed, WARNING needs
   `acknowledge_warnings: true`, BLOCKED refused (409). Only `NO_CHANGE` / `REVISE_RECOMMENDED` are approvable.
   `REVISE_RECOMMENDED` needs a `revision` (`verdict`, `decision_text`, `rationale`, optional `criteria`);
   `NO_CHANGE` can be approved as-is to re-baseline on the new evidence. Needs the `APPROVE v{n}` phrase.
4. Approval creates the next immutable version (`origin: REVIEW`, `review_id`, generated `change_summary`).
   `POST /reviews/{id}/reject` closes a review without touching the decision.
5. Every step is in the audit log: `REVIEW_CREATED`, `APPROVAL_REFUSED`, `REVIEW_APPROVED`, `REVIEW_REJECTED`,
   `VERSION_CREATED`.

The review path is pure code (no LLM). Windows: a *different* period is expected for new evidence, so only
overlap, older-than-baseline and very different lengths warn; invalid dates block.

## Decision Intelligence Layer

Every review result now carries an `intelligence` block (`GET /reviews/{id}/intelligence`), frozen with the
review. Pure code, advisory only: it never changes gates or approval rules.

- **Findings + severity:** the contradiction engine's items plus confidence-interval checks (Wilson 95% CI vs the
  decision's criterion) and a trend check, classified `CRITICAL > HIGH > MEDIUM > LOW > NONE`
  (`UNASSESSED` for BLOCKED evidence). Caps: small sample -> at most MEDIUM, WARNING evidence -> at most HIGH.
- **Trend:** Cochran-Armitage test over every usable measurement (decision baselines + non-blocked, non-rejected
  reviews), needs >= 3 non-overlapping windows. `GET /products/{id}/trend`.
- **Confidence (0-100, heuristic, capped at 95):** data quality x (sample size + signal clarity) +/- trend agreement,
  with the components listed. It is not a probability.
- **Executive recommendation:** `CONTINUE`, `MONITOR_CLOSELY`, `REVISE_DECISION`, `COLLECT_MORE_EVIDENCE`,
  `FIX_EVIDENCE`, with urgency, a "Verdict:" headline and a rationale split into facts, calculations, assumptions,
  caveats and drivers.
- **Audit:** a compact snapshot of all of it is written into `REVIEW_CREATED`, `APPROVAL_REFUSED`,
  `REVIEW_APPROVED` and `REVIEW_REJECTED`. `GET /products/{id}/audit-check` reconciles the log against versions,
  reviews, drafts and proposals and lists anything missing.

## Production hardening

Every endpoint except the health probes (`GET /health`, `/health/live`, `/health/ready`) needs `Authorization: Bearer <key>`. Details, defaults and the deployment
checklist are in [docs/SECURITY.md](docs/SECURITY.md); the error format is in [docs/API_ERRORS.md](docs/API_ERRORS.md).

| What | How it behaves |
|---|---|
| Authentication | Static API keys; only their SHA-256 digests are stored. Enforced by default; cannot be disabled in `HERMES_ENV=production`. No keys configured = the server refuses to start. |
| Authorization | Roles `viewer`, `analyst`, `approver`, `auditor`, `admin`. Default deny: a route with no rule is `403`. Analysts prepare, approvers decide, auditors read the audit trail and `GET /security-events`. |
| Names on decisions | `approver` / `reviewer` / `author` / `submitted_by` / `approved_by` must be the caller's own name (`403 ACTOR_MISMATCH`). |
| Idempotency | `Idempotency-Key` header on any `POST`: a retry returns the original answer and never acts twice. `HERMES_REQUIRE_IDEMPOTENCY_KEY=true` makes it mandatory. |
| Errors | One envelope `{"error": {"code", "message", "status", "request_id"}, "detail"}` with stable codes. Nothing from the server's internals or from your input is echoed back. |
| Limits | Body 256 KiB, JSON only, field length / range caps, strict booleans, no `NaN`. |
| Rate limits | In-process token bucket (120 reads and 30 writes per minute per key; 10 failed logins per minute per address). `create_app(rate_limiter=...)` swaps in your own. |
| Correlation | `X-Request-ID` on every response, on the error body, on every audit row it caused and on its security event. |
| Security events | Denied / invalid / refused requests are stored append-only (`GET /security-events`). Keys, bodies and idempotency keys are never stored. |
| Secrets | `.env`, databases, key files and private keys are git-ignored; `scripts/check_repo_hygiene.py` fails CI if one is tracked or a token shape appears in any tracked file. |

Settings (all optional; see `.env.example`): `HERMES_ENV`, `HERMES_AUTH_MODE`, `HERMES_API_KEYS_FILE`,
`HERMES_RATE_LIMIT_PER_MINUTE`, `HERMES_RATE_LIMIT_WRITES_PER_MINUTE`, `HERMES_AUTH_FAIL_LIMIT_PER_MINUTE`,
`HERMES_MAX_BODY_BYTES`, `HERMES_REQUIRE_IDEMPOTENCY_KEY`, `HERMES_IDEMPOTENCY_TTL_SECONDS`, `HERMES_ENABLE_DOCS`,
`HERMES_OPS_DB_PATH`.

## Confidentiality and prompt-injection defence

Text written by people (evidence, decision text) is treated as **data, never as instructions**, and the product shows only its intended
behaviour: prompts, hidden rules, credentials, paths and internal detail are kept out of answers, errors, logs, events and the console.
Credentials pasted into a request are refused; instruction-like text is stored, flagged and kept away from the model; the model gets no
tools and its answer is checked (a leak is withheld, markup removed) before anything is stored; repeated probing is recorded and throttled
with the ordinary `429`. A person must still approve every change, with the exact phrase. The shipped prompt is in this public repository
and so is **not** secret: set `HERMES_PROMPT_FILE` for a private one. What is and is not guaranteed: [docs/CONFIDENTIALITY.md](docs/CONFIDENTIALITY.md).

## Operator console

`streamlit run ui/streamlit_app.py` is a web console for the people who run decisions. It is a client of the API only: every action goes
through the API's authentication, roles, validation, idempotency, audit log and hash chain. Full guide: [docs/CONSOLE.md](docs/CONSOLE.md).

| Page | For |
|---|---|
| Overview | Pending work, evidence VALID / WARNING / BLOCKED, approvals vs rejections, confidence summary, API health |
| Review queue | Read the evidence, then **approve** (typed `APPROVE v<n>`, warnings acknowledged) or **reject (a reason is mandatory)**; a BLOCKED review explains why it cannot be approved |
| Decisions, Decision detail | Filter and page every approved version; evidence, validation, metric changes, contradictions, intelligence, confidence |
| Version timeline | Append-only history with hash-chain status and a compare tool |
| Audit log | Events with filters, find-by-request-id, paging (`audit:read`) |
| Operations | Health and readiness, metrics, backup status, recent errors (`metrics:read` / `security:read`) |
| Workbench | Create a product; submit evidence and get an AI proposal |

You sign in with **your own** API key (the console asks the API who you are, and shows only what your role may do; the API still
enforces it). There are no restore / delete / key-management controls and no key or secret is ever shown. `HERMES_API_KEY` is
**not** used by the console unless you set `HERMES_UI_ALLOW_ENV_KEY=true` (single-user development).

## Production operations and observability

Running it in production is documented in [docs/OPERATIONS.md](docs/OPERATIONS.md) (every setting, log field and metric),
[docs/RUNBOOK.md](docs/RUNBOOK.md) (deploy, upgrade, roll back, back up, restore, rotate keys) and
[docs/INCIDENT_RESPONSE.md](docs/INCIDENT_RESPONSE.md) (triage, evidence, recovery).

| What | How it behaves |
|---|---|
| Probes | `GET /health/live` (is the process up) and `GET /health/ready` (database, schema, auth, not draining). Public, thin bodies, no reasons. |
| Logs | One JSON line per request: `request_id`, `actor`, `route` (template), `status_code`, `latency_ms`. Secrets redacted; no bodies or query strings. |
| Metrics | `GET /metrics` (Prometheus text; `auditor`/`admin`): requests, errors, latency, approvals / rejections / refusals, validation statuses, rate-limit events. |
| Audit query | `GET /audit/events?product_id=&event_type=&actor=&request_id=&since=&until=&limit=&cursor=`: safe filters, keyset pagination. |
| Backup / restore | `python -m app.operations backup / verify-backup / restore / check`. Online, checksummed, tamper-evident; restore never deletes. |
| Start-up | Refuses (no port opened) a database that is newer, interrupted, unreadable or whose hash chain no longer verifies. Backs up, then migrates older ones. Recovers after a crash. |
| Shutdown | SIGTERM drains: readiness fails, new writes get `503 Retry-After`, running requests finish, databases close. |

```powershell
python -m app.operations serve                 # run
python -m app.operations backup --keep 48      # snapshot (safe while running); exit 3 if it does not verify
python -m app.operations check --full          # read-only health check of the database file
```

Settings: `HERMES_DB_PATH`, `HERMES_LOG_FORMAT`, `HERMES_LOG_LEVEL`, `HERMES_STARTUP_CHECKS`, `HERMES_AUTO_MIGRATE`,
`HERMES_SHUTDOWN_GRACE_SECONDS`, `HERMES_BACKUP_DIR` (defaults are the safe ones; see `.env.example`).


## Production readiness (v1.0)

Hermes is built to be **run** by someone who did not write it, and to fail closed when it is configured or damaged badly.
Start with [docs/DEPLOYMENT.md](docs/DEPLOYMENT.md); the template is [`deploy/production.env.example`](deploy/production.env.example).

```powershell
python -m app.operations check-config --env-file /etc/hermes/hermes.env     # judge a configuration; exit 3 = errors
python -m app.operations serve                                              # production refuses to start on any error
python -m app.operations restore-drill                                      # prove the newest backup restores and starts
```

| Area | What it does | Details |
|---|---|---|
| Configuration | `HERMES_ENV=production` (the default) is judged: no keys, an in-memory or unset database path, checks not `enforce`, docs on, an unlimited rate limit, optional idempotency keys or `DEBUG` logging all **stop the start**. Secrets never appear in output. | OPERATIONS.md section 1a |
| Authentication | Per-person bearer keys (digests only, with expiry), five roles checked on the server for every route, default deny; console sessions expire. **No SSO or MFA**: the contract is written down. | DEPLOYMENT.md section 4, SECURITY.md |
| Network | Security headers on every answer, trusted-proxy client address, optional HTTPS refusal and HSTS, exact-origin CORS (none by default). **TLS is the reverse proxy's job.** | DEPLOYMENT.md section 5, SECURITY.md section 12 |
| Database | One connection used in turn with a bounded wait (this fixed a real duplicate-approval race), schema and append-only triggers verified at every start, backup/restore with a restore drill. | RUNBOOK.md sections 6 and 7 |
| Reliability | Bounded AI call and database wait, `503` answers that say whether to retry and never burn an `Idempotency-Key`, graceful drain, liveness and readiness probes. | API_ERRORS.md, OPERATIONS.md |
| Observability | JSON logs with request ids, Prometheus metrics, audit and security events, operator audit trail, recent errors in the console. | OPERATIONS.md, INCIDENT_RESPONSE.md |

**Known limitations, stated plainly:** no TLS in the app; one process and one SQLite file (no pool, no clustering); roles are global;
rate limits and metrics are per process; revoking a key needs a restart; no SSO/OIDC/MFA; the operator audit file is not tamper-evident;
**no real Anthropic call, reverse proxy or load test was run to produce this release**, so those are documented assumptions, not
verified facts (DEPLOYMENT.md section 9). The full lists are in SECURITY.md section 11 and OPERATIONS.md section 10.

## Reusable security baseline

The security controls of this project (secret redaction, prompt-injection screening, output firewall, tool allow-list, route policy,
rate limits, audit events, RAG isolation) have been separated into a package, [`baseline/`](baseline/README.md), with an
integration guide, a threat model, a deployment checklist and reusable contract tests, so that other projects can adopt the
same controls and the same attack tests. This project does **not yet use that package**: its own `app/hardening` code is
unchanged, and `tests/test_baseline_parity.py` fails if the two ever disagree on the shared attack and benign corpora.
The package has its own CI job and its own tests (`cd baseline && python -m pytest -q`); the root `pytest` run does not collect them.

## Universal agent and model adapters

A second, separate part of this repository: a bounded agent loop on the baseline. The model asks; the server decides. The product
above does **not use it**: `app/` calls Claude on its own.

| Package | What it is | Docs |
|---|---|---|
| [`agent/`](agent/README.md) | The loop, its limits, planned runs with approval gates, a record of every tool call, and an offline evaluation harness | [core](agent/docs/AGENT_CORE.md), [planning](agent/docs/AGENT_PLANNING.md), [execution](agent/docs/AGENT_EXECUTION.md), [evals](agent/evals/README.md) |
| [`adapters/claude/`](adapters/claude/README.md) | Puts the Claude Messages API in front of the loop; the caller hands in the client | [design](agent/docs/AGENT_MODEL_ADAPTER.md), [offline evaluation](adapters/claude/claude_evals/README.md), [live evaluation](adapters/claude/claude_live/README.md) |
| [`adapters/chat/`](adapters/chat/README.md) | Puts Groq or Gemini chat completions in front of the loop, with its own standard-library network client | [design](agent/docs/A6_CHAT_ADAPTER.md), [live smoke run](adapters/chat/chat_live/README.md) |

**What has been verified:** offline, with a scripted model, fake clients and, for Claude, locally the SDK on a mock transport.
Live, only one opt-in smoke run on 2026-12-24 through `adapters/chat`: two small tasks on Groq and two on Gemini, one of each
pair using a child run ([result](agent/docs/A6_CHAT_ADAPTER.md#first-run-2026-12-24)). It does not show how failures are
handled or how good a model is. **The agent has never been run against the Claude API**; that live evaluation is opt-in,
costs money and has not been run.
The agent has no file or code tools, sandbox, memory or persistence.

The root `pytest` run does not collect these tests either:

```powershell
cd agent; python -m pytest -q; python -m evals
cd ../adapters/claude; python -m pytest -q; python -m claude_evals
cd ../chat; python -m pytest -q
```
