# Operator console

The web console is the one Streamlit application, `ui/streamlit_app.py`. It does not duplicate the API: it
is a client of it. Every number it shows and every action it takes goes through the API's own authentication,
authorisation, validation, idempotency, audit log and hash chain. Nothing in `ui/` opens the database or imports `app/`.

```powershell
python -m app.operations serve                 # the API (see OPERATIONS.md)
streamlit run ui/streamlit_app.py              # the console, http://localhost:8501
```

## 1. Signing in

* The console asks for **your own API key** and checks it with `GET /me`. The key is kept only in that browser
  session's server-side memory, is never written to disk, never shown again, and never put in a URL.
  The sign-in form clears itself after every attempt. **Sign out** (sidebar) drops it.
* The sidebar shows who the API says you are (name, role, permissions). The console decides nothing about
  access itself: it hides or disables what your role cannot do **for clarity**, and the API enforces it.
  A forbidden call still comes back as `403` and the console says so in words.
* If the API later refuses the key (`401`: revoked, expired, rotated), the console signs you out and says why.
* **Sessions expire.** After `HERMES_UI_SESSION_IDLE_MINUTES` without activity (default 30) and after `HERMES_UI_SESSION_MAX_HOURS`
  however busy (default 8) you are signed out, the key is dropped from memory and nothing more is sent to the API. Both limits
  are checked on every click of every page, with a monotonic clock, so changing the machine's clock does not extend a session;
  a missing or backwards clock reading ends it. Out-of-range or non-numeric settings fall back to the defaults, never to "no limit".
  Streamlit runs code only when the browser sends something, so a tab nobody touches keeps its key in server memory until its next
  click (which is refused) or until the tab closes or Streamlit restarts.
* `HERMES_API_KEY` in the console's environment is **ignored** unless you also set `HERMES_UI_ALLOW_ENV_KEY=true`.
  A shared key would make everyone who can reach the page act as the same person, and a name on a decision must be a person's own
  (SECURITY.md section 5). The opt-in exists for a single-user development machine.
* If the API itself runs with `HERMES_AUTH_MODE=disabled` (development only), pressing **Continue without a key**
  works, a red banner says authentication is off, and decisions are recorded under the name you type.
  **With `HERMES_ENV=production` the console has no such button** and never uses `HERMES_API_KEY` from its environment, whatever
  else is set: in production the only way in is a person's own key.
  Opening the sign-in page sends the API **nothing**: an unauthenticated probe would be a recorded security event.

## 2. Pages

| Page | URL path | Needs | What it does |
|---|---|---|---|
| Overview | `/overview` (default) | `decision:read` | Pending reviews, drafts and AI proposals; evidence counts (VALID / WARNING / BLOCKED); approvals and rejections; confidence summary; API health. |
| Review queue | `/reviews` | `decision:read` (acting needs `decision:approve`) | Filterable, paged queue of reviews. Open one to read the evidence, the comparison and the recommendation, then approve or reject. |
| Decisions | `/decisions` | `decision:read` | Every approved version across products, with filters (product, verdict, approver, text, date range, latest only) and keyset paging. |
| Decision detail | `/detail` | `decision:read` (+ `intelligence:read` for one tab) | One version: decision, evidence and validation status, metric changes, contradictions, intelligence recommendation, confidence. |
| Version timeline | `/timeline` | `decision:read` | Append-only history of a product, with hash-chain status, per-version link check and a compare tool. |
| Audit log | `/audit` | `audit:read` | Who did what, when, under which request id. Filters, find-by-request-id, keyset paging, event detail. |
| Operations | `/operations` | health: none; metrics and backups: `metrics:read`; recent errors: `security:read` | Health and readiness, metrics, backup status, recent refused or failed requests. |
| Workbench | `/workbench` | `product:create`, `evidence:write` / `proposal:write` | The original console's two write flows: create a product with its first decision; submit evidence and get an AI proposal. |

The previous single-file UI's "Decision history" tab became the Version timeline page. Its other two tabs live on in the Workbench.

## 3. The review queue: how a decision is made

Open a review and the console states the **gate** in words, in the same order the API evaluates it:

| Situation | What the person sees | What they can do |
|---|---|---|
| Evidence `BLOCKED` (or recommendation `FIX_EVIDENCE` / `NEED_MORE_EVIDENCE`) | A red box naming the blocking issues, why approval is impossible and what to do next. | **Reject** with a reason. There is no approve button: the API would refuse it (`EVIDENCE_BLOCKED` / `INVALID_APPROVAL`) and the console does not offer it. |
| Evidence `WARNING` | The warnings, listed. | Tick **"I have read the warnings"** (sent as `acknowledge_warnings: true`), type the phrase, approve. Without the tick the console does not call the API. |
| Recommendation `REVISE_RECOMMENDED` | The proposed revision. | Write the decision text and rationale (pre-filled from the current decision), optionally a numeric criterion, type the phrase, approve. |
| Clean `NO_CHANGE` | The comparison. | Type the phrase, approve. |
| Already decided | Who decided, when, and (to `audit:read`) the rejection reason. | Nothing. |

* **Approval phrase.** The person types exactly `APPROVE v<next version>`. It is never pre-filled.
* **Reject needs a reason.** The console refuses an empty, blank or too short reason (5 to 2000 characters after trimming) **before** calling
  the API, and the reason is stored in the audit log with the rejection. *The API itself still accepts a rejection without a
  reason (changing that would break existing clients); the rule is enforced by the console only.*
* **Whose name.** With authentication on, the decision is recorded under the key's own `actor`; the console sends it and the
  API checks it (`ACTOR_MISMATCH` otherwise). It cannot be typed over.
* **Double clicks and retries.** Every write carries an `Idempotency-Key`. For approving or rejecting a review and for creating a
  product the key is kept for the same form content until the call succeeds, so a retry after a timeout returns the first answer
  and never acts twice. The Workbench's AI-proposal steps get a fresh key per click (the API's own domain guards stop a second approval).
* **Races.** The queue is re-read on every action, so a review someone else already decided disappears instead of being
  decided twice; if the API still reports a conflict (`STALE_VERSION`, `ALREADY_DECIDED`) the console explains it and changes nothing.

## 4. States

Every page handles the same five states, with words that say what to do next:

| State | Shown as |
|---|---|
| Loading | A spinner naming what is loading ("Loading audit events…"). |
| Empty | A message saying whether *nothing exists yet* or *nothing matches the filters*, and how to widen or fill it. |
| Error | A box with a plain explanation by kind (API unreachable, timed out, rate limited with the wait time, server error, invalid input with the field named, conflict) and the **request id** to quote to an engineer. Never a stack trace, a server path or the API's raw error body. |
| Permission denied | Names the permission and which roles hold it. Shown from the role *and* when the API answers `403`. |
| Signed out | The sign-in form, with the reason. |

## 5. What the console will not do

There is no restore, delete, key-management, user-management, configuration or "run a backup now" control, and no way to
see or edit a key, a secret or the key file. Those are administrator actions in a shell (RUNBOOK.md). The backup
page shows backup **names** only, never server paths, and shows the result recorded when the backup was taken
(integrity and hash-chain checks); it does not re-hash the files (run `python -m app.operations verify-backup <file>` for that).
Pages never render the API key, and a test signs in with every role and scans every page for every key.

**Text typed by people is shown as typed.** Evidence sources and notes, product and decision names, reasons, actor names and API error messages go through `format.md()` before they reach a Markdown element, so an analyst cannot put a live link, an image (a tracking beacon in the approver's browser), HTML, a heading or a coloured-text directive into something an approver reads as part of the console. Tests feed hostile text through a real review and through a product name and check that no live link, image or tag is rendered.

## 6. API endpoints the console uses

Reads: `GET /me`, `/health/live`, `/health/ready`, `/console/overview`, `/decisions`, `/reviews`, `/reviews/{id}`,
`/operations/backups`, `/products`, `/products/{id}`, `/products/{id}/decision`, `/products/{id}/decisions`,
`/products/{id}/decisions/{version}`, `/products/{id}/diff`, `/products/{id}/trend`, `/products/{id}/audit-check`,
`/draft-evidence/{id}`, `/proposals/{id}`, `/audit/events`, `/security-events`, `/metrics?format=json`.
Writes: `POST /reviews/{id}/approve`, `/reviews/{id}/reject`, `/products`, `/products/{id}/evidence`,
`/evidence/{id}/analyze`, `/analyses/{id}/propose`, `/proposals/{id}/approve`, `/proposals/{id}/reject`.

Four of the reads are new in this milestone and exist because the older list endpoints are unpaginated and per product.
All four are read-only, bounded (`limit` at most 100), keyset-paged, reuse existing permissions and open no new write path:

| Endpoint | Permission | Purpose |
|---|---|---|
| `GET /console/overview` | `decision:read` | Totals for the overview page in one call (counts only, no free text). |
| `GET /decisions` | `decision:read` | Approved versions across products. Filters `product_id`, `verdict`, `approved_by`, `q`, `latest_only`, `since`, `until`, `order`, `limit`, `cursor`. |
| `GET /reviews` | `decision:read` | Compact review queue rows with gate, recommendation, confidence and per-status counts. Filters `status`, `validation_status`, `product_id`, `order`, `limit`, `cursor`. |
| `GET /operations/backups` | `metrics:read` | Backup names, times, sizes and recorded verification. |

## 7. Settings

| Variable | Default | Meaning |
|---|---|---|
| `HERMES_API_URL` | `http://127.0.0.1:8000` | Where the console finds the API. |
| `HERMES_UI_ALLOW_ENV_KEY` | `false` | `true` lets `HERMES_API_KEY` sign the console in without a form (single-user development only). |

## 8. How it is tested

* `tests/test_console_api.py`: the four new endpoints, against a real database (numbers, filters, paging, injection-safe search, no writes).
* `tests/test_console_client.py`: error classification, the key never in a URL, `repr` or message, idempotency keys, and that every client method reaches a real route.
* `tests/test_console_ui_logic.py`: the gate explanations, reject-reason rule, wording, metrics summary; and that the console's hard-coded lists (roles, verdicts, audit and security event types, route paths) match the backend.
* `tests/test_console_ui.py`, `tests/test_console_ui_ops.py`: the pages driven like a browser session (Streamlit `AppTest`) against the real API and database: sign-in and out, every page for every role, approve / reject / acknowledge flows, and what the audit log and decision versions contain afterwards.

## 9. Known limitations

* **Not tested in a real browser by the suite.** `AppTest` runs the Streamlit script and its widgets, not the JavaScript front end.
* **Sessions live in the Streamlit server's memory** and end when it restarts. There is no SSO; the key is the credential.
* **Reject-reason is a console rule.** A direct API client can still reject without a reason.
* **Product pickers use `GET /products`**, which is not paginated; thousands of products would make the pickers slow.
* **Keyset paging has no total count** ("page 3 of 12" is not available), and **no jump to a page**.
* **The confidence summary covers the newest 500 reviews**, and says so. Reviews made before the intelligence layer have no score and are counted separately.
* **Metrics are per API process** and reset on restart (the API's limitation, shown as a caption).
* **AI-evidence records have no read endpoint**, so for versions born from an AI proposal the detail page shows the proposal instead of an evidence table.
* **Backup status is the manifest's word**, not a fresh check (section 5).
* The console inherits the API's limits: global roles, one worker, no TLS (SECURITY.md section 11).
