# Production deployment guide

How to run Hermes v1.0 so that what the code enforces and what your infrastructure provides add up to a safe system. It
states plainly **what Hermes does itself**, **what it assumes you provide**, and **what nobody has verified yet**.

Companion documents: [SECURITY.md](SECURITY.md) (the model and its limits), [OPERATIONS.md](OPERATIONS.md) (every setting, log,
metric and command), [RUNBOOK.md](RUNBOOK.md) (step by step procedures), [INCIDENT_RESPONSE.md](INCIDENT_RESPONSE.md).
A ready-to-edit configuration is in [`deploy/production.env.example`](../deploy/production.env.example).

## 1. The shape of a deployment

```
 browser / client ──HTTPS──▶ reverse proxy (TLS, timeouts, size limit) ──HTTP, loopback──▶ Hermes API  (one process)
                                       │                                                       │
                                       └────────HTTP, loopback────▶ operator console           └──▶ SQLite file (one volume)
                                                                    (Streamlit, one process)        └──▶ Anthropic API (outbound)
```

* **One host, one Hermes process.** SQLite has one writer. Hermes keeps one connection and serialises requests on it
  (there is no connection pool, and more workers or a second process on the same file would make that unsafe). Scale
  *up*, not out. See [OPERATIONS.md section 10](OPERATIONS.md#10-known-limitations).
* **Hermes never terminates TLS.** A reverse proxy does. Hermes listens on loopback unless you pass `--host`.
* **The database is one file on a local, backed-up volume.** Not a network share: SQLite's file locking is unreliable
  there, and a restore that swaps files assumes a local filesystem.
* **Outbound access** to the Anthropic API is needed only for `POST /analyses/{id}/propose`. Everything else works without it.

## 2. What Hermes enforces, and what it assumes you provide

| Concern | Hermes itself | You provide |
|---|---|---|
| Authentication | Every route except the health probes needs a valid bearer key; keys are stored as digests, can expire, and carry one actor name; default-deny route table; brute-force throttle | Issuing, delivering, rotating and revoking keys; a secret manager; one key per person |
| Authorisation | Five roles checked on the server for every route, before the body is read | Deciding who gets which role |
| Transport security | Refuses a request a **trusted proxy** says was plain HTTP (`HERMES_REQUIRE_HTTPS`), sends HSTS when asked | **TLS 1.2+** with a valid certificate, redirect from port 80, no plain HTTP path to the app from outside the host |
| Client address | Believes `X-Forwarded-For` / `-Proto` **only** from `HERMES_TRUSTED_PROXIES`, reading the list from the right | A proxy that **overwrites** (does not append to) those headers, and an app port that only the proxy can reach |
| Headers | `nosniff`, `no-store`, `DENY` framing, `no-referrer`, a closed Content-Security-Policy, Permissions-Policy, cross-origin policies, on every answer | Nothing; do not strip them |
| Cross-origin calls | None by default; an exact-origin allow-list when you set one; never credentials | The decision whether a browser app on another origin should call the API at all |
| Input limits | Body size (`HERMES_MAX_BODY_BYTES`), content type, field lengths, ranges, `NaN`, nesting | A proxy limit at least as large, plus **slow-request timeouts** (Hermes does not defend against slow-loris) |
| Rate limits | Per key, per address, per write, per failed login; per process | Per-address limits at the proxy for anything volumetric |
| Secrets in logs | Key shapes, bearer tokens and secret-named fields are scrubbed from every log line | Protecting the log files themselves (they hold actor names and request paths) |
| Data integrity | Append-only triggers, hash chain, schema check and integrity check at **every start** (refuses to start on failure) | Disk health, backups copied off the machine |
| Backups | Online backup, manifest with checksum, verification, restore with safety copy, `restore-drill` | Scheduling them, alerting on a non-zero exit, **off-machine copies**, the drill's cadence |
| Availability | Readiness/liveness probes, bounded database wait, bounded AI call, graceful drain | The supervisor, the load balancer, the alert routing |
| Audit | Every approval and refusal, every refused request (security events), every operator command (`operator-audit.jsonl`) | Reading them, and keeping the operator file with the backups |

## 3. Before you start

1. Copy [`deploy/production.env.example`](../deploy/production.env.example) to a path **outside the repository**, owner-only.
2. Create the key file (section 4) and the directories it names, owned by the service user.
3. Judge it, without starting anything:

   ```powershell
   python -m app.operations check-config --env-file /etc/hermes/hermes.env
   ```

   Exit `0` means no errors. **Read the warnings** too: each is a weaker posture, with the reason. `serve` runs the same
   check and **refuses to start** on any error, and so does `uvicorn app.api:app`, so a misconfiguration is a crash loop
   a supervisor can see, never a service quietly running open. The rule list is in [OPERATIONS.md section 1a](OPERATIONS.md#1a-the-production-rules).
4. Only `HERMES_ENV=production` is judged strictly. A development or test profile is allowed, and says so in a warning;
   it must never face a network.

## 4. Authentication: the deployment contract

This is the contract between Hermes and whatever issues and delivers keys. Hermes has **no login, no password store and no
single sign-on**: a person or system presents a long random bearer key. That is deliberate (no fake identity-provider
integration), and it defines what you must do around it.

**What Hermes guarantees**

* A request with a missing, malformed, unknown or expired key is answered `401` and does nothing. Unknown and expired are
  indistinguishable to the caller (the security event tells the operator which).
* Keys are 256-bit random values; Hermes stores only a SHA-256 digest of each. A leaked key file or database does not reveal a key.
* A key has one **role** and one **actor name**. The name recorded on an approval, draft, review, rejection or evidence is
  always the key's own (the `actor` in the key file, or its `id` if none): a key holder cannot approve as someone else (`ACTOR_MISMATCH`).
* Roles are checked **on the server**, for every route, from one table, and a route with no entry is denied for everyone.
  The console's hidden buttons are a convenience, not a control. Roles: viewer (read), analyst (prepare and propose), approver
  (decide), auditor (audit and metrics, cannot change anything), admin (everything). The matrix is in [SECURITY.md section 4](SECURITY.md#4-authorization)
  and a test compares it with the code.
* Repeated failures from one address are throttled (`HERMES_AUTH_FAIL_LIMIT_PER_MINUTE`), counted by the **real** client address when
  `HERMES_TRUSTED_PROXIES` is set correctly.

**What you must do**

| Duty | How |
|---|---|
| One key per person or system; never share | `python -m app.hardening.keytool new --id alice --role approver --actor "Alice Sharma" --expires 2027-06-30` |
| Give every key an **expiry** (a year at most) | `--expires`. A key that never expires is a production warning |
| Keep the key file outside the repo, readable only by the service user | `chmod 600`; `check-config` warns when group/world can read it (POSIX) |
| Give the monitoring system its own `auditor` key | Not an admin key |
| Rotate and revoke | Add the new entry, restart, remove the old one, restart. **Revocation needs a restart** (a known limitation) |
| Deliver a key once, over a channel you trust, and never by chat or e-mail in the clear | A secret manager or a password manager's share |
| Put at least one live `approver` or `admin` key in the file | Otherwise nobody can decide anything (warning) |

**The operator console** signs each person in with **their own** key (never a shared one). The key lives in the Streamlit
server's memory for the session only, never in a cookie, a URL or a file. A session ends after `HERMES_UI_SESSION_IDLE_MINUTES`
of inactivity (default 30) and after `HERMES_UI_SESSION_MAX_HOURS` however busy (default 8), and an expired session sends nothing
further to the API. With `HERMES_ENV=production` the console offers no "continue without a key" and never uses `HERMES_API_KEY`
from its environment. Two limits you should know: Streamlit runs code only when the browser sends something, so an idle
tab holds its key in server memory until the next click or the tab closing (the next click is refused and the key dropped); and
a person who is already signed in is only as safe as their browser.

**Not provided, so do not assume it:** single sign-on, OIDC/JWT validation, MFA, per-product permissions, per-key scopes below
the role, key rotation without a restart. If you need people to authenticate with your identity provider, put an
**authenticating proxy** in front (the proxy must then be the only way to reach the app, and each person still needs their
Hermes key behind it); building identity-aware access into Hermes is future work and is not implied here.

## 5. The reverse proxy

Requirements, whichever proxy you use:

1. **TLS 1.2 or 1.3**, a certificate from a CA your users trust, plain HTTP only to redirect.
2. Pass requests to Hermes over **loopback or a private link** that nothing else can reach. If the app port is reachable
   from anywhere else, anyone can send their own `X-Forwarded-For` and the trust model is moot: bind `127.0.0.1`
   (the default), or firewall the port.
3. **Set** `X-Forwarded-For` to the client address (overwrite, do not append) and `X-Forwarded-Proto` to `https`. Then set
   `HERMES_TRUSTED_PROXIES` to the proxy's address, and `HERMES_REQUIRE_HTTPS=true`.
4. **Timeouts:** a header and body read timeout of a few seconds (Hermes does not protect itself from slow clients); an upstream
   read timeout **longer than the AI step**: `(HERMES_AI_MAX_RETRIES + 1) x HERMES_AI_TIMEOUT_SECONDS` plus a margin (the defaults
   give 180 s, so allow 240 s on `POST /analyses/*/propose`). If the proxy times out first the client retries; with an
   `Idempotency-Key` that is safe.
5. **Size limit** at least `HERMES_MAX_BODY_BYTES` (default 256 KiB); the app refuses larger bodies itself with `413`.
6. **Do not cache** API responses; Hermes sends `Cache-Control: no-store`.
7. Health checks: `GET /health/ready` for traffic, `GET /health/live` for restarts. Both are unauthenticated and answer without business data.
8. **Keep it dumb.** No request rewriting that touches `Authorization`, `Idempotency-Key` or `X-Request-ID`.

An **illustrative** nginx fragment, **not tested in this project**; check every line against your own policy:

```nginx
server {
    listen 443 ssl;
    server_name hermes.example.com;
    ssl_certificate     /etc/ssl/hermes/fullchain.pem;
    ssl_certificate_key /etc/ssl/hermes/privkey.pem;
    ssl_protocols       TLSv1.2 TLSv1.3;

    client_max_body_size      256k;
    client_header_timeout     10s;
    client_body_timeout       10s;

    location / {
        proxy_pass         http://127.0.0.1:8000;
        proxy_set_header   X-Forwarded-For   $remote_addr;      # overwrite: never $proxy_add_x_forwarded_for
        proxy_set_header   X-Forwarded-Proto $scheme;
        proxy_set_header   Host              $host;
        proxy_read_timeout 240s;                               # longer than the AI step (see above)
    }
}
server { listen 80; server_name hermes.example.com; return 301 https://$host$request_uri; }
```

An **illustrative** systemd unit is in [OPERATIONS.md section 2](OPERATIONS.md#2-running-the-server). Whatever supervises the
process must **read its standard output** (journald and Docker do): a process whose log pipe is full stops serving.

**HSTS.** `HERMES_HSTS_SECONDS` sends `Strict-Transport-Security: max-age=N`, without `includeSubDomains` or `preload` (those are
decisions about your whole domain, not about this app). Start at a day, raise it to a year once HTTPS has been stable, because browsers
remember it and you cannot take it back.

**CORS.** Leave `HERMES_CORS_ALLOWED_ORIGINS` empty unless a browser application on **another origin** calls the API directly
(the operator console does not: it calls the API from its server). When set, only those exact origins are answered, a
preflight is answered before authentication, credentials are never allowed, and a listed origin still has to authenticate.

## 6. The operator console

Run it with `streamlit run ui/streamlit_app.py` as a second process, with `HERMES_API_URL` pointing at the API. Put it behind
the same proxy (a separate host name is simplest), **with WebSocket upgrade enabled** (Streamlit uses it), and make the console
the only thing that can reach it. The console has no authentication of its own beyond signing in to the API with a person's key,
so everything in section 4 applies to it. Its pages and sessions are described in [CONSOLE.md](CONSOLE.md).

Start it **from the repository root**, so Streamlit reads `.streamlit/config.toml` (no error details or tracebacks on a page,
no developer toolbar, no file watcher, no usage statistics, XSRF protection on). Started from another directory it uses its own
defaults, which show exceptions to the person using the page: copy the file next to where the service starts it.

**A private system prompt.** The prompt shipped in `app/agent.py` is public (it is in the repository). To keep a deployment's own
prompt private, put it in a file **outside the repository** and set `HERMES_PROMPT_FILE`: 200 to 20,000 bytes of UTF-8, readable only
by the service user, replaced by editing the file and restarting. Hermes appends its own untrusted-data rules to whatever the file
says and checks the file when it starts; a bad path or size stops the start without printing the path or the content
([CONFIDENTIALITY.md](CONFIDENTIALITY.md)).

## 7. Data and backups

* `HERMES_DB_PATH` and `HERMES_BACKUP_DIR` are absolute, on a local volume, writable by the service user and nobody else. A
  production start **refuses** a database path left to the default, an in-memory database, and a directory it cannot write to;
  it warns about a relative path and an unset backup directory.
* Schedule `python -m app.operations backup --keep N` (hourly is a good start) and **alert on a non-zero exit** (3 = it found a problem).
* Schedule `python -m app.operations restore-drill` after it and alert on a non-zero exit.
* **Copy the backup directory off the machine**, including `operator-audit.jsonl`. Nothing in Hermes does that.
* Procedures: [RUNBOOK.md sections 6 and 7](RUNBOOK.md#6-backups).

## 8. Smoke test after every deploy

```powershell
python -m app.operations check-config --env-file /etc/hermes/hermes.env      # exit 0
curl.exe -s https://hermes.example.com/health/ready                          # {"status":"ready", ...}
curl.exe -s -D - -o NUL https://hermes.example.com/health/live              # HSTS, nosniff, CSP, no-store are present
curl.exe -s -o NUL -w "%{http_code}" https://hermes.example.com/products     # 401: no key, no answer
curl.exe -s -o NUL -w "%{http_code}" http://hermes.example.com/health/live   # 301 to https (the proxy's redirect)
```

Then the longer checks in [RUNBOOK.md section 3](RUNBOOK.md#3-verify-a-deployment) (a role that must be refused is refused; the
audit check passes).

## 9. What has and has not been verified

**Verified by automated tests in this repository:** the production gate (every rule broken one at a time), the template, secret
scrubbing, every role against every route, the network behaviour (headers, trusted-proxy address, HTTPS refusal, CORS) against
simulated proxies, the database lease under 16-way concurrency, start-up refusal on a database without its protections, backup and
restore including a restore drill, failure of the database and the AI service, console sessions, idempotent retries.

**Not verified, and therefore not claimed:**

* Any real reverse proxy, real TLS certificate, real load balancer or container platform. The nginx and systemd snippets are
  illustrations.
* How a real model behaves against prompt-injection or extraction attempts. The defences are tested with a scripted model that is
  told to obey or to leak ([CONFIDENTIALITY.md](CONFIDENTIALITY.md) section 10); no real call has been made.
* Any call to the real Anthropic API. The AI step is tested against the SDK's exception types with a scripted client; the 60 s
  default timeout has not been checked against a real proposal's duration. Measure it and adjust `HERMES_AI_TIMEOUT_SECONDS`.
* Behaviour under load, long soak runs, or a multi-process deployment (unsupported).
* The full operator console in a real browser beyond the partial check made earlier; Streamlit's behaviour behind a given proxy.
* POSIX file-permission checks and `SIGTERM` handling on Windows (they run on Linux CI, not on the machine this was built on).
* TLS between the proxy and Hermes (there is none; loopback only).

The consolidated list of limits is in [SECURITY.md section 11](SECURITY.md#11-known-limitations) and
[OPERATIONS.md section 10](OPERATIONS.md#10-known-limitations).
