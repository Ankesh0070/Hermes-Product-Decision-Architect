# Production operations and observability

How to configure, run, watch and back up Hermes. Procedures are in [RUNBOOK.md](RUNBOOK.md); what to do when something
is wrong is in [INCIDENT_RESPONSE.md](INCIDENT_RESPONSE.md); access control and the security model are in
[SECURITY.md](SECURITY.md); error codes are in [API_ERRORS.md](API_ERRORS.md). The code lives in `app/operations/`.

Everything below is tested, except where a section says otherwise. The examples for systemd, Kubernetes and Prometheus
are **illustrative**: they were written against these docs, not run against those systems.

## 1. Configuration reference

All settings are environment variables (a `.env` file is read if present; real environment variables win). A malformed or
unsafe value stops the start with a message naming the variable; nothing is silently defaulted past a typo.
`.env.example` lists every variable.

### API and security (see SECURITY.md)

| Variable | Default | Meaning |
|---|---|---|
| `HERMES_ENV` | `production` | `production`, `development` or `test`. Authentication cannot be disabled in `production`. |
| `HERMES_AUTH_MODE` | `enforced` | `enforced` or `disabled` (refused in production). |
| `HERMES_API_KEYS_FILE` | unset | Path to the key file (digests only). Keep it outside the repository. |
| `HERMES_API_KEYS` | unset | The same JSON inline (for a secret manager that injects environment). Set only one of the two. |
| `HERMES_RATE_LIMIT_PER_MINUTE` | `120` | Reads per key per minute; `0` = unlimited. |
| `HERMES_RATE_LIMIT_WRITES_PER_MINUTE` | `30` | `POST`s per key per minute; `0` = unlimited. |
| `HERMES_AUTH_FAIL_LIMIT_PER_MINUTE` | `10` | Failed logins per client address per minute; `0` = off. |
| `HERMES_PROBE_LIMIT_PER_MINUTE` | `8` | Per key per minute: how many requests that look like probing (text that tries to override or extract instructions, or a request for a path that is not a route) are answered before the key is slowed with the ordinary `429 RATE_LIMITED`; `0` = off (probing is still recorded). See CONFIDENTIALITY.md. |
| `HERMES_PROMPT_FILE` | unset | Path to a UTF-8 text file holding the deployment's own system prompt (200 to 20,000 bytes), kept outside the repository. Unset = the prompt shipped in `app/agent.py`. The file is checked at start-up and never echoed. See CONFIDENTIALITY.md. |
| `HERMES_MAX_BODY_BYTES` | `262144` | Largest request body. Minimum 1024. |
| `HERMES_REQUIRE_IDEMPOTENCY_KEY` | `false` | `true` makes `Idempotency-Key` mandatory on every `POST`. |
| `HERMES_IDEMPOTENCY_TTL_SECONDS` | `86400` | How long an answer is kept for replay. |
| `HERMES_IDEMPOTENCY_LOCK_SECONDS` | `60` | How long an unfinished request holds its key. |
| `HERMES_ENABLE_DOCS` | off when auth is enforced | `true` serves `/docs`, `/redoc`, `/openapi.json`. |
| `HERMES_OPS_DB_PATH` | `HERMES_DB_PATH` | Security events and idempotency keys (own connection). Same file by default. |
| `HERMES_TRUSTED_PROXIES` | unset | Comma-separated IP addresses or CIDR networks of the reverse proxies in front of the API. Only a request that arrives FROM one of them has its `X-Forwarded-For` / `X-Forwarded-Proto` believed (DEPLOYMENT.md). |
| `HERMES_REQUIRE_HTTPS` | `false` | `true` refuses (403 `HTTPS_REQUIRED`) a request a trusted proxy says arrived over plain `http`. |
| `HERMES_HSTS_SECONDS` | `0` | `1` to `63072000` sends `Strict-Transport-Security` with that max-age; `0` = not sent. |
| `HERMES_CORS_ALLOWED_ORIGINS` | unset | Comma-separated browser origins (`https://hermes.example.com`) allowed to call the API. Unset = no CORS headers at all. A wildcard is refused. |

### Operations (this document)

| Variable | Default | Allowed | Meaning |
|---|---|---|---|
| `HERMES_DB_PATH` | `hermes.db` | a file path | The decision database. Use an absolute path on a backed-up volume. |
| `HERMES_LOG_FORMAT` | `json` | `json`, `text` | `json` = one object per line (ship this). `text` = readable, for a developer's terminal. |
| `HERMES_LOG_LEVEL` | `INFO` | `DEBUG` `INFO` `WARNING` `ERROR` `CRITICAL` | `DEBUG` also logs every successful health probe. |
| `HERMES_STARTUP_CHECKS` | `enforce` | `enforce`, `warn`, `off` | What a failed integrity or hash-chain check does at start-up (section 8). |
| `HERMES_AUTO_MIGRATE` | `true` | `true`, `false` | `false`: a database that needs migrating stops the start until you run `migrate` yourself. |
| `HERMES_SHUTDOWN_GRACE_SECONDS` | `20` | 0 to 300 | How long to wait for running requests when stopping (section 9). |
| `HERMES_BACKUP_DIR` | `backups` | a directory | Where the pre-migration backup, crash images and the CLI's default backups go. |
| `HERMES_DB_BUSY_TIMEOUT_MS` | `5000` | 100 to 60000 | The longest a request waits for the database (another request, or a lock a backup holds) before it answers `503`. |
| `HERMES_AI_TIMEOUT_SECONDS` | `60` | 1 to 600 | The longest one attempt of the Claude call may take. |
| `HERMES_AI_MAX_RETRIES` | `2` | 0 to 5 | Automatic retries of a failed Claude call (connection error, 429, 5xx). The proposal endpoint answers `503 UPSTREAM_UNAVAILABLE` when they run out. |

### Application (not operational, listed so nothing is undocumented)

| Variable | Default | Meaning |
|---|---|---|
| `HERMES_MODEL` | `claude-opus-5-5` | The Claude model used for proposals. |
| `HERMES_MIN_N` | `100` | Minimum denominator per arm for a firm verdict. |
| `HERMES_API_URL` | `http://127.0.0.1:8000` | Where the operator console finds the API. |
| `HERMES_API_KEY` | unset | A key for the console. **Ignored** unless `HERMES_UI_ALLOW_ENV_KEY` is `true`: people sign in with their own key (CONSOLE.md). |
| `HERMES_UI_ALLOW_ENV_KEY` | `false` | `true` lets the console sign in with `HERMES_API_KEY` without a form. Single-user development only: everyone who can open the page would act as that one person. Refused when `HERMES_ENV=production`. |
| `HERMES_UI_SESSION_IDLE_MINUTES` | `30` | A console session that has been idle this long is signed out (`1` to `1440`). |
| `HERMES_UI_SESSION_MAX_HOURS` | `8` | The longest a console session lives, active or not; then the person signs in again (`1` to `168`). |

`ANTHROPIC_API_KEY` is read from the environment too. Treat the host as trusted: Hermes protects the API, not the machine.

### A production profile

A complete, commented, secret-free profile is [`deploy/production.env.example`](../deploy/production.env.example). Copy it
outside the repository, change the paths, and judge it with `python -m app.operations check-config --env-file <file>`. The
minimum, if you would rather write your own:

```text
HERMES_API_KEYS_FILE=/etc/hermes/api_keys.json
HERMES_DB_PATH=/var/lib/hermes/hermes.db
HERMES_BACKUP_DIR=/var/lib/hermes/backups
HERMES_REQUIRE_IDEMPOTENCY_KEY=true
HERMES_TRUSTED_PROXIES=127.0.0.1
HERMES_REQUIRE_HTTPS=true
HERMES_HSTS_SECONDS=86400
```

Leave `HERMES_ENV`, `HERMES_AUTH_MODE`, `HERMES_STARTUP_CHECKS` and `HERMES_AUTO_MIGRATE` unset: their defaults are the safe ones.

### 1a. The production rules

`check-config` judges a configuration as a production deployment, and `serve` / `uvicorn app.api:app` apply the same judgement
when `HERMES_ENV=production` (the default). An **error** stops the start (exit `3` from `check-config`, a refusal from `serve`
that lists every error at once); a **warning** is printed and logged (`production_check`) but allows the start. Any other
`HERMES_ENV` gets one warning and no further judgement. Values, paths and key material are never printed; a key file is
reported by counts and key ids only.

| Severity | Variable | The rule |
|---|---|---|
| error | `HERMES_API_KEYS_FILE` | Keys are required: none configured, the file is missing, unreadable or malformed, or **every** key has expired. (The same applies to the inline `HERMES_API_KEYS`.) |
| error | `HERMES_DB_PATH` | Must be a real file: not `:memory:`, **explicitly set** (the default `hermes.db` is relative to wherever the process happens to start), and in a directory the service can write. |
| error | `HERMES_OPS_DB_PATH` | Must not be `:memory:` (security events and idempotency keys would vanish on restart). Unset means the same file as the database. |
| error | `HERMES_BACKUP_DIR` | If set, it must be creatable and writable. |
| error | `HERMES_STARTUP_CHECKS` | Must be `enforce`: `warn` and `off` would start on a corrupt database or a broken hash chain. |
| error | `HERMES_ENABLE_DOCS` | Must be off: the API schema is not for strangers. |
| error | `HERMES_RATE_LIMIT_PER_MINUTE` | Must not be `0` (unlimited). |
| error | `HERMES_RATE_LIMIT_WRITES_PER_MINUTE` | Must not be `0`. |
| error | `HERMES_AUTH_FAIL_LIMIT_PER_MINUTE` | Must not be `0`: that switches off the failed-login throttle. |
| error | `HERMES_PROBE_LIMIT_PER_MINUTE` | Must not be `0`: that switches off the throttle on repeated extraction, injection and endpoint-discovery attempts. |
| error | `HERMES_REQUIRE_IDEMPOTENCY_KEY` | Must be on, or a client retrying a timed-out `POST` could record an approval twice. |
| error | `HERMES_LOG_LEVEL` | Must not be `DEBUG` (libraries log request detail at that level). |
| error | `HERMES_AUTH_MODE` | Must be `enforced`. (Refused even earlier, while the settings are read.) |
| warning | `HERMES_API_KEYS_FILE` | No live `approver` or `admin` key (nobody could decide); a key that never expires; expired keys left in the file; on POSIX, a file readable by group or others. |
| warning | `HERMES_DB_PATH` | A relative path. |
| warning | `HERMES_BACKUP_DIR` | Not set: backups go to `./backups`, probably the same disk as the database. |
| warning | `HERMES_LOG_FORMAT` | Not `json`. |
| warning | `HERMES_MAX_BODY_BYTES` | Above 1 MiB: no endpoint needs it. |
| warning | `HERMES_REQUIRE_HTTPS` | Off: a trusted proxy forwarding plain HTTP would be served. |
| warning | `HERMES_HSTS_SECONDS` | `0`: no `Strict-Transport-Security` header. |
| warning | `HERMES_TRUSTED_PROXIES` | Empty: behind a proxy every request appears to come from the proxy, and the login throttle would lock everyone out together. |
| warning | `HERMES_CORS_ALLOWED_ORIGINS` | A cleartext `http://` origin (other than localhost). |
| warning | `ANTHROPIC_API_KEY` | Not set: proposals answer `503 UPSTREAM_UNAVAILABLE`; everything else works. |
| warning | `HERMES_*` | A `HERMES_` variable Hermes does not read: almost always a typo, and a typo in a safety setting silently leaves the default. |
| warning | `HERMES_ENV` | Not `production`: none of the above was applied. |

Three of these are **warnings, not errors, on purpose**: HTTPS refusal, HSTS and trusted proxies depend on a proxy Hermes
cannot see, so refusing to start would make a correct plain-loopback test deployment impossible. A real deployment sets all three.

## 2. Running the server

Check the configuration first. This is the same check `serve` runs, and it never prints a secret:

```powershell
python -m app.operations check-config                              # judge the environment as it is
python -m app.operations check-config --env-file /etc/hermes/hermes.env   # or a file, before deploying it
python -m app.operations check-config --env-file hermes.env --no-filesystem   # in CI: skip checks that need the target disk
```

Exit `0` = no errors (read the warnings), `3` = at least one error. With `HERMES_ENV=production`, `serve` (and `uvicorn app.api:app`) refuse to start on any error; section 1a lists every rule.

```powershell
python -m app.operations serve                       # 127.0.0.1:8000
python -m app.operations serve --host 0.0.0.0 --port 8000
```

`serve` is `uvicorn app.api:app` with the settings production needs: JSON logs, uvicorn's own access log off (Hermes
writes a richer one), the lifespan on (start-up checks must run), no `Server:` banner, and a graceful-shutdown timeout
that follows `HERMES_SHUTDOWN_GRACE_SECONDS`. It listens on loopback unless you pass `--host`: put a TLS-terminating
reverse proxy in front (Hermes does not speak TLS). Plain `uvicorn app.api:app` also works; it just uses uvicorn's defaults.

**Run exactly one worker process.** The decision database uses one shared connection and the rate limiter is in memory.
Do not use `--workers`. Metrics are per process for the same reason.

If the start-up checks fail, **no port is opened and the process exits non-zero** with the reason in its output. That is
the point: a supervisor sees a crash loop, not a service quietly serving from a database it should not trust.

An illustrative systemd unit:

```ini
[Service]
User=hermes
EnvironmentFile=/etc/hermes/hermes.env
WorkingDirectory=/opt/hermes
ExecStart=/opt/hermes/.venv/bin/python -m app.operations serve --host 127.0.0.1 --port 8000
Restart=on-failure
RestartSec=5
TimeoutStopSec=40            # must exceed HERMES_SHUTDOWN_GRACE_SECONDS (20) plus a margin
KillSignal=SIGTERM
```

## 3. Health probes

| Endpoint | Auth | Question it answers | Healthy | Unhealthy |
|---|---|---|---|---|
| `GET /health/live` | none | Is the process up? | `200 {"status": "alive"}` | no answer |
| `GET /health/ready` | none | Should traffic be sent here? | `200 {"status": "ready", "checks": {...}}` | `503` with the failing checks |
| `GET /health` | none | (older) always `{"ok": true}` | | |

**Liveness checks nothing else on purpose.** A supervisor that restarts on liveness must not restart a healthy process
because the database was busy: the restart would become the outage. It stays `200` while the server is draining.

**Readiness** is `200` only when all of these pass; otherwise `503` and the body says which one:

| Check | Fails when |
|---|---|
| `startup` | the start-up checks have not completed |
| `lifecycle` | the server is starting, draining or stopped |
| `database` | the decision database file cannot be read, or its schema is not the version this code expects |
| `ops_store` | the security-event / idempotency store cannot be read |
| `auth` | authentication is enforced and no key is loaded |

Both probes are public, so the body is thin: a status word and `ok`/`fail` per check. **No paths, versions or exception
text are ever returned**; the reason goes to the log (`readiness_changed`, once per change, not once per probe). If the
server was started with `HERMES_STARTUP_CHECKS=warn` over a failing database, `/health/ready` still answers `200` but
adds `"integrity": "degraded"`: alert on that. The disk checks are cached for one second so a probe cannot be used to
hammer the database. A failing probe is **not** a security event and is not counted as an error in the metrics.

```yaml
# illustrative Kubernetes probes
livenessProbe:  { httpGet: { path: /health/live,  port: 8000 }, periodSeconds: 10, failureThreshold: 3 }
readinessProbe: { httpGet: { path: /health/ready, port: 8000 }, periodSeconds: 5,  failureThreshold: 2 }
terminationGracePeriodSeconds: 40
```

## 4. Logs

JSON, one object per line, on standard output (`HERMES_LOG_FORMAT=json`). Every line has `ts` (UTC, ISO-8601), `level`,
`logger` and `message`; structured records add `event` and their own fields. A field can add to a record but can never
overwrite those keys, and a value containing a newline or control character stays on its own line (it is escaped), so
input cannot forge a log line.

### The access log: one line per request (logger `hermes.access`, event `http_request`)

| Field | Meaning |
|---|---|
| `request_id` | The id in the `X-Request-ID` header, on the audit rows the request wrote, and on its security event. Search any one to find the others. |
| `actor` | The authenticated person's name (the key's `actor`), or `null` if the request was not authenticated. |
| `principal`, `role` | The key id and role. |
| `method`, `route` | The route **template** (`/drafts/{draft_id}/approve`), never the URL. Unknown paths are `(unmatched)`; requests refused while shutting down are `(draining)`. |
| `status_code`, `error_code` | The HTTP status and the stable code from API_ERRORS.md. |
| `latency_ms` | Time from the first byte received to the response sent. |
| `client_ip` | The caller's address: the socket peer, or, when the peer is one of `HERMES_TRUSTED_PROXIES`, the client address the proxy forwarded (`X-Forwarded-For`, read from the right; DEPLOYMENT.md). |
| `idempotent_replay` | `true` only when the answer came from the idempotency store. |

Levels: `5xx` is `ERROR` (a refusal while shutting down is `WARNING`: nobody should be paged for an expected 503), health
probes are `DEBUG` when healthy and `WARNING` when not, everything else `INFO`.

### Other events

| `event` | Level | Meaning |
|---|---|---|
| `config_loaded` | INFO | The settings in force at start-up, as one `config` object. Secrets are masked: inline key JSON is replaced, key files appear as a path. |
| `production_check` | WARNING/ERROR | One per finding of `check-config` for a production start (`variable`, `severity`). An `ERROR` stops the start; a `WARNING` is a weaker posture to read. |
| `startup_complete` | INFO | Start-up checks passed: `schema_version`, `db_state` (`fresh` = new file, `current` = already this version, `migrated` = upgraded just now), `integrity`, `pre_migration_backup` (path or null). |
| `drain_started` | WARNING | A stop signal arrived. Writes are refused from now on. |
| `shutdown_complete` | INFO | Stopped cleanly; the databases are closed. |
| `shutdown_grace_expired` | WARNING | Requests were still running when `HERMES_SHUTDOWN_GRACE_SECONDS` ran out. |
| `readiness_changed` | INFO/WARNING | The readiness status changed, with the failing checks. |
| `pre_migration_backup` | INFO | A backup was written before migrating. |
| `journal_recovered` | WARNING | The service restarted after a crash and SQLite rolled back a half-written transaction. The crash image was kept. |
| `crash_image_not_saved` | WARNING | As above, but the crash image could not be copied (recovery still happened). |
| `startup_integrity_degraded` | ERROR | Started with `HERMES_STARTUP_CHECKS=warn` over a database that fails its checks. |

### What is never logged

Request bodies, query strings, the `Idempotency-Key`, the `Authorization` header, and exception **messages** (only the class
name). Anything that looks like a Hermes key (`hpk_...`), a bearer token or an Anthropic key (`sk-ant-...`) is replaced by
`[REDACTED]` even if it turns up in a message by accident.

```powershell
# every request one person made, with timing
python -m app.operations serve | jq 'select(.event=="http_request" and .actor=="Alice Sharma") | {ts, route, status_code, latency_ms}'
# everything one request did, across logs (the same id is on the audit rows: GET /audit/events?request_id=...)
jq 'select(.request_id=="req_...")' hermes.log
```

Rotate and ship the output with your platform (journald, a log agent, the container runtime). Hermes does not write log files.

## 5. Metrics

`GET /metrics` returns Prometheus text (or JSON with `?format=json`). It needs the `metrics:read` permission, held by
`auditor` and `admin` (see the limitation below). It is `Cache-Control: no-store`. The operator console's Operations page
([CONSOLE.md](CONSOLE.md)) reads the JSON form for a human summary and `GET /operations/backups` (same permission) for backup names,
times and the verification result recorded when each backup was taken; neither exposes server paths.

| Metric | Type | Labels | Counts |
|---|---|---|---|
| `hermes_http_requests_total` | counter | `method`, `route`, `status` | Requests answered (**request count**). |
| `hermes_http_request_duration_seconds` | histogram | `method`, `route` | Latency in seconds, buckets from 5 ms to 10 s (**latency**). |
| `hermes_http_errors_total` | counter | `error_code`, `status` | Responses with status 400 or above (**error count**). Health probes are excluded. |
| `hermes_http_requests_in_flight` | gauge | | Requests being served now. |
| `hermes_decisions_total` | counter | `kind`, `outcome` | `kind` = `draft`/`review`/`proposal`; `outcome` = `approved`, `rejected`, or `refused` by a business rule (**approval/rejection counts**). A replay is not counted twice. |
| `hermes_evidence_validation_total` | counter | `source`, `status` | `source` = `draft_evidence`/`review`; `status` = `VALID`/`WARNING`/`BLOCKED` (**validation status counts**). |
| `hermes_rate_limit_events_total` | counter | `scope` | Every request a rate limit refused (**rate-limit events**), even those the security-event table deduplicates. `scope` is `read`, `write`, `auth_failures` (failed logins) or `probing` (repeated extraction, injection or endpoint-discovery attempts). |
| `hermes_security_events_total` | counter | `event_type` | Denied, invalid or failed requests, by type. |
| `hermes_idempotent_replays_total` | counter | | Requests answered from the idempotency store. |
| `hermes_process_uptime_seconds` | gauge | | Seconds since this process started. |
| `hermes_build_info` | gauge | `version`, `schema_version` | Always 1; the labels carry the values. |
| `hermes_metrics_dropped_series_total` | counter | | Label combinations refused because a metric hit its 1000-series cap. Should always be 0. |

Cardinality is bounded by design: `route` is the template, `(unmatched)` or `(draining)`, never a URL; unusual HTTP
methods are `OTHER`; no label ever holds a person, a key, a product or an id. Illustrative scrape config and alerts:

```yaml
scrape_configs:
  - job_name: hermes
    metrics_path: /metrics
    authorization: { credentials_file: /etc/prometheus/auditor_key }   # an auditor key (see the limitation below)
    static_configs: [{ targets: ["hermes.internal:8000"] }]
# 5xx rate:      sum(rate(hermes_http_errors_total{status=~"5.."}[5m])) > 0
# latency p95:   histogram_quantile(0.95, sum by (le) (rate(hermes_http_request_duration_seconds_bucket[5m]))) > 1
# brute force:   sum(rate(hermes_security_events_total{event_type="AUTH_FAILED"}[5m])) > 1
# refusals:      sum(increase(hermes_decisions_total{outcome="refused"}[1h])) > 10
```

**Limitations.** Metrics live in the process and **reset when it restarts** (use `rate()`/`increase()`, which handle
resets). There is no dedicated read-only monitoring role: whoever scrapes needs an `auditor` key, which can also read the
audit log and security events. Give the scraper its own key so it can be revoked on its own.

## 6. Audit-log query API

`GET /audit/events` reads the audit log across products. Permission `audit:read` (`auditor`, `admin`). Read-only; every
filter is a bound SQL parameter, never part of the statement.

| Parameter | Type | Meaning |
|---|---|---|
| `product_id`, `entity_id` | integer | Exact match. |
| `event_type` | one of the audit event names (e.g. `VERSION_CREATED`, `DRAFT_APPROVED`) | Exact match. |
| `actor` | text (1-120, no control characters) | Exact match (not a substring). |
| `entity_type` | `decision_version`, `draft`, `proposal` or `review` | Exact match. |
| `request_id` | 8-64 characters `A-Za-z0-9._-` | Everything one API call wrote. |
| `since`, `until` | ISO-8601 date or time | Inclusive, second resolution. No offset = UTC; an offset is converted to UTC. `since` after `until` is refused. |
| `limit` | 1-200, default 50 | Page size. |
| `order` | `desc` (default) or `asc` | Newest or oldest first. |
| `cursor` | integer | The `next_cursor` of the previous page. |

The response has `events`, `count`, `order`, `limit`, `has_more`, `next_cursor` and the `filters` that were applied.
Paging is by the last id seen (not an offset), so events appended while you page cannot repeat or skip an item.

```powershell
curl.exe -H "Authorization: Bearer $KEY" "http://127.0.0.1:8000/audit/events?actor=Alice%20Sharma&since=2026-12-01&limit=50"
curl.exe -H "Authorization: Bearer $KEY" "http://127.0.0.1:8000/audit/events?product_id=7&order=asc&limit=200&cursor=412"
```

A malformed value is `422 VALIDATION_ERROR` (and a security event); the value you sent is never echoed back. Filters on
`event_type`, `actor`, `product_id`, `entity_*` and `request_id` use an index. A `since`/`until` window **on its own**
scans the table in id order: combine it with another filter for a large audit log.

## 7. Backup and restore

All commands print **one JSON document** on standard output. Exit codes: `0` ok, `1` the operation failed (the error is
JSON on standard error), `2` bad usage, `3` it ran but found a problem (an unverified backup, a failed check).

| Command | What it does |
|---|---|
| `python -m app.operations backup [--db F] [--out DIR] [--keep N]` | A consistent snapshot, **safe while the service runs** (SQLite's online backup API, not a file copy). Writes `hermes-<UTC>.db` and `hermes-<UTC>.db.manifest.json`. |
| `... list-backups [--out DIR]` | The backups, newest first, and whether each is verified. |
| `... verify-backup FILE` | Re-checks a backup against its manifest: size, SHA-256, full `integrity_check`, every hash chain, row counts, schema version. |
| `... restore FILE [--db F] [--force]` | Puts a verified backup in place. **Stop the service first.** |
| `... check [--db F] [--full]` | Read-only health check of a database file. Never creates, migrates or repairs anything. |
| `... migrate [--db F] [--out DIR]` | Brings an older database up to this version, backing it up first. |
| `python -m app.operations restore-drill [--out DIR] [--backup FILE] [--max-age-hours H]` | **Proves a restore works before you need one.** Restores the newest verified backup (or `--backup`) into a scratch directory, runs the real start-up checks on it (`enforce`, migrating if the backup is older), runs a full integrity + hash-chain + schema-shape check, reports the counts, and deletes the scratch copy. The live database and the backups are only read. Exit `3` if anything fails, if there is no verified backup, or if the newest one is older than `--max-age-hours` (default 26; `0` turns the age check off). Run it from cron/CI after the backup job and alert on non-zero. |

Rules the tooling enforces:

* **A backup is never trusted because it exists.** The manifest records the SHA-256, size, schema version, row counts and the
  results of the integrity and hash-chain checks. Restore re-verifies all of it first.
* **A backup of a damaged database is still kept** (it is evidence) but is marked unverified, exits `3`, is **never pruned**
  by `--keep` and **can never be restored** by this tool. A run of bad backups cannot push out the last good one.
* **Restore never deletes.** The database it replaces is renamed aside (`hermes.pre-restore-<UTC>.db`, with its
  `-wal`/`-shm`/`-journal` files), so a restore can itself be undone. It refuses an existing target without `--force`, refuses a
  backup from a **newer** schema, copies and verifies a staged file before swapping it in, and puts the old file back if the swap fails.
* Backups are written owner-only (`0600`) where the OS has modes, and the manifest holds the source file's base name, never its path.
* A backup contains **every decision and the whole audit trail**: store it like the database itself, and copy it **off the
  machine**. `--keep N` only prunes local copies; Hermes does not ship backups anywhere.

Schedule it (section 6 of the RUNBOOK) and **practise a restore**: a backup you have never restored is a hope.

A backup of a database that **lost its append-only protections** (section 8) is marked unverified like one with a broken
hash chain: `backup` exits `3`, the manifest lists the finding, `--keep` never prunes it, `restore` refuses it. So the hourly
backup job's alert is also the earliest signal that someone has been inside the file.

### Operator audit trail

`backup`, `restore`, `migrate` and `restore-drill` are the commands that copy, replace or expose the whole database, so each
appends two lines, `started` and `finished`, to **`operator-audit.jsonl` in the backup directory** (for `restore` and
`restore-drill --backup F`: the directory of that backup file). It lives beside the backups on purpose: a restore replaces the
database, and a record kept inside it would go with it.

```json
{"at": "2026-12-21T09:14:02+00:00", "command": "restore", "record": "operator_action", "phase": "finished", "outcome": "ok",
 "exit_code": 0, "user": "hermes-ops", "host": "app-1", "pid": 4121, "database": "hermes.db", "backup": "hermes-20261221T081500Z.db",
 "force": true, "previous_database_saved_as": "hermes.pre-restore-20261221T091401Z.db"}
```

`outcome` is `ok` (exit 0), `problem` (exit 3: it ran and found something) or `failed` (exit 1, with `error`). A `started` line
with no `finished` line means the process was killed part-way: look at that restore first. `user` is the operating-system
account that ran the command, which is only as good as your OS accounts (do not share the service account for interactive
work). Records hold file **names**, never paths, keys or data.

What this is and is not: an append-only text file written best-effort, owner-only where the OS has modes. A failure to write
it is reported on stderr (`{"warning": ...}`) and never changes the exit code, because the operation has already happened.
It is **not tamper-evident**: anyone who can write the backup directory can edit it. Copy the directory off the machine with
the backups (section 7 of the RUNBOOK), and treat a gap or an edit as an incident. Read-only commands (`check`, `list-backups`,
`verify-backup`, `check-config`) are not recorded; the API's own actions are recorded by the audit log and the security events
(sections 4 and 6).

## 8. Start-up checks and migrations (fail closed)

Before the first request is accepted, start-up checks the database. Anything that fails **stops the start**: no port is opened,
the process exits non-zero and the output says what to do.

| Situation | Outcome |
|---|---|
| The file is not a SQLite database, or its directory is missing or not writable | Refused |
| The schema is **newer** than this build | Refused (an old build must never write into a schema it does not know). `db.connect()` refuses too, so no code path can. |
| A previous migration was interrupted (`audit_log_old` / `audit_log_new` still present) | Refused |
| The schema is older and `HERMES_AUTO_MIGRATE=false` | Refused: run `python -m app.operations migrate` deliberately |
| The schema is older and the **safety backup cannot be written** | Refused. It never migrates without a way back. |
| The migration fails, or does not end at the expected version | Refused, with the path of the pre-migration backup |
| SQLite reports corruption, a decision hash chain no longer verifies, **or the schema is not the one this build expects** (a table or column missing, or one of the append-only protections dropped or neutered) | `enforce` (default): refused. `warn`: starts, logs `startup_integrity_degraded`, `/health/ready` adds `"integrity": "degraded"`. `off`: these two checks are skipped. |

**Why the schema shape is checked.** The hash chain only notices an edit *after* it was made. What stops an edit is the set of
triggers that make decisions, evidence, proposals, drafts, reviews and the audit log append-only. A file whose triggers were
dropped (and later re-created by an ordinary open, hiding the gap) is refused at start-up, by name, before it is written to.
The check runs only on a file already stamped with this build's schema version (an older file is migrated, which is what adds
what it lacks), ignores extra tables and triggers an operator added, and judges a trigger by its name and by still containing a
`RAISE`, not by its exact text. A backup whose copy fails it is reported by `verify-backup` as `schema: ...` and cannot be restored.

**A refusal never modifies the database file**: the integrity check reads it read-only, before anything (a migration, a
re-created trigger) can change it, so the file is exactly as an investigator needs it.

`HERMES_STARTUP_CHECKS=off` skips only the integrity and hash-chain checks; the wrong-schema, interrupted-migration and
unreadable-file refusals always apply. Use `warn` only to get an investigation environment up, never as a production setting.

**Schema versions** are stamped in SQLite's `user_version`. Migrations are additive and idempotent (new tables, new
indexes); nothing a version already wrote is ever rewritten. A database from before versioning (`user_version` 0) is
backed up, migrated and stamped on its first start. **Rolling back the code after a migration means restoring the
pre-migration backup**: a build with this guard refuses a newer schema, deliberately. (The release before the guard existed
has no such check and opens a migrated file silently: restore the backup anyway; see RUNBOOK section 5.)

**After a crash.** A power cut in the middle of a write leaves a rollback journal (`hermes.db-journal`). SQLite undoes the
half-written transaction the next time the file is opened read-write, but a read-only open cannot, and fails. So start-up
first copies the database and its journal to `<HERMES_BACKUP_DIR>/crash-image-<UTC>/`, then lets SQLite recover, and logs
`journal_recovered`. Committed data is never lost by this; only the transaction that had not committed. The read-only tools
(`check`, `backup`) refuse such a file with an explanation and change nothing: start the service once, then run them.

## 9. Graceful shutdown

```
STARTING -> READY -> DRAINING -> STOPPED
```

When `SIGTERM` or `SIGINT` arrives (or the server is otherwise asked to stop):

1. The server flips to **draining** immediately: `/health/ready` answers `503 {"status": "draining"}` so the load balancer
   stops sending traffic, while `/health/live` stays `200` (the process is healthy, it is leaving).
2. **New writes are refused** (`POST`, `PUT`, `PATCH`, `DELETE`) with `503 SERVICE_UNAVAILABLE`, `Retry-After: 5` and
   `Connection: close`: a write started now might be cut off half way. This is checked before authentication, so it reveals
   nothing. Reads are still served. A refusal is expected behaviour: it is not a security event and is logged at `WARNING`.
   A retry is safe if the client sent an `Idempotency-Key`.
3. **Requests already running finish.** The server waits up to `HERMES_SHUTDOWN_GRACE_SECONDS` for the in-flight count to
   reach zero; if it does not, it logs `shutdown_grace_expired` and carries on.
4. The databases are closed, signal handlers restored, `shutdown_complete` logged.

**Judge a stop by the log, not the exit status.** After a clean shutdown uvicorn re-raises the signal it was stopped with, so the
process ends *by that signal*: status 143 (or -15) after `SIGTERM` on Linux, and `3` after `CTRL_BREAK` on Windows (seen in the
rehearsal, with `drain_started` and `shutdown_complete` in the log). systemd, Docker and Kubernetes treat a `SIGTERM` stop as a
normal stop. The proof that nothing was cut off is `shutdown_complete` without `shutdown_grace_expired`.

Set your supervisor's kill timeout **above** the grace period (`TimeoutStopSec`, `terminationGracePeriodSeconds`), or it
will kill the process in the middle of the wait. The same sequence runs on Windows (verified with `CTRL_BREAK`); a plain
`taskkill /F` or `kill -9` gives the server no chance to drain, and a write in progress is then rolled back by SQLite on the next start.

## 10. Known limitations

* **The probing allowance is per process,** like the other limits and the metrics. See [CONFIDENTIALITY.md section 10](CONFIDENTIALITY.md#10-what-is-guaranteed-and-what-is-not)
  for what the confidentiality layer does and does not promise.
* **Metrics are per process and reset on restart.** No multi-process aggregation; Hermes must run as one process anyway.
* **No dedicated monitoring role.** A Prometheus key must be an `auditor` key, which can also read the audit log.
* **One worker, one shared decision connection: there is no connection pool.** SQLite allows one writer, and Hermes keeps one
  connection that requests take **in turn** (a lease, with a bounded wait: `HERMES_DB_BUSY_TIMEOUT_MS`, then `503
  SERVICE_UNAVAILABLE`). That is what makes concurrent approvals safe (before this release, sixteen simultaneous approvals of
  one proposal could be reported as done more than once or not recorded); it also means database work is serial, and the
  lease is handed back while a request waits for the AI service. Do not run more than one worker process, and do not
  point two Hermes processes at one database file.
* **Logs go to standard output and a stalled reader stalls the server.** A process writing to a pipe nobody reads blocks once
  the pipe is full (about 4 KB on Windows, 64 KB on Linux). journald, Docker and a service manager read it; a bare shell pipe
  into a program that stops does not. Make sure something always drains it.
* **Backup holds a read lock while it copies.** Fine for the sizes Hermes handles; for a very large database schedule it off-peak.
* **Restore needs the service stopped.** On Windows an open database makes the swap fail ("stop the service first"); on
  POSIX a running process would keep the old file, so stopping first is mandatory there too. Not automated.
* **Hermes does not move backups off the machine, rotate logs or ship metrics.** Use your platform for those.
* **Readiness is cached for one second.** A failure can take up to a second to show.
* **The schema check is by name and by `RAISE`, not by exact text.** Start-up refuses a database whose append-only triggers
  are missing or no longer raise (section 8), but a trigger replaced by one that still raises on a *narrower* condition passes.
  The hash chain is what proves the data itself was not rewritten. The check does not run on a file from an older schema
  (it is migrated first).
* **Not tested here:** behaviour under load, multi-process deployment, a real Prometheus or Kubernetes, and `SIGTERM` on
  Windows (the console `CTRL_BREAK` path is tested there; the `SIGTERM` path runs in CI on Linux).
* The limitations in SECURITY.md section 11 (global roles, per-process rate limits, no TLS, ...) still apply.
