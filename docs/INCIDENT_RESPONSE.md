# Incident response

What to do when Hermes misbehaves, in the order to do it. Reference material is in [OPERATIONS.md](OPERATIONS.md); the
procedures this guide points at (restore, key revocation) are in [RUNBOOK.md](RUNBOOK.md).

Hermes keeps a hash-chained record of product decisions. That changes the order of priorities: **an unavailable service
is bad, but a record that may have been altered, or a service that keeps writing decisions it should not, is worse.**
When in doubt, stop writing, preserve the evidence, then recover.

## 1. The first fifteen minutes

1. **Say it is an incident** and name one person in charge. Write the time down: everything after is measured from it.
2. **Look before touching.** Four read-only commands tell you most of what you need:
   ```powershell
   curl.exe -s http://127.0.0.1:8000/health/ready          # which check fails, if any
   python -m app.operations check --full                   # database health, hash chains, schema (read-only)
   python -m app.operations check-config                   # is the configuration still one production accepts
   python -m app.operations list-backups                   # is there a verified backup, and how old is it
   ```
   and the log lines around the first error (`jq 'select(.level=="ERROR" or .level=="WARNING")'`).
3. **Decide the severity** (section 2) and follow the matching section.
4. **Do not restart the service as a reflex.** A restart destroys the in-memory metrics and rate-limit state, and with
   `HERMES_STARTUP_CHECKS=warn` it can bring a damaged database back into service. Restart only when a section below says to.
5. **Do not delete anything**: not the database, a backup, a crash image, a `pre-restore` file or a log.

## 2. Severity

| Level | Meaning | Examples | Respond |
|---|---|---|---|
| **SEV1** | The record may be wrong, or access may be compromised | `hash chain broken`; a key was leaked and used; decisions you do not recognise | Immediately. Stop writes (section 5 or 4). |
| **SEV2** | The service is down or refusing to start | Start-up refused; `/health/ready` is 503 for minutes; database unreadable | Within the hour. |
| **SEV3** | Degraded: slow, intermittent errors, a flood of refusals | p95 latency up; 429 or 401 spike; one check flapping | Same day. |
| **SEV4** | No user impact, needs attention | Backup failing but the last is recent; disk 80% full; `shutdown_grace_expired` | This week. |

## 3. Triage by symptom

| You see | Most likely | Go to |
|---|---|---|
| Process exits at start: `Refusing to start: HERMES_ENV=production and N problem(s)` | The production gate: a setting is unsafe or missing (the message names each one) | Fix the named settings; `python -m app.operations check-config --env-file <file>`. Never set `HERMES_ENV=development` to get round it |
| Process exits at start with `hash chain broken` | The history was altered outside the app | Section 5 |
| Process exits at start and the problems mention a missing trigger or `schema:` | The append-only protections were dropped or neutralised, or the file is not from this version | Section 5 (treat as tampering until shown otherwise); never recreate the trigger by hand and carry on |
| Process exits at start: `supports up to N` | Old code against a newer database | RUNBOOK section 5 (restore + old code, or deploy the new code) |
| Process exits at start: `migration was interrupted` | A migration was killed half way | Section 6 |
| Process exits at start: `HERMES_AUTO_MIGRATE is false, so migrate deliberately first` | The database is older and automatic migration is off | RUNBOOK section 4 step 5: run `python -m app.operations migrate` (it backs up first) |
| Process exits at start: `Refusing to migrate without a safety backup, and the backup failed` | Disk full, or `HERMES_BACKUP_DIR` not writable | Fix the folder or the space; nothing was changed. Never work round it |
| Process exits at start: `The database has an unrecovered journal from a crash` | A crash left a journal that SQLite could not roll back | Section 7 (copy the folder first; do not delete the journal) |
| Process exits at start: `cannot be read as SQLite` or `failed its integrity checks` (file problems) | Corrupt file, bad disk, wrong path | Section 6 |
| Process exits at start: `no API keys are configured` / `cannot read HERMES_API_KEYS_FILE` | Missing or unreadable key file | RUNBOOK section 1 step 3; check the path and the service user's permissions |
| Start logs `journal_recovered` | The previous stop was a crash | Section 7 |
| `/health/ready` is 503, `database` fails | The file moved, was locked, or the schema is not what the code expects | Section 6 |
| `/health/ready` is 503, `ops_store` fails | The security-event store cannot be read (same file by default) | Section 6 |
| `/health/ready` is 503, `auth` fails | Auth is enforced and no key is loaded | Check the key file; restart after fixing |
| `/health/ready` is 503, `lifecycle` shows `draining` | A stop is in progress (or a signal arrived) | Normal if you stopped it; otherwise find who sent the signal |
| 5xx rate up (`hermes_http_errors_total{status=~"5.."}`) | An unexpected failure | Section 8 |
| `503 UPSTREAM_UNAVAILABLE` on proposals only | The AI service is slow, down, rate limiting or rejecting the key | Section 8 step 6 |
| `503 SERVICE_UNAVAILABLE` with `Retry-After: 5`, not draining | The database is busy for longer than `HERMES_DB_BUSY_TIMEOUT_MS`, or locked by another process | Section 6 step 3 |
| `403 HTTPS_REQUIRED` | A client or a proxy path is using plain `http` | Fix the client URL or the proxy's `X-Forwarded-Proto`; do not turn `HERMES_REQUIRE_HTTPS` off |
| Every client shows the same `client_ip`, and logins lock people out together | `HERMES_TRUSTED_PROXIES` does not match the proxy's address | Fix the setting; check `check-config` warnings |
| Latency up, no errors | Slow disk, a large audit query, a backup running, CPU | Section 8 |
| Many `401`/`AUTH_FAILED` from one `client_ip` | Credential guessing | Section 4 |
| `403 ACTOR_MISMATCH` or `FORBIDDEN` from a valid key | Someone using a key outside its role or name | Section 4 |
| Many `429` | A client stuck in a retry loop, or an attack | Section 4 or 8 |
| `SUSPICIOUS_INPUT`, `ROUTE_PROBE` or `OUTPUT_FILTERED` events; `429` for one key with `scope: probing` | Someone is testing for the prompt, the rules or endpoints, or a pasted text looks like an instruction | Section 13 |
| Decisions or approvals nobody can account for | Compromised key, or misuse | Section 4 |

## 4. Suspected key compromise or misuse (SEV1)

1. **Revoke the key**: remove its entry (or set `expires_at` in the past) and restart gracefully (RUNBOOK section 8).
   Do this before investigating: revoking is cheap and reversible, a leaked approver key is neither.
2. **Establish what it did.** The key id and actor are on every access-log line; the actor is on every audit row.
   ```powershell
   # audit rows made by that name, newest first
   curl.exe -H "Authorization: Bearer $AUDITOR_KEY" "http://127.0.0.1:8000/audit/events?actor=Alice%20Sharma&since=2026-12-19&limit=200"
   # every request that key made, including reads and refusals, from the log
   jq 'select(.event=="http_request" and .principal=="alice-approver")' hermes.log
   # refused and invalid requests (auditor)
   curl.exe -H "Authorization: Bearer $AUDITOR_KEY" "http://127.0.0.1:8000/security-events?limit=200"
   ```
   For each audit row, `request_id` links it to the access-log line (client address, time, route) and to any security event.
3. **Check the chain** for every product it touched: `GET /products/{id}/audit-check` and `python -m app.operations check --full`.
4. **Judge each decision.** A decision made with a compromised key is not automatically wrong, but it was not made by the
   person it names. Have the named owner confirm or reject it by **approving a new version** (versions are never edited
   or deleted; the correction is a new, attributed entry that references why).
5. Replace the key with a new one; tell the person.

Credential guessing alone (many `AUTH_FAILED`, no success) needs no restore: confirm the rate limiter is working
(`hermes_rate_limit_events_total{scope="auth_failures"}` rising), block the address at the proxy, keep the evidence.

## 5. The hash chain does not verify (SEV1)

`hash chain broken: product N at version V` means an approved decision was changed after it was written, or the history was
rewritten. The application cannot do this itself: the database refuses updates and deletes, so someone edited the file
directly (or dropped the protecting trigger first). **A start that is refused because an append-only trigger is missing or no
longer raises is the same incident**, caught one step earlier: whoever dropped it could then have rewritten history without the
chain noticing until the next check. Follow this section, and treat every backup taken since the trigger disappeared as suspect.

1. **Stop writing.** If the service is up, stop it gracefully. Do **not** start it with `HERMES_STARTUP_CHECKS=warn` or `off`
   on this file: that is how a damaged record gets served again.
2. **Preserve the evidence.** Copy the whole database folder (`hermes.db` and any `-journal`) to a protected location, read-only,
   and record the SHA-256. Take a backup too: `python -m app.operations backup` keeps it as an unverified backup that is
   never pruned and can never be restored by mistake.
   ```powershell
   Get-FileHash C:\hermes\hermes.db -Algorithm SHA256
   ```
3. **Find the extent.** `python -m app.operations check --full` lists every product whose chain is broken and the first
   broken version. `GET /audit/events` shows what the application recorded; a decision whose audit rows disagree with its
   version row was edited. The file's modification time and your host and database access logs say when and (often) who.
4. **Find the last good state.** Verify backups from newest to oldest (`verify-backup`); the newest that verifies *and* predates
   the earliest suspect time is your restore point. A backup taken after the tamper is marked unverified and cannot be restored.
5. **Contain**: how did someone write to the file? Close that route (file permissions, who has shell or volume access) before you restore.
6. **Recover**: RUNBOOK section 7, restoring the last good backup into a fresh path or with `--force` (the damaged file is kept aside).
7. **Reconcile** the gap between the backup and the incident with the people who made those decisions (RUNBOOK section 7 step 6).

## 6. Corrupt, locked or interrupted database (SEV2)

1. **Do not run repair tools on the only copy.** Copy it first (section 5 step 2).
2. `python -m app.operations check --full` says what is wrong without changing anything.
   * *Not a SQLite database / integrity errors:* hardware or storage fault, or the wrong file. Check the disk, then restore (RUNBOOK section 7).
   * *Interrupted migration* (`audit_log_old` or `audit_log_new` present): the data may be split across two tables. Restore the
     pre-migration backup (its path is in the earlier `pre_migration_backup` log line and in `HERMES_BACKUP_DIR`), then retry the
     upgrade in a maintenance window with `HERMES_AUTO_MIGRATE=false` and `migrate`.
   * *Schema newer than the code:* deploy the matching code, or restore a backup made by this version.
3. `database is locked` / `SERVICE_UNAVAILABLE` ("busy") errors: something else holds the file. A backup holds a short read lock
   while it copies; a second Hermes process on the same file is a configuration error (run one). Find the other process before restarting this one.
4. After any restore: `check --full`, start, verify (RUNBOOK section 3), then reconcile (RUNBOOK section 7 step 6).

## 7. After a crash (`journal_recovered`)

The previous process died in the middle of a write. SQLite rolled the unfinished transaction back; **committed data is intact**,
and the copy of the crash image is in `<HERMES_BACKUP_DIR>/crash-image-<UTC>/`.

1. Verify: `python -m app.operations check --full` and `GET /products/{id}/audit-check` for products that were active.
2. Any request that was in flight is lost, not half done. Clients that sent an `Idempotency-Key` can retry safely; others
   should check before retrying (a create might have committed before the response was lost: `409` on a duplicate name is the sign).
3. Find out why it died (the platform's OOM and kill logs, the last log lines, disk space) and fix that. Keep the crash image until you know.
4. If `crash_image_not_saved` was logged, recovery still happened but there is no copy: say so in the incident notes.
5. If instead the start **refuses** with `The database has an unrecovered journal from a crash`, SQLite could not roll the journal back
   (damaged journal, or the folder is read-only). Copy the whole folder first and **do not delete the journal**; check the folder
   permissions and free space, then section 6.

## 8. Errors, slowness, floods (SEV3)

1. **Scope it.** `hermes_http_errors_total` by `error_code` and `status`; `hermes_http_request_duration_seconds` by `route`. One route
   or all? One person or all? The `route` and `actor` fields in the access log answer both.
2. **5xx** (`INTERNAL_ERROR`): the log line with the same `request_id` has the exception class and stack trace (the response
   never does). Roll back the last deploy if it started with one (RUNBOOK section 5).
3. **Slow**: is a backup running (`hermes-<UTC>.db.partial` present)? Is the volume slow or full? Is someone paging the audit
   log with a bare `since`/`until` window (scans in id order; add `product_id` or `event_type`)? Is one client looping?
4. **A flood of 429**: the rate limiter is doing its job. Find the key or address (`GET /security-events?event_type=RATE_LIMITED`:
   logged once per caller per minute), contact the owner, and block at the proxy if it is hostile. Raising the limit is not a fix.
5. **A flood of 503 with `draining`**: a stop is in progress, or a restart loop. Check the supervisor.
6. **`UPSTREAM_UNAVAILABLE`** (proposals only; everything else keeps working): the answer carries no provider text on purpose.
   `GET /security-events?event_type=UPSTREAM_UNAVAILABLE` (auditor) and the log line `proposer unavailable` give the `reason`
   (`timeout`, `connection`, `http_429`, `http_5xx`, `declined`, `no_structured_output`, `unusable_output`, `api_error`). Retryable
   reasons come with `Retry-After`; the client may retry with the **same** `Idempotency-Key` (nothing was stored, the key is not used
   up). `http_401`/`http_403` or a rejected credential means the Anthropic key is wrong or revoked: that is a configuration fix, not a retry.
   A long outage does not need a restart. People can still prepare drafts and decide on existing proposals.

**Where to see recent errors, fastest first:** the console's **Operations** page (recent security events, including every
`SERVER_ERROR`); `GET /security-events?limit=100` (auditor key); the log lines with `"level":"ERROR"`; and, for one report from
one person, the `request_id` in their error answer, which finds the answer, the access-log line, the security event and the audit row
together. The metrics tell you *how many* (`hermes_http_errors_total`), the request id tells you *which*.

## 9. Communication

* **Internal, within the hour for SEV1/SEV2:** what happened (known facts only), what is affected, what is being done, when you
  will next update, who to ask. Update on that schedule even when there is nothing new.
* **People whose decisions are affected:** which decisions, what is uncertain about them, what you need from them (confirm or re-decide),
  and by when. Decisions are attributed to a named person: that person decides, not the incident lead.
* **Do not** speculate about cause, name a suspect, or promise a time to fix before you have the extent.
* **Keep one timeline** (time, who, what was seen, what was done). It becomes the post-incident review.

## 10. Afterwards

Within a week, a blameless review with the timeline:

| Question | Notes |
|---|---|
| What was the impact: which decisions, which users, how long? | Use `GET /audit/events` and the access log, not memory. |
| How did we find out: a monitor, a user, an operator? | If a user told us first, that is a missing alert. |
| What did we do well, what slowed us down? | Was the backup recent and verified? Did the restore work first time? |
| What would have prevented it, or caught it sooner? | Add the alert, the check or the permission change. |
| What do we change, who owns it, by when? | One owner each. Track them to done. |

Then: close the incident, delete (deliberately) the set-aside files you no longer need, keep the evidence copy for as long as
your policy requires, and update this guide if it misled anyone.

## 11. What the audit trail can and cannot tell you

* **Can:** who approved or rejected each decision and when; the evidence and validation behind it; the request that did it; every
  refused or invalid attempt (security events); every request the access log recorded, including reads; which operator ran
  `backup`, `restore`, `migrate` or `restore-drill`, when, on which host and with what outcome (`operator-audit.jsonl` beside the backups).
* **Cannot:** anything done by editing the database file directly leaves no audit row (that is what the hash chain and the
  start-up check are for); the draft-creation, draft-evidence and AI-proposal steps are not audited (known gap, SECURITY.md section 11); the
  client address is the socket peer, which is your proxy unless you log it there; metrics reset on restart, so use the logs
  for history. A person who holds a valid key is, to Hermes, that person.


## 12. The one-page checklist

Print this; section numbers point to the detail.

**First fifteen minutes**
- [ ] One person in charge; start time written down (1)
- [ ] `health/ready`, `check --full`, `check-config`, `list-backups` read; first error line found by `request_id` or time (1)
- [ ] Severity chosen (2); matching section opened (3)
- [ ] Nothing deleted, nothing restarted as a reflex, `HERMES_STARTUP_CHECKS` still `enforce` (1)

**If the record may be wrong (SEV1: chain broken, trigger missing, unknown decisions)**
- [ ] Writes stopped; service stopped gracefully (5)
- [ ] Database folder copied read-only, SHA-256 noted; an unverified backup taken (5)
- [ ] Extent found: which products, from which version, when (5)
- [ ] Route to the file closed *before* restoring (5)
- [ ] Restored from a backup that verifies and predates the incident; `check --full` clean; `restore-drill` clean (RUNBOOK 7)
- [ ] Gap reconciled with the people who made the decisions (RUNBOOK 7)

**If a key may be exposed (SEV1)**
- [ ] Key removed or expired, service restarted gracefully (4, RUNBOOK 8)
- [ ] Everything that key did listed from the audit log and access log (4)
- [ ] Each decision it made confirmed or re-decided by its named owner (4)
- [ ] New key issued; the person told; the old one confirmed refused (`401`)

**If the service is down or degraded (SEV2/3)**
- [ ] Which probe fails and which check inside it (3, 6)
- [ ] Recent errors read: console Operations page, `GET /security-events`, log by `request_id` (8)
- [ ] AI outage? Only proposals fail; say so to users (8 step 6)
- [ ] Rolled back the last deploy if it started with one (RUNBOOK 5)

**Closing**
- [ ] Timeline written; people told; set-aside files kept until the incident is closed (9, 10)
- [ ] Review within a week; every action has one owner and a date (10)
- [ ] This guide corrected if it misled anyone

## 13. Probing, injection attempts and suspected leaks (SEV3; SEV1 if something real left)

The design is in [CONFIDENTIALITY.md](CONFIDENTIALITY.md). Signals: `SUSPICIOUS_INPUT`, `ROUTE_PROBE` and `OUTPUT_FILTERED` security
events; `hermes_rate_limit_events_total{scope="probing"}` rising; one key getting `429` while everyone else is fine.

1. **Read the events** (`GET /security-events?event_type=SUSPICIOUS_INPUT`, auditor key). `detail` holds the stage, the field
   paths and the categories, never the text; the row also has the key id, role and `request_id`. `stage: request` means that key
   submitted it; `stage: proposal` means it was already stored (an old evidence note or approved decision text) and was withheld from
   the model when a proposal was prepared.
2. **Is it hostile?** Read the stored text under your normal access (the evidence record, found through
   `GET /audit/events?request_id=<id>`). A customer quote that says "ignore previous instructions" is data, not an attack on
   Hermes. A person typing extraction requests into several fields, or an automated key doing it, is. If hostile, treat the key as misused
   (section 4): expire it and read what else it did.
3. **`OUTPUT_FILTERED`, `action: withheld`** (the proposal call answered the fixed `503`; the matching `UPSTREAM_UNAVAILABLE` event
   has `reason: output_withheld`): the model's answer was refused and nothing was stored. `kinds` says why.
   * `repeats_instructions`: the model reproduced the prompt. If the deployment uses a private prompt (`HERMES_PROMPT_FILE`),
     assume it is known: write a new one, replace the file, restart. Find what in the data steered the model.
   * `secret_shape`: a credential-like text was in the answer. Find where it came from; rotate it.
   * `internal_detail`, `instruction_like`, `too_long`: read the nearby `SUSPICIOUS_INPUT`; usually the same attacker.
4. **`OUTPUT_FILTERED`, `action: cleaned`, `response_secret_shape`:** a stored text matched a credential shape and was replaced on its
   way out. The record is immutable, so it stays in the database. Rotate the credential; `route` and `request_id` find the record.
5. **A `422` with `secret_shape`** (an `INPUT_REJECTED` event whose `detail.reason` is `secret_shape`): someone pasted a credential.
   Nothing was stored. Tell them; if it was real, rotate it.
6. **Do not** raise `HERMES_PROBE_LIMIT_PER_MINUTE` to quiet the alerts, and do not turn the recording off: a throttle is not an
   investigation.

What the trail cannot tell you: the exact words an attacker typed into a request that was refused or throttled (they are not
recorded, on purpose), and anything about a request that never reached the API.
