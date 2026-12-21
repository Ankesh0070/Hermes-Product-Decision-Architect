# Deployment runbook

Step-by-step procedures. Reference material (every setting, log field and metric) is in [OPERATIONS.md](OPERATIONS.md);
when something is already wrong, go to [INCIDENT_RESPONSE.md](INCIDENT_RESPONSE.md).

Commands are written for PowerShell (`curl.exe` is the real curl; plain `curl` is a PowerShell alias for something else). On
Linux or macOS the `python -m app.operations ...` and `curl` commands are identical; only the way you set an environment
variable differs (`export NAME=value`). Run them from the project directory, with the
virtual environment active, as the **same user the service runs as** (so file permissions match).

> **Rules that hold for every procedure here**
> 1. Never commit `.env`, a key file, a database or a backup. They are git-ignored; `python scripts/check_repo_hygiene.py` checks.
> 2. Take a backup **before** anything that changes the database or the code (section 4).
> 3. Nothing here deletes data. A restore renames the old database aside; you delete it yourself, later, on purpose.
> 4. If a step does not give the output this runbook says it should, **stop** and go to the incident guide. Do not improvise on the database.

## 1. First deployment

1. **Host.** One machine or container, one Hermes process. A TLS-terminating reverse proxy in front (Hermes speaks plain HTTP).
   A volume for the database that is backed up and not shared between two running copies.
2. **Install.**
   ```powershell
   python -m venv .venv ; .venv\Scripts\Activate.ps1 ; pip install -r requirements.txt
   ```
3. **Keys.** One per person or system, never shared. The key is printed once; put it in your secret manager.
   ```powershell
   python -m app.hardening.keytool new --id alice --role approver --actor "Alice Sharma" --expires 2027-06-30
   python -m app.hardening.keytool check C:\hermes\api_keys.json
   ```
   Create one `auditor` key for the metrics scraper (`--id prometheus --role auditor`). Store the key file **outside the
   repository**, readable only by the service user.
4. **Settings.** Copy `deploy/production.env.example` to a path outside the repository (owner-only) and edit the three paths. The rule
   list is OPERATIONS.md section 1a. At minimum `HERMES_API_KEYS_FILE`, `HERMES_DB_PATH` (absolute), `HERMES_BACKUP_DIR` (absolute).
   Do **not** set `HERMES_ENV`, `HERMES_AUTH_MODE`, `HERMES_STARTUP_CHECKS` or `HERMES_AUTO_MIGRATE` to anything but the template's values.
   **Judge it before starting** (exit `0` = no errors; read every warning):
   ```powershell
   python -m app.operations check-config --env-file /etc/hermes/hermes.env
   ```
   A production start refuses on any error, so this is the same answer you would get by trying.
5. **Start.**
   ```powershell
   python -m app.operations serve --host 127.0.0.1 --port 8000
   ```
   Expect a JSON line with `"event":"startup_complete"` and `"db_state":"fresh"`, then nothing until the first request.
   If it exits instead, read the message: it names the setting or file at fault.
6. **Verify** (section 3).
7. **Schedule backups** (section 6) and **do a restore drill** (section 7) before the service holds anything you care about.
8. **Point the proxy and the monitoring** at `/health/ready` (traffic), `/health/live` (restarts) and `/metrics` (an auditor key).

## 2. Routine checks

| When | Check | Command / where |
|---|---|---|
| Continuously | Readiness 200, no 5xx, p95 latency, `hermes_metrics_dropped_series_total` is 0 | Prometheus, OPERATIONS.md section 5 |
| Daily | The last backup is recent **and verified** | `python -m app.operations list-backups` |
| Daily | Failed logins and refusals are not climbing | `hermes_security_events_total`, `GET /security-events` |
| Weekly | The audit trail reconciles | `GET /products/{id}/audit-check` (auditor) for the products that changed |
| Weekly | The database passes a full check | `python -m app.operations check --full` (read-only) |
| Monthly | A restore drill succeeds on a scratch machine | section 7 |
| Before expiry | Keys that expire soon are rotated | section 8 |

## 3. Verify a deployment

Run after every start, deploy, restore or key change. Each line should print what is shown.

```powershell
curl.exe -s http://127.0.0.1:8000/health/live                       # {"status":"alive"}
curl.exe -s http://127.0.0.1:8000/health/ready                      # {"status":"ready","checks":{... all "ok"}}
curl.exe -s -o NUL -w "%{http_code}\n" http://127.0.0.1:8000/products          # 401  (authentication is on)
curl.exe -s -H "Authorization: Bearer $KEY" http://127.0.0.1:8000/products     # 200  (a real key works)
curl.exe -s -H "Authorization: Bearer $AUDITOR_KEY" http://127.0.0.1:8000/metrics | Select-String hermes_build_info
python -m app.operations check                                  # "ok": true, "needs_migration": false
```

Then confirm in the log that `startup_complete` shows `"integrity":"ok"` and the `schema_version` you expect.
If `integrity` says `degraded`, the service was started with `HERMES_STARTUP_CHECKS=warn` over a failing database:
treat it as an incident (INCIDENT_RESPONSE.md section 5).

## 4. Upgrade

1. **Read the release notes** for a schema change. A new schema number means the database is migrated on first start, and a
   build that has the version guard (this release and every later one) **refuses to open a newer schema**: rolling back then
   means restoring the backup from step 2. (The release *before* this one has no guard: see section 5.)
2. **Back up, and verify the backup.**
   ```powershell
   python -m app.operations backup
   python -m app.operations verify-backup backups\hermes-<UTC>.db      # "ok": true; copy the file off the machine too
   ```
3. **Test first.** Run `python -m pytest` and `python scripts/check_repo_hygiene.py` on the build you are deploying.
4. **Stop the old service gracefully** (SIGTERM, `systemctl stop`, `docker stop`): it drains, finishes running requests and
   exits; the log ends `shutdown_complete`. If you must stop it by force, expect SQLite to roll back an unfinished write on the next start (and to keep a crash image).
5. **Deploy the new code**, then **start**. If the schema changed you will see `"event":"pre_migration_backup"` followed by
   `startup_complete` with `"db_state":"migrated"`. To migrate deliberately instead (a maintenance window, a big database),
   set `HERMES_AUTO_MIGRATE=false` and run `python -m app.operations migrate` yourself before starting.
6. **Verify** (section 3). Keep the pre-upgrade backup until the new version has run for a few days.

## 5. Roll back

Decide by what changed:

| What changed | Roll back by |
|---|---|
| Code only, same schema (the log said `"db_state":"current"`) | Deploy the previous code and start it. Nothing else. |
| The schema changed (the log said `"db_state":"migrated"`) | Stop the service. Deploy the previous code. **Restore the pre-upgrade backup** (section 7). Start. Verify. Anything written since the upgrade is **not** in that backup: list it first (`GET /audit/events?since=<upgrade time>`) so it can be re-entered. |

A build with the version guard (this release and later) refuses to start on a newer schema (`... supports up to N`). That
refusal is deliberate and is how you know you need the restore.

**The one exception is the very first upgrade, from the release before the guard existed** (commit `a547a20`, "production
hardening", and anything older). That code has no version check, so it will open a migrated database without complaint. The
v2 migration only adds indexes, and in the rehearsal that older code read the migrated file and its hash chain verified, but
nothing guarantees it for later schemas: restore the pre-upgrade backup anyway, so you roll back to a file that code actually wrote.

## 6. Backups

**Schedule** (the service keeps running; the snapshot is consistent). Every hour is a reasonable start for a decision
record; choose by how much you can afford to re-enter:

```powershell
# Linux/macOS crontab (illustrative):   0 * * * *  cd /opt/hermes && .venv/bin/python -m app.operations backup --keep 48
# Windows Task Scheduler (illustrative): run `python -m app.operations backup --keep 48` hourly, start in the project folder
```

The command exits `0` when the backup verifies and `3` when the database it copied fails its own checks: **alert on any non-zero exit.**

Also:

* **Copy backups off the machine** (object storage, another host). `--keep N` prunes local copies only, and only verified ones.
* **Protect them like the database.** They contain every decision and the audit trail.
* **Keep a long-lived copy** outside the `--keep` window (daily for a month, monthly for a year) if your retention rules require it.
* **Unverified backups are evidence**, not trash: they are never pruned. Do not delete one until the incident that produced it is closed.
  A backup counts as unverified when its checksum, its hash chains **or its schema protections** (the append-only triggers) fail.
* **Schedule the drill** (section 7) right after the backup job, and alert on its exit code too.

**Who ran what.** `backup`, `restore`, `migrate` and `restore-drill` append a `started` and a `finished` line to
`operator-audit.jsonl` in the backup directory: when, the OS user, the host, the file *names* (never paths or contents), the
outcome and the exit code. It is written only when the directory already exists (a mistyped `--out` creates nothing), it is a
plain text file (anyone who can write to the directory can edit it, so it is a record, not proof), and a failed write prints a
warning on standard error without stopping the operation. **Copy it off the machine with the backups.** To read it:

```powershell
Get-Content backups\operator-audit.jsonl | ConvertFrom-Json | Where-Object phase -eq finished | Format-Table at, command, user, outcome
```

## 7. Restore

Use for: a corrupted or tampered database, a bad migration, a lost disk, a rollback after a schema change, and the monthly drill.

1. **Stop the service** and confirm it is stopped (`/health/live` no longer answers). A restore needs the file to be idle.
2. **Pick the backup and verify it.**
   ```powershell
   python -m app.operations list-backups                                  # newest first; "verified": true
   python -m app.operations verify-backup backups\hermes-20261220T100000Z.db     # "ok": true, "problems": []
   ```
   Restore refuses an unverified backup, a damaged one and one from a newer schema; do not look for a way round that.
3. **Restore.** To replace the current database (it is kept, not deleted):
   ```powershell
   python -m app.operations restore backups\hermes-20261220T100000Z.db --db C:\hermes\hermes.db --force
   ```
   The output names `previous_database_saved_as`: **note that path.** Without `--force` it refuses to touch an existing file;
   into a new path it needs no flag. If it says the database is *in use*, the service is not really stopped.
4. **Check** the result before serving it:
   ```powershell
   python -m app.operations check --db C:\hermes\hermes.db --full         # "ok": true
   ```
5. **Start** and **verify** (section 3). If the backup is from an older schema the start migrates it (a backup is taken first).
6. **Reconcile.** Everything written between the backup and the failure is gone from the restored database. The set-aside
   file still has it: use `GET /audit/events` on the restored database to see where it stops, and re-enter what is missing
   from the people who did it. Do not copy rows between databases by hand: the hash chain would not verify.
7. **Record it**: when, which backup, why, who, and the saved path. Delete the set-aside file only when the incident is closed.

**The drill.** Run it on a schedule, after the backup job, not once:

```powershell
python -m app.operations restore-drill            # newest verified backup in HERMES_BACKUP_DIR; exit 3 = it did not work
```

It restores into a scratch directory, runs the real start-up checks and a full integrity, hash-chain and schema check, prints
the counts and deletes the copy; your database and your backups are only read. It also fails when the newest verified backup is
older than 26 hours (`--max-age-hours`), so a backup job that has silently stopped is caught as well. **Alert on any non-zero
exit.** The drill proves the file is restorable and startable; it does not prove your *procedure* (stopping the service, the
paths, the people). Once a quarter do the whole of this section on a scratch machine: restore into a new path, start a second
instance on another port with the same key file, read a decision, run `audit-check`, and time it. If anything fails, that is
a finding, not a footnote.

## 8. Keys

Keys are read at start-up; there is no hot reload.

* **Add a person:** `keytool new`, add the entry to the key file, `keytool check` it, restart (drain first: section 9).
* **Rotate:** add the new key, restart, move the client over, remove the old entry, restart.
* **Revoke now** (leaver, leaked key): remove the entry (or set `expires_at` in the past) and restart. Then search the
  evidence of what the key did: `GET /audit/events?actor=<name>` and the access log by `actor`.
* **The operator console** has no key of its own: each person signs in with their own key, so a revoked key stops working
  at the next click (the API answers `401` and the console signs that person out).
* **A leaked key:** revoke it first, then investigate (INCIDENT_RESPONSE.md section 4).
* **The deployment prompt** (`HERMES_PROMPT_FILE`, [CONFIDENTIALITY.md](CONFIDENTIALITY.md)) is a file read at start-up: edit it, run
  `python -m app.operations check-config`, restart (drain first: section 9). Rotate it like a credential if it is thought to have leaked
  (INCIDENT_RESPONSE.md section 13).

## 9. Planned restart

Send the normal stop signal and wait: do not kill the process. The server stops accepting new writes (`503` with
`Retry-After`), finishes the running requests (up to `HERMES_SHUTDOWN_GRACE_SECONDS`) and exits; the log shows
`drain_started` then `shutdown_complete`. Clients that sent an `Idempotency-Key` can simply retry. If `shutdown_grace_expired`
appears, a request was still running when the grace period ended: look at it before the next restart.

## 10. Disk and logs

* The database, `-journal` file and backups grow; alert on free space on that volume. **A full disk makes writes fail**, and
  the security-event store records its own failures only in the log.
* Hermes writes logs to standard output only: rotation and retention are your platform's job. Keep access logs at least as
  long as you keep audit rows, because the access log is the only place a *read* is recorded.
