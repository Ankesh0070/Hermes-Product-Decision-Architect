# API error contract

Every error response, from every endpoint and from the framework itself (unknown route, wrong method, bad JSON,
a crash), has the same shape. Clients should branch on `error.code`, never on the message text.

```json
{
  "error": {
    "code": "EVIDENCE_BLOCKED",
    "message": "Evidence BLOCKED hai: approval nahi ho sakta. Draft reject karke sahi evidence ke saath naya draft banao.",
    "status": 409,
    "request_id": "req_3f9a1c2e7b0d4a5e8c6f1b2a"
  },
  "detail": "Evidence BLOCKED hai: approval nahi ho sakta. Draft reject karke sahi evidence ke saath naya draft banao."
}
```

| Field | Type | Contract |
|---|---|---|
| `error.code` | string | **Stable.** One of the codes below. New codes may be added; existing codes are never renamed or re-purposed. |
| `error.message` | string | Human-readable and safe to show. Domain messages are written in the project's simple Hinglish; framework and security messages are English. Wording may change between releases: do not parse it. |
| `error.status` | integer | Always equal to the HTTP status of the response. |
| `error.request_id` | string | Always equal to the `X-Request-ID` response header. Quote it when reporting a problem. |
| `error.details` | array | Present only on `VALIDATION_ERROR`: one `{loc, msg, type}` object per problem, at most 50 (a final `truncated` entry says how many more there were). |
| `detail` | string or array | **Legacy field**, kept so existing clients keep working. A string equal to `error.message`, or for `VALIDATION_ERROR` the same list as `error.details`. Prefer `error`. |

What an error body never contains: the value you sent (validation errors report *where* and *why*, never `input`),
a stack trace, a file path, a module or environment-variable name, SQL, an exception message from the server, a prompt or
any text of one, the name of the check that refused something, or any API key. Which internal rule fired is recorded for the
auditor (security event `detail`), not told to the caller ([CONFIDENTIALITY.md](CONFIDENTIALITY.md)).

## Headers on every response

| Header | Meaning |
|---|---|
| `X-Request-ID` | Correlation id. If you send `X-Request-ID` (8-64 characters from `A-Z a-z 0-9 . _ -`) it is echoed back; anything else is replaced by a generated `req_...` id. The same id appears in the response body, the audit log (`request_id` on each event the request caused) and the security events. |
| `X-Content-Type-Options: nosniff`, `Cache-Control: no-store`, `X-Frame-Options: DENY`, `Referrer-Policy: no-referrer` | Fixed security headers. |
| `WWW-Authenticate: Bearer` | On `401`. |
| `Retry-After` | On `429`, on `IDEMPOTENCY_IN_PROGRESS` and on `SERVICE_UNAVAILABLE`: seconds to wait. |
| `X-RateLimit-Limit`, `X-RateLimit-Remaining` | On rate-limited routes: the allowance and what is left (`0` on a `429`). |
| `Idempotent-Replay: true`, `Idempotency-Original-Request-ID` | On a response replayed from an earlier request with the same `Idempotency-Key`. |

## Error codes

`Event` is the security-event type recorded for the response (see [SECURITY.md](SECURITY.md#security-events)).
Statuses in this table are checked against the code by the test suite.

| Code | Status | Event | Meaning and what to do |
|---|---|---|---|
| `AUTH_REQUIRED` | 401 | `AUTH_FAILED` | No usable `Authorization: Bearer <key>` header. Send one. |
| `AUTH_INVALID` | 401 | `AUTH_FAILED` | The key is unknown, malformed or expired. The response does not say which. Get a valid key. |
| `AUTH_NOT_CONFIGURED` | 503 | `AUTH_FAILED` | Server misconfiguration: authentication is enforced but no API keys are configured. Operator action; clients cannot fix it. |
| `FORBIDDEN` | 403 | `ACCESS_DENIED` | The key is valid but its role may not call this endpoint, or the endpoint has no access rule and is denied by default. Do not retry. Ask for the right role. |
| `HTTPS_REQUIRED` | 403 | `ACCESS_DENIED` | Only with `HERMES_REQUIRE_HTTPS=true`: a trusted reverse proxy reported that the request reached it over plain `http`. Use `https://`. Do not retry the same URL. |
| `ACTOR_MISMATCH` | 403 | `ACCESS_DENIED` | A name in the body (`approver`, `reviewer`, `author`, `submitted_by`, `approved_by`) is not the authenticated caller's own name. Send your own name. |
| `RATE_LIMITED` | 429 | `RATE_LIMITED` | Too many requests (or too many failed authentications from one address). Wait `Retry-After` seconds. Repeated attack-shaped text or requests for paths that are not endpoints are answered with the same ordinary message; the event's `scope` (`probing`) is for the auditor only. |
| `PAYLOAD_TOO_LARGE` | 413 | `INPUT_REJECTED` | The body is larger than the server limit (default 262144 bytes). |
| `UNSUPPORTED_MEDIA_TYPE` | 415 | `INPUT_REJECTED` | A body was sent without `Content-Type: application/json`. |
| `VALIDATION_ERROR` | 422 | `INPUT_REJECTED` | The request does not match the schema (missing field, wrong type, too long, out of range, bad enum, invalid JSON), **or a text looks like a credential** (a key, token, password or connection string): then the `error.details` entry has `type: "secret_shape"` and the field in `loc`. Remove the credential and send again; if one was real, rotate it. See `error.details`. Fix the request; do not retry unchanged. |
| `BAD_REQUEST` | 400 | `INPUT_REJECTED` | The request is malformed at the HTTP level (for example an invalid `Content-Length`). |
| `IDEMPOTENCY_KEY_INVALID` | 400 | `IDEMPOTENCY_REJECTED` | `Idempotency-Key` is not 8-128 characters from `A-Z a-z 0-9 . _ : -`. |
| `IDEMPOTENCY_KEY_REQUIRED` | 400 | `IDEMPOTENCY_REJECTED` | This server requires an `Idempotency-Key` on every `POST` and none was sent. |
| `IDEMPOTENCY_KEY_REUSED` | 422 | `IDEMPOTENCY_REJECTED` | That key was already used for a *different* request (other URL, query or body). Use a new key for a new request. |
| `IDEMPOTENCY_IN_PROGRESS` | 409 | `IDEMPOTENCY_REJECTED` | A request with that key is still running. Retry after `Retry-After` with the same key. |
| `ROUTE_NOT_FOUND` | 404 | `REQUEST_REJECTED` | No such endpoint. (Only seen after authenticating: strangers get `AUTH_REQUIRED`.) |
| `METHOD_NOT_ALLOWED` | 405 | `REQUEST_REJECTED` | The endpoint exists but not for this HTTP method. |
| `NOT_FOUND` | 404 | `ACTION_REJECTED` | The product, draft, review, proposal, evidence or version does not exist. |
| `CONFLICT` | 409 | `ACTION_REJECTED` | The request conflicts with current state (for example a product with that name already exists). |
| `ALREADY_DECIDED` | 409 | `ACTION_REJECTED` | The draft, review or proposal was already approved or rejected. Decisions are final. |
| `STALE_VERSION` | 409 | `ACTION_REJECTED` | Someone approved another version first. The draft, review or analysis was based on an older version. Re-read the decision and start a new draft, review or analysis. |
| `EVIDENCE_BLOCKED` | 409 | `ACTION_REJECTED` | The attached evidence is `BLOCKED` (not comparable or invalid). There is no override: reject it and submit corrected evidence. |
| `WARNINGS_NOT_ACKNOWLEDGED` | 422 | `ACTION_REJECTED` | The evidence has warnings and approval needs `"acknowledge_warnings": true` (a real JSON boolean). |
| `INVALID_APPROVAL` | 422 | `ACTION_REJECTED` | The action is not acceptable as sent: wrong confirmation phrase (it must be exactly `APPROVE v<next version>`), a required name or field is empty or invalid, a revision is missing where one is required, or the recommendation is not approvable. |
| `PROPOSAL_REJECTED` | 422 | `ACTION_REJECTED` | The AI proposal failed the server's guardrails (it cited evidence that does not exist, or a revise/reverse proposal had no revised text) and was not stored. |
| `INVALID_INPUT` | 422 | `ACTION_REJECTED` | The values are well-formed but the domain refuses them. See the message. |
| `INTERNAL_ERROR` | 500 | `SERVER_ERROR` | An unexpected server error. Nothing about it is revealed to the client; quote `request_id` to the operator. Safe to retry only reads, or writes that carried an `Idempotency-Key`. |
| `UPSTREAM_UNAVAILABLE` | 503 | `SERVER_ERROR` | The AI service (the language model behind `POST /analyses/{id}/propose`) did not produce a proposal: it timed out (`HERMES_AI_TIMEOUT_SECONDS`, after `HERMES_AI_MAX_RETRIES` automatic retries), could not be reached, was rate limited or failing (then there is a `Retry-After`), **or** it declined, returned nothing usable or rejected the server's credentials (then retrying the same request will not help; no `Retry-After`). Nothing was stored and the `Idempotency-Key` is not used up, so the same request can be sent again. The `reason` (`timeout`, `connection`, `http_429`, `declined`, `output_withheld`, ...) is in the security event, never the provider's text. `output_withheld` means the server's own check refused the model's answer (it repeated a prompt, held a secret or an instruction, ...): the caller sees this same sentence whichever check it was. |
| `SERVICE_UNAVAILABLE` | 503 | `SERVER_ERROR` | A dependency (the database) is busy or unavailable, **or the server is shutting down and refuses new writes** (`POST`/`PUT`/`PATCH`/`DELETE`; reads are still served). Retry after `Retry-After`; a retry with the same `Idempotency-Key` is safe. A refusal while shutting down is expected, so it is not recorded as a security event. |

## Which status for which situation

* `401` means *who are you?* (retry with a valid key); `403` means *you may not* (retrying changes nothing).
* `404` is returned for things that do not exist, for reads, without being logged as a security event. A `404`
  on a write is logged.
* `409` means *the world is not in the state this request needs*; `422` means *this request, as written, is not
  acceptable*. A `409` can become acceptable later (the state changes); a `422` never does without changing the request.
* Authorisation is decided before the body is parsed, so an unauthorised caller never learns whether their body
  was valid.

## Retrying safely

| Situation | Safe to retry? |
|---|---|
| Any `GET` | Yes. |
| A `POST` that sent an `Idempotency-Key`, after a timeout or `5xx` | Yes, with the **same** key and body. You get the original answer back (`Idempotent-Replay: true`) and nothing is done twice. |
| A `POST` without a key, after a timeout | Not blindly: check state first (`GET`). Approve/reject are protected by the domain (a second attempt is `ALREADY_DECIDED`), but creating products, drafts and reviews can duplicate. |
| `429`, `IDEMPOTENCY_IN_PROGRESS`, `SERVICE_UNAVAILABLE` | Yes, after `Retry-After`. |
| `4xx` other than the above | No: the request needs to change. |

Only successful (`2xx`) responses are remembered for an idempotency key. A failed request releases the key so a
corrected request can reuse it.
