# Production security model

This describes what the API enforces today, how to run it safely, and what it does **not** protect against.
Error responses are specified in [API_ERRORS.md](API_ERRORS.md). The code lives in `app/hardening/`.

## 1. What is protected, and from whom

Hermes keeps a hash-chained, immutable record of product decisions. The things worth protecting are:

1. **Who may change a decision.** Only an authorised human, by name, with an explicit confirmation phrase.
2. **The record's integrity.** No approved version is ever edited or deleted (database triggers + hash chain, unchanged by this milestone).
3. **The audit trail**, including the record of refused and invalid attempts.
4. **Availability and cost.** The proposal endpoint calls a paid LLM; the API must not be trivially floodable.
5. **Secrets.** API keys, the Anthropic key and database files must never reach the repository, a response or a log.

Threats considered: an anonymous network caller; a legitimate user acting outside their role; a legitimate user
acting *as someone else*; an over-eager retry or double click; malformed or hostile input; credential guessing;
accidental commit of secrets. Out of scope: see [section 11](#11-known-limitations).

## 2. Defaults: secure, and hard to make insecure by accident

| Setting | Default | Notes |
|---|---|---|
| `HERMES_ENV` | `production` | `production`, `development` or `test`. |
| `HERMES_AUTH_MODE` | `enforced` | `disabled` is **refused** while `HERMES_ENV=production`. Running without authentication takes two deliberate settings (`HERMES_ENV=development` and `HERMES_AUTH_MODE=disabled`), and the server logs a warning at startup. |
| API docs (`/docs`, `/redoc`, `/openapi.json`) | off when auth is enforced | They would reveal the whole API to strangers. `HERMES_ENABLE_DOCS=true` turns them on. They are on by default only when auth is disabled. |
| No API keys configured | server **refuses to start** | And if it is somehow reached anyway, protected endpoints answer `503 AUTH_NOT_CONFIGURED`. It never falls back to open access. |
| An endpoint with no access rule | `403` | See [section 4](#4-authorization). |

## 3. Authentication

Clients send `Authorization: Bearer <key>`. Keys are random (`hpk_` + 256 bits from `secrets.token_urlsafe`).

* **Only a SHA-256 digest of each key is stored**, in a key file (`HERMES_API_KEYS_FILE`) or inline JSON
  (`HERMES_API_KEYS`; setting both is a startup error). A leaked key file does not reveal the keys. Because keys
  are high-entropy random values, a fast hash is appropriate (it would not be for human passwords).
* Digests are compared with `hmac.compare_digest` against **every** configured key with no early exit, so response
  timing does not reveal which key, or how much of one, matched.
* A missing, malformed, unknown or expired key gets `401`. `AUTH_REQUIRED` means no usable credentials were sent;
  `AUTH_INVALID` covers unknown **and** expired keys identically, so a caller cannot tell a revoked key from a
  guessed one. The operator can tell: the security event records the reason (`unknown_key`, `expired`) and, for an
  expired key, its id.
* Presented keys are never written anywhere: not in logs, security events, audit rows or error bodies.

### Creating and managing keys

```powershell
python -m app.hardening.keytool new --id alice --role approver --actor "Alice Sharma" --expires 2027-06-30
```

This prints the key **once** and the JSON entry to add to your key file (the entry contains only the digest).
Keep the key file outside the repository (`*api_keys*.json` and `secrets/` are git-ignored); `python -m
app.hardening.keytool check <file>` validates a file. Entry fields:

| Field | Required | Meaning |
|---|---|---|
| `id` | yes | Unique label (`A-Za-z0-9._-`). Appears in security events and the idempotency store, never the key. |
| `role` | yes | One of the roles in section 4. |
| `sha256` | yes | 64 lowercase hex characters. |
| `actor` | no | The name this key acts as (section 5). Defaults to `id`, so a key always has exactly one name it may use. |
| `expires_at` | no | ISO date or timestamp (UTC if no zone). |

**Rotation:** add the new key, restart, move clients over, remove the old entry, restart. **Revocation:** remove the
entry (or set `expires_at` in the past) and restart. Keys are read at startup; there is no hot reload.

## 4. Authorization

Role-based, **default deny**. One table (`app/hardening/policy.py: ROUTE_POLICY`) maps every `(method, route)` to
the permission it needs; every role is a fixed set of permissions.

| Permission | viewer | analyst | approver | auditor | admin |
|---|:-:|:-:|:-:|:-:|:-:|
| `self:read` (`GET /me`) | yes | yes | yes | yes | yes |
| `decision:read` (products, decisions, diffs, drafts, reviews, evidence, proposals, gate, `GET /decisions`, `GET /reviews`, `GET /console/overview`) | yes | yes | yes | yes | yes |
| `intelligence:read` (review intelligence, trend) | yes | yes | yes | yes | yes |
| `evidence:write` (submit evidence, analyze) | | yes | yes | | yes |
| `draft:write` (create drafts, attach evidence) | | yes | yes | | yes |
| `review:write` (start reviews) | | yes | yes | | yes |
| `proposal:write` (generate an AI proposal, which spends money) | | yes | yes | | yes |
| `decision:approve` (approve **and** reject drafts, reviews, proposals) | | | yes | | yes |
| `product:create` (create a product with its first approved decision) | | | yes | | yes |
| `audit:read` (`audit-log`, `audit-check`, `GET /audit/events`) | | | | yes | yes |
| `security:read` (`GET /security-events`) | | | | yes | yes |
| `metrics:read` (`GET /metrics`, `GET /operations/backups`) | | | | yes | yes |

Design intent: the people who **prepare** a decision (analyst), **make** it (approver) and **audit** it (auditor)
are different roles. An approver cannot read the audit trail of their own approvals; an auditor cannot change anything.
The only public endpoints are the health probes (`GET /health`, `GET /health/live`, `GET /health/ready`; they answer with no business
data and no reasons, see [OPERATIONS.md](OPERATIONS.md) section 3), plus the docs when enabled. There is no read-only monitoring role: a
metrics scraper needs an `auditor` key, which can also read the audit log (known limitation).

* **Fail closed.** A route that is not in the table gets `403` for every role, admin included. A test compares the
  table with the application's real routes, so adding an endpoint without writing its access rule fails the build.
* **Authorisation runs before the body is read.** An unauthorised caller gets `403` whether or not their body was
  valid, so errors never confirm the shape of an endpoint to someone who may not use it.
* **Unknown paths** require a valid key before they answer `404`, so strangers cannot enumerate routes.

## 5. A name on a decision is the caller's own

The body fields that name who is acting (`approved_by`, `author`, `submitted_by`, `approver`, `reviewer`) are
recorded in versions, drafts, reviews and the audit log. With authentication enforced, each must equal the
`actor` of the authenticated key, otherwise `403 ACTOR_MISMATCH` and nothing is changed. An approver with a valid key
cannot approve "as" a colleague. (With auth disabled in local
development the name is taken as given, because there is nothing to bind it to.)

## 6. Abuse controls

### Rate limiting (no external infrastructure)

An in-process token bucket, per authenticated key:

| Bucket | Default | Applies to |
|---|---|---|
| reads | 120 / minute | `GET` |
| writes | 30 / minute | `POST` |
| failed authentications | 10 / minute **per client IP** | requests with a missing or wrong key |
| probing | 8 / minute per key | instruction-like text in a write, or a request for a path that is not a route (`HERMES_PROBE_LIMIT_PER_MINUTE`, [CONFIDENTIALITY.md](CONFIDENTIALITY.md)); the answer is the ordinary `429` |

`0` turns a limit off (`HERMES_RATE_LIMIT_PER_MINUTE`, `HERMES_RATE_LIMIT_WRITES_PER_MINUTE`,
`HERMES_AUTH_FAIL_LIMIT_PER_MINUTE`, `HERMES_PROBE_LIMIT_PER_MINUTE`). Over the limit: `429 RATE_LIMITED` with `Retry-After`; allowed responses carry
`X-RateLimit-Limit` and `X-RateLimit-Remaining`. Once an address has used its failed-authentication allowance its
bad-key answers become `429` (credential guessing slows to 10 per minute) while **valid keys are never blocked by
that bucket**, so one bad client cannot lock out everyone behind the same address. Denied requests (`401`, `403`)
do not spend a caller's read/write allowance. Memory is bounded (least-recently-used keys are forgotten past 10,000).

**The hook:** the limiter is the `RateLimiter` protocol in `app/hardening/ratelimit.py` (`hit`, `peek`). To share limits
across several processes, pass your own implementation (for example one backed by a shared store) to
`create_app(rate_limiter=...)`. Nothing else changes.

### Idempotency

Send `Idempotency-Key: <8-128 chars of A-Z a-z 0-9 . _ : ->` on any `POST` (create product / draft / review,
approve, reject, propose...). The server then acts **at most once** for that key:

* the first request runs and, if it succeeds (`2xx`), its response is stored for 24 hours (`HERMES_IDEMPOTENCY_TTL_SECONDS`);
* a retry with the same key and the same request returns the stored response (`Idempotent-Replay: true`) without doing anything again;
* the same key with a *different* method, path, query or body is `422 IDEMPOTENCY_KEY_REUSED`;
* a retry while the first is still running is `409 IDEMPOTENCY_IN_PROGRESS` (with `Retry-After`);
* a failed request releases the key, so the corrected request can reuse it;
* keys are scoped to the caller: one caller can neither replay nor probe another's.

`HERMES_REQUIRE_IDEMPOTENCY_KEY=true` makes the header mandatory on every `POST` (`400 IDEMPOTENCY_KEY_REQUIRED`).
Independently of the header, the domain already refuses double approval (`ALREADY_DECIDED`) and approval of a stale
version (`STALE_VERSION`), so a duplicate approve can never create two versions; the key additionally makes the
*retry* return the original success instead of a conflict, and protects creates, which have no natural guard.
The claim on a key is a single atomic database insert, so concurrent duplicates cannot both run; a request that
crashed mid-flight holds its key for at most 60 seconds (`HERMES_IDEMPOTENCY_LOCK_SECONDS`).

### Input limits

| Limit | Value | Result |
|---|---|---|
| Request body | 256 KiB (`HERMES_MAX_BODY_BYTES`), enforced on `Content-Length` **and** on the bytes actually received (chunked uploads) | `413` |
| Content type of a body | `application/json` (or `+json`) | `415` |
| Names / actors / dates / short text / text / long text / confirm phrase | 200 / 120 / 32 / 500 / 2000 / 5000 / 100 characters | `422` |
| Control characters (NUL, ESC, ...) in strings | rejected (tab, newline, CR allowed) | `422` |
| Ids and versions | within SQLite's integer range (±2^63-1); unknown ids still give `404` | `422` outside the range |
| Counts | at most 10^12 | `422` |
| Criteria threshold | finite (no `NaN`/`Infinity`), at most 10^12 in magnitude | `422` |
| `acknowledge_warnings` | a real JSON boolean (`"yes"` or `1` is not consent) | `422` |
| Page size (`/security-events`) | 1-500 | `422` |

Evidence with nonsense **values** (negative or inconsistent counts, bad dates, empty source) is still accepted and
recorded as `BLOCKED`, exactly as before this milestone: blocking is a decision the audit trail should show, not a
`422` that leaves no record. Only size, type and range limits that protect the server are enforced at the door.

## 7. Request ids and security events

Every response carries `X-Request-ID`. A client may supply one (8-64 characters from `A-Z a-z 0-9 . _ -`); anything
else is replaced. The same id is: in the response header and error body; on every **audit-log** row the request
created (`request_id` field, via the append-only `audit_request` table; rows written before this milestone have `null`);
and on the **security event** for the request. Searching any one finds the others.

### Security events

Every response with status 400 or above is recorded as a security event, **once**, in an append-only table
(database triggers forbid update and delete), except an ordinary `404` on a `GET`/`HEAD` (looking up something that
is not there is not an incident). Read them with `GET /security-events` (`auditor` or `admin`; filter with
`event_type`, page with `before_id`).

| Event type | Recorded for |
|---|---|
| `AUTH_FAILED` | missing, unknown or expired key; no keys configured |
| `ACCESS_DENIED` | wrong role (`FORBIDDEN`), spoofed name (`ACTOR_MISMATCH`), route with no access rule |
| `RATE_LIMITED` | a limit was hit (logged **once per caller per minute**, so a flood cannot also flood the log) |
| `INPUT_REJECTED` | too large, wrong content type, schema/validation failure, malformed request |
| `IDEMPOTENCY_REJECTED` | invalid / missing / reused / in-progress idempotency key |
| `ACTION_REJECTED` | the domain refused: blocked evidence, unacknowledged warnings, wrong confirmation phrase, already decided, stale version, not found on a write |
| `REQUEST_REJECTED` | unknown route, wrong method (for authenticated callers) |
| `SERVER_ERROR` | an unexpected failure (only the exception **class name** is stored) |
| `SUSPICIOUS_INPUT` | a write whose text looks like an override, an extraction attempt, a forged system turn, hidden text or active markup. Recorded on success too; stores field names and categories, **never the text**. See [CONFIDENTIALITY.md](CONFIDENTIALITY.md) |
| `ROUTE_PROBE` | a signed-in key asked for a path that is not a route **and** looks like endpoint discovery (`/admin`, `/.env`, `/debug`, prompts, tools, docs or schema, source maps, path traversal). A mistyped path is an ordinary `404` and is not recorded, but it is counted against the probing allowance |
| `OUTPUT_FILTERED` | the AI's answer was withheld, or a response was cleaned of something shaped like a secret. Stores the kinds and fields, never the text |

Each event stores: time, request id, type, error code, status, method, **route template** (so `/drafts/7/gate` and
`/drafts/8/gate` are one route), raw path (truncated), the key id and role if the caller was authenticated, the client
address, and a small `detail` object (for example the permission that was required, or the field that did not match).

**Never stored:** API keys or any part of one, request bodies, `Idempotency-Key` values, or exception messages.
Recording is best effort: if the event store itself fails, the caller still gets the correct `401`/`403`, and the
failure is logged loudly instead.

Security events live in their own SQLite connection (`HERMES_OPS_DB_PATH`, default: the same file as the domain
database), so this layer can never commit or roll back a half-finished decision transaction.

### Logs

One JSON line per request on the `hermes.access` logger: request id, actor, key id and role, method, route template, status,
error code, latency, client address and a replay flag. No query strings, bodies or credentials; anything shaped like a key or
bearer token is redacted even if it reaches a message by accident; a value with a newline cannot forge a second log line.
The fields, the other events and the metrics are in [OPERATIONS.md](OPERATIONS.md) sections 4 and 5. The audit trail can be
searched across products with `GET /audit/events` (section 6 there).

## 8. Secrets, `.env` and database files never reach git

* `.gitignore` excludes `.env` and `.env.*` (but not `.env.example`), `*.db`, `*.sqlite*` and SQLite `-wal`/`-shm`/`-journal`
  files, private keys and certificates (`*.pem`, `*.key`, `*.p12`, `*.pfx`, `id_rsa*`, `id_ed25519*`, `id_ecdsa*`), `secrets/` and `*api_keys*.json`.
* `python scripts/check_repo_hygiene.py` fails if git **tracks** such a file, or if any tracked file contains an
  Anthropic / Hermes / AWS / GitHub / Slack token shape, a private-key block, or a literal `ANTHROPIC_API_KEY=...`;
  it also fails if `.gitignore` stops ignoring the dangerous names. It prints rule and `file:line` only, never the value.
  It runs as the first step of CI and in the test suite; `git config core.hooksPath scripts/git-hooks` enables it as a
  pre-commit hook.
* `.env.example` documents every setting with **no values**.
* If a secret is ever committed: rotate it first (removing it from git history does not un-leak it), then clean history.

## 9. Deployment checklist

The full guide, with the proxy requirements and an illustrative configuration, is [DEPLOYMENT.md](DEPLOYMENT.md). In short:

1. Put Hermes behind a **TLS-terminating reverse proxy**. Hermes does not speak TLS; a bearer key over plain HTTP can be sniffed.
   Set `HERMES_TRUSTED_PROXIES` to that proxy, `HERMES_REQUIRE_HTTPS=true` and `HERMES_HSTS_SECONDS`, and make sure the app port is reachable only by the proxy.
2. Generate keys with `keytool` (with an expiry), store the key file outside the repo with owner-only permissions, set `HERMES_API_KEYS_FILE`.
3. Leave `HERMES_ENV` unset (production) and `HERMES_AUTH_MODE` unset (enforced). Set `HERMES_REQUIRE_IDEMPOTENCY_KEY=true`.
   **Run `python -m app.operations check-config --env-file <your file>`**: production refuses to start on any error it lists.
4. Run **one worker process** (`python -m app.operations serve`, or `uvicorn app.api:app` with no `--workers`): the in-process
   rate limiter is per process and the decision database has one connection that requests take in turn. Put the database and `HERMES_OPS_DB_PATH`
   on a backed-up volume, **schedule `python -m app.operations backup` and `restore-drill`** (and copy the result off the machine).
5. Give each person their own key and `actor` name. People sign in to the operator console with their own key
   (see [CONSOLE.md](CONSOLE.md)); do not set `HERMES_UI_ALLOW_ENV_KEY=true` on a shared host, because the shared
   `HERMES_API_KEY` would make everyone act as one person.
6. Ship the JSON logs somewhere durable; review `GET /security-events` regularly. Point the load balancer at `/health/ready`,
   the supervisor at `/health/live`, and Prometheus at `/metrics` with its own `auditor` key.
7. Leave `HERMES_STARTUP_CHECKS` at `enforce` and `HERMES_AUTO_MIGRATE` at `true` (the migration is backed up first); never run
   production with `warn`/`off`.
8. Run `python -m pytest` and `python scripts/check_repo_hygiene.py` before every deploy.
9. Have the runbook and incident guide where the on-call person can read them: [RUNBOOK.md](RUNBOOK.md), [INCIDENT_RESPONSE.md](INCIDENT_RESPONSE.md).

## 10. How this is tested

`tests/test_hardening_*.py` and `tests/test_repo_hygiene.py` cover, among others: every role against every route
(and a written specification of the matrix); fail-closed routes; key store, expiry and the `keytool`; production
refusing `auth_mode=disabled`; actor binding on all nine name-carrying endpoints; every error code, its status and its
event type, checked against the tables in these docs; the idempotency store (concurrency, expiry, takeover after a crash) and
every create / approve / reject / review endpoint with a repeated key; the rate limiter with a fake clock and with a
pluggable limiter; body size (declared and chunked), content type, ranges, control characters, `NaN`, nesting; that no
key or digest appears in any event, audit row or response; request-id propagation to audit rows; migration of a database
from before this milestone; and a full production-configured lifecycle (draft, review and AI-proposal) across roles.
`tests/test_ops_*.py` add the operations layer: probes, structured logs (including that no key or body reaches a line), every
metric, the audit query's filters, paging and hostile input, backup and restore (tamper detection, atomicity), fail-closed
start-up, crash recovery, graceful shutdown with a real signal sent to a real server process, and a check that this
documentation names every setting, metric and command.
`tests/test_production_*.py` add the production-readiness layer: every production rule broken one at a time and the
deployment template (`test_production_gate`), secret canaries through every output, the network boundary against simulated
proxies (`test_production_network`), 16-way concurrent approvals on a real file (`test_production_concurrency`), schema
protections, backup, restore and the restore drill (`test_production_database`), AI and storage failures with retry safety
(`test_production_reliability`), and console sessions driven with a fake clock (`test_production_console_session`). The role
matrix in this document is compared with the code by `test_ops_docs`.
`tests/test_blackbox_*.py` add the confidentiality layer ([CONFIDENTIALITY.md](CONFIDENTIALITY.md), section 12): the redaction
library, the injection screen against a corpus of attacks and of legitimate text, the model boundary with a scripted model that
obeys or leaks, tools and routes, the API as a prober, the console and its configuration, and an end-to-end adversarial suite.

## 11. Known limitations

* **The operator console** ([CONSOLE.md](CONSOLE.md)) keeps the signed-in key in the Streamlit server's memory for the
  session (no cookie, no disk, no URL). Sessions end after an idle period and a maximum age (section 12), but there is no
  logout-everywhere and no way to end one person's session from the server; restarting Streamlit signs everyone out. An idle
  tab keeps its key in server memory until its next click (Streamlit only runs code when the browser sends something).
  Hiding a button for a role is a convenience, not a control: the API decides. "Reject needs a reason" is enforced by the console, not the API.
* **Roles are global.** There are no per-product permissions or tenants: any approver may approve any product.
* **No four-eyes rule.** The person who authored a draft may also approve it if their role allows both. Separation is
  by role, not by person.
* **Keys are static bearer tokens.** There is no login, session, SSO/OIDC, MFA or per-key scope below the role. Revocation
  and rotation need a restart. A leaked key works until it expires or is removed and the service restarts.
* **Rate limits are per process.** The client address is the socket peer unless that peer is one of `HERMES_TRUSTED_PROXIES`, in which
  case it is the address the proxy forwarded (section 12). If the proxy is not configured as trusted, every client shares the
  proxy's address and the failed-login bucket is shared too. Per-key limits are unaffected. Use the `RateLimiter` hook or the proxy for fleet-wide limits.
* **One shared domain connection, used in turn.** The decision engine uses a single SQLite connection; requests take it one at a
  time with a bounded wait (`HERMES_DB_BUSY_TIMEOUT_MS`, then `503`). Run one worker, and one process per database file.
  The security-event and idempotency stores are separate connections and do not share this limit.
* **`HTTPS_REQUIRED` cannot catch a proxy that sends no `X-Forwarded-Proto`.** It refuses what a trusted proxy *says* was plain
  HTTP; a missing header is treated as "not stated". Rely on the proxy and the network layout for the real guarantee.
* **Operator commands are recorded in a text file** beside the backups (best effort, not tamper-evident), and read-only
  operator commands are not recorded at all. The OS user in a record is only as trustworthy as the OS accounts.
* **No real proxy, TLS, load balancer, Anthropic call or load test was run** to produce this release; see DEPLOYMENT.md section 9.
* **Idempotency crash window.** If the process dies after a decision is committed but before its response is stored, a
  retry with the same key (after the 60-second lock) re-executes. For approvals the domain guards (`ALREADY_DECIDED`,
  `STALE_VERSION`) turn that into a conflict; for creates it could duplicate.
* **No pagination** on the older list endpoints (`/products`, drafts, reviews, the per-product audit log) and **no retention tooling**
  for security events. The cross-product `GET /audit/events` **is** paginated (keyset cursor) and filtered.
* **Unknown JSON fields are ignored** (not rejected); they are never stored.
* **Behaviour changes for existing clients:** validation errors no longer echo `input`/`ctx`/`url`; `acknowledge_warnings`
  must be a JSON boolean; a duplicate product name is `409` (it used to be an unhandled `500`); `NaN`/`Infinity` thresholds and
  out-of-range ids are `422` (they used to be accepted or crash with `500`).
* The audit gaps noted earlier remain: draft creation, draft evidence and the AI-proposal pipeline steps are not
  written to the audit log (they now do appear in access logs and, when refused, in security events).
* The Anthropic API key is still read from the environment. Treat the host as trusted; this layer protects the API, not the machine it runs on.


## 12. Production readiness (v1.0): what was added, and the decisions behind it

**Fail closed at start.** With `HERMES_ENV=production` (the default) the service refuses to start, and `check-config` exits `3`,
if authentication is not enforced, no usable key exists, the database is in memory or its path was never set, the start-up
checks are not `enforce`, docs are published, any rate limit is `0`, idempotency keys are optional or the log level is `DEBUG`
(the full list, with the warnings, is [OPERATIONS.md section 1a](OPERATIONS.md#1a-the-production-rules)). The gate also guards `uvicorn app.api:app`,
so the start path is not a way round it. Weaker posture that depends on infrastructure Hermes cannot see (HTTPS, HSTS, trusted
proxies) is a warning, so a loopback test deployment still starts.

**No secret in a log, a screen or an error.** Every log line is scrubbed: values of fields named like a password, secret, token,
authorization, cookie, credential, API key or private key (not a bare `key`, so `key_id` stays readable), and anything shaped like an API key, a bearer token, `password=...` or a JSON
`"password": "..."` are replaced before the line is written. `check-config` and `config_loaded` print counts and key ids, never a key
or digest; configuration errors echo a value only after scrubbing and truncating it; provider errors from the AI service are mapped
to a fixed reason and the provider's text is dropped; the console never shows the key it holds.

**Network boundary.**

| Control | Behaviour |
|---|---|
| Security headers | On **every** answer, including `401`, `404`, `413`, `415`, `422`, `503`: `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer`, `Content-Security-Policy: default-src 'none'; frame-ancestors 'none'; base-uri 'none'; form-action 'none'` (not on the dev-only docs pages), `Permissions-Policy`, `Cross-Origin-Resource-Policy: same-origin`, `Cross-Origin-Opener-Policy: same-origin`. |
| HSTS | `Strict-Transport-Security: max-age=N` only when `HERMES_HSTS_SECONDS` > 0; never `includeSubDomains` or `preload` (decisions about a whole domain). |
| Client address | `X-Forwarded-For` and `X-Forwarded-Proto` are believed **only** when the socket peer is in `HERMES_TRUSTED_PROXIES`. The list is read from the **right**, skipping trusted hops, so an address a client prepends is never used; a malformed hop means the peer is used. The address feeds the failed-login throttle and the logs. |
| HTTPS | With `HERMES_REQUIRE_HTTPS=true`, a request a trusted proxy reports as non-HTTPS is refused `403 HTTPS_REQUIRED` and recorded. Health probes are exempt (an orchestrator probes over plain HTTP). |
| CORS | No CORS headers unless `HERMES_CORS_ALLOWED_ORIGINS` lists exact origins (`*`, paths, credentials and non-http(s) are refused at start). A preflight from a listed origin is answered `204` before authentication, restricted to `GET, POST, OPTIONS` and a fixed header list; from an unlisted origin, method or header it is refused `403` and recorded. `Access-Control-Allow-Credentials` is never sent. CORS is a browser rule, not authentication: a listed origin still has to present a key, and an unlisted one is not blocked from calling the API with `curl`. |
| Input | Unchanged: body size, content type, field lengths, ranges, `NaN`, depth, all before the handler runs. |

**Console sessions.** Idle (30 min) and absolute (8 h) limits, checked on every run of every page with a monotonic clock; a missing or
backwards clock reading ends the session; nonsense settings fall back to the defaults, never to "no limit"; the key is dropped at once
on expiry and nothing is sent to the API afterwards. In production the console never offers "continue without a key" and ignores `HERMES_API_KEY`.

**Database.** Concurrent requests take the one connection in turn (a bug found while building this release: sixteen simultaneous
approvals of one proposal could be reported as done several times or not recorded; see `test_production_concurrency`). Start-up compares the
schema with what this build creates and **refuses a database whose append-only triggers were dropped or neutralised**, before it can
be written to, so tampering that leaves the hash chain valid is still caught. A backup of such a database is unverified (exit `3`), is never
pruned and cannot be restored.

**Dependencies.** The AI call is bounded (`HERMES_AI_TIMEOUT_SECONDS` per attempt, `HERMES_AI_MAX_RETRIES`), and its failure, or a
storage failure, is a `503` that says whether to retry, stores nothing, and does not use up an `Idempotency-Key`. Request-level hard
deadlines are **deliberately not implemented**: cancelling a handler mid-write would invite the very duplicate a retry then causes;
each dependency is bounded instead.

**Operator actions.** `backup`, `restore`, `migrate` and `restore-drill` write `started` and `finished` records (user, host, file
names, outcome) to `operator-audit.jsonl` beside the backups ([OPERATIONS.md section 7](OPERATIONS.md#operator-audit-trail)).

**The authentication deployment contract** (what Hermes guarantees, what the deployer must do, what is not provided) is
[DEPLOYMENT.md section 4](DEPLOYMENT.md#4-authentication-the-deployment-contract).

## 13. Confidentiality and prompt-injection defence

A further layer, specified in [CONFIDENTIALITY.md](CONFIDENTIALITY.md): the prompt, hidden logic, credentials and internal detail
must not be extractable through evidence, documents, answers, errors, logs or the console, and text written by people is data,
never an instruction. In short:

* **At the door** (authenticated JSON writes): text shaped like a credential is refused (`422`, field names only); text that looks
  like an override, an extraction attempt or a forged system turn is **stored as written, flagged** (`SUSPICIOUS_INPUT`), never rejected,
  so legitimate business text is never blocked for what it says.
* **Before the model**: instruction-like text is replaced by a placeholder, secrets are redacted, everything else travels in one
  escaped, nonce-delimited block labelled untrusted. The request carries no tools; a code allow-list is empty and enforced.
* **After the model**: an answer that repeats the prompt, holds a secret, a path, SQL or an instruction is withheld whole (the caller
  gets the fixed `503`); markup and hidden characters are removed. The existing guardrails and the human approval still decide.
* **On the way out**: every JSON answer is passed through a secret filter; the model name is not part of proposal answers.
* **Probing**: instruction-like text and requests for paths that are not routes are recorded (`SUSPICIOUS_INPUT`, `ROUTE_PROBE`) and
  spend a per-key allowance, `HERMES_PROBE_LIMIT_PER_MINUTE` (default 8), after which the ordinary `429 RATE_LIMITED` is returned.
* **Default deny includes routes the gate cannot name**: a router included after start-up is refused `403`, not served.

What is **not** promised (the shipped prompt is public; detection is heuristic; roles are global) is listed in
[CONFIDENTIALITY.md section 10](CONFIDENTIALITY.md#10-what-is-guaranteed-and-what-is-not).
