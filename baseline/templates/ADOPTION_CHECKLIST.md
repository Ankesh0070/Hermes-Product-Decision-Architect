# Adoption checklist

Copy this into the project's repository (as `docs/SECURITY_ADOPTION.md`) and tick items **only** when the evidence column is true.
The levels build on each other; do not skip one. A project that has no model and no documents stops at L0 and is done.

Project: `<name>` · Baseline version: `<0.1.0>` · Started: `<date>` · Owner: `<person>`

## L0 · any application (no model needed)

| Done | Step | Evidence |
|---|---|---|
| [ ] | `python -m secbase check . --key-prefix <yours>` runs in CI and is green | CI link |
| [ ] | `.gitignore` covers `.env`, database files, keys; no such file is tracked | `secbase check` output |
| [ ] | Every route is in one policy table (`RoutePolicy`) and a test fails when a route has none | `test_policy_parity.py` |
| [ ] | The Shield is the outermost middleware; `authenticate` and `authorize` are wired to the real auth | `test_security_http.py` passes against the real app factory |
| [ ] | In production: docs/OpenAPI off, debug off, CORS an explicit list, auth cannot be switched off by a default | startup test or `docs/DEPLOYMENT_CHECKLIST.md` item 1-4 |
| [ ] | Errors are the fixed envelope; the 500 path is tested with a route that raises | `test_security_http.py::test_an_unexpected_exception_is_a_fixed_500` |
| [ ] | Logs and security events go through `SecurityLog` (scrubbed); nothing logs request bodies | grep of the code + test |
| [ ] | Rate limits set; you know whether you run more than one process (then the limiter is per process) | settings + note in the threat model |
| [ ] | `SECURITY.md` and `THREAT_MODEL.md` written from the templates | files in the repository |

## L1 · the application calls a model

| Done | Step | Evidence |
|---|---|---|
| [ ] | One function wraps the provider call; `check_model_request` is applied inside it; no `tools`, `mcp_servers` or extra headers unless decided | the function + test |
| [ ] | User text, history and tool results enter the prompt only through `envelope.render` (never string-concatenated into the system prompt) | grep: no f-string builds a prompt from input |
| [ ] | Client-supplied conversation history is treated as data (roles are labels), never replayed as messages | `SecureChat` or equivalent test |
| [ ] | `OutputGuard` checks every answer before it is stored, shown or acted on; a refusal returns one fixed message | test with the `obeying` scripted model |
| [ ] | A `Profile` describes the project's key prefix, env names, module names, field limits | `profile.py` in the project |
| [ ] | The model is given no secret; the system prompt is assumed public | review of the prompt |
| [ ] | Tools: a `ToolRegistry` in code (empty if none); every tool has a permission, strict `Param`s, `confine_path`/`check_url` where relevant; results are redacted and screened | tests for each tool: unknown tool, unknown argument, path escape, hostile output |
| [ ] | The provider's spend is capped at the provider and per caller in the application | provider settings + limiter |
| [ ] | Failure of the provider returns the fixed fallback and a security event, never the provider's text | `ScriptedModel("error")` test |

## L2 · the application reads documents (RAG)

| Done | Step | Evidence |
|---|---|---|
| [ ] | All ingestion goes through `ingest()`; no second path writes to the index | grep + test |
| [ ] | The tenant of a document is the authenticated uploader's, set by the server | test: a document naming another tenant |
| [ ] | `SecureRetriever` is the only way the application reads the index; the backend honours `filters["tenant_id"]`; the second check exists | `test_security_rag.py`, a leaky-backend test against your backend |
| [ ] | One index (or namespace) per tenant where the vector store allows it | store configuration |
| [ ] | Caches (retrieval, answers, embeddings of queries) are keyed with the tenant and the caller | `TenantCache` or equivalent test |
| [ ] | Retrieved text reaches the model only through `build_context`; answers pass `verify_answer` and `check_answer` | `SecureRag` or equivalent test |
| [ ] | A person can see quarantined documents and release or delete them; releases are recorded | review screen + `RAG_RELEASED` events |
| [ ] | PDF (or other binary) extraction runs in a sandbox with limits, or is not offered | design note |
| [ ] | Deleting a document deletes its chunks and embeddings and its cached answers | test |

## Before first production use

| Done | Step | Evidence |
|---|---|---|
| [ ] | `docs/DEPLOYMENT_CHECKLIST.md` completed | the filled copy |
| [ ] | Someone other than the author tried the abuse cases in the threat model | notes |
| [ ] | Alerts exist for `RAG_TENANT_VIOLATION`, `AUTHZ_DENIED` bursts, `INTERNAL_ERROR` bursts, `OUTPUT_WITHHELD` rate | alert rules |
| [ ] | The owner knows how to rotate every credential and has done it once | runbook |
