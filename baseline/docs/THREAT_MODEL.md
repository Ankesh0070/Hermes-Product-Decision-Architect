# Generic threat model

This is the model the baseline answers. A project starts from it, then writes its own (`templates/THREAT_MODEL_TEMPLATE.md`):
the generic model cannot know your assets, your tenants or what your model is allowed to decide.

## 1. System shape assumed

```
 client ──HTTP──> [ Shield: policy, auth, limits, screening, egress ] ──> application handlers
                                                                              │
                          ┌───────────────────────────────────────────────────┼───────────────────────────┐
                          ▼                                                   ▼                           ▼
              SecureChat / SecureRag ──> model provider            ToolRunner ──> tools            SecureRetriever ──> store
                 (screen, envelope, output guard)                 (allow-list, strict args)       (tenant filter, 2nd check)
                          ▲                                                                               ▲
                 documents ──> ingest (type, hidden text, screen, quarantine) ────────────────────────────┘
```

Trust levels: the **server's own code and configuration** are trusted. The **authenticated caller** is trusted only for what
their role allows. **Everything else is untrusted data**: request bodies, client-supplied history, uploaded documents, tool
results, and every word the model produces.

## 2. Assets

1. Other tenants' and other users' data (documents, records, conversation).
2. Credentials: provider API keys, database passwords, tokens, signing keys.
3. The integrity of what the system decides, stores or does on the model's say-so.
4. Availability and spend (the provider bills per token).
5. The system prompt and rule set: **low value by design**; assume they leak.
6. The audit trail.

## 3. Actors

| Actor | Capability |
|---|---|
| Anonymous | reaches public routes and the login/credential checks; can guess paths |
| Authenticated user | has a role in a tenant; can send text, upload documents, ask questions |
| Document author | anyone whose text will be indexed: a user, a customer, a crawled website, an e-mail sender |
| Third-party content | tool results, fetched pages, API responses |
| Malicious insider | holds a legitimate low-privilege account, or a leaked credential |
| Curious operator | can read logs and dashboards: they must not be able to read secrets or user content there |

Out of scope for the baseline: an attacker with code execution on the server, a compromised provider or dependency, physical
access, and the social engineering of your staff.

## 4. Threats, controls, evidence, residual risk

`HTTP` = `HttpSecurityContract`, `RAG` = `RagSecurityContract`, otherwise a test file of the package.

| # | Threat | Control | Evidence | Residual risk |
|---|---|---|---|---|
| T1 | Request to a route that should be closed (forgotten, new, debug, docs) | default-deny policy table; unlisted routes refused; docs off | HTTP, `test_shield` | a route listed with too weak a permission: review the table |
| T2 | Privilege escalation by role mix-up | permission checked from the principal on every request; roles ordered in contract | HTTP | the project's own role design |
| T3 | Credential in input (pasted key, token, connection string) | refused at the door, never echoed, never logged | HTTP, `test_profile_redaction` | a secret with no recognisable shape |
| T4 | Credential or internal detail in output or logs | egress redaction; output guard; event scrubbing; error catalogue | HTTP, `test_shield`, `test_outputguard_tools` | free-text secrets in the project's own log lines |
| T5 | Error messages reveal internals | nine fixed messages, request id only | HTTP | the project's own exception handlers |
| T6 | Endpoint discovery and brute force | probing allowance, 404 for unknown, auth failure limit, events | HTTP | per-process limiter; a distributed prober |
| T7 | Cost and denial of service (big bodies, floods, long text) | body size, field caps, scan budget, per-principal limits | `test_shield`, HTTP | per-process limits; volume attacks belong to the gateway; **provider spend caps are the project's** |
| T8 | Direct prompt injection in a user message | screening; withheld from the model; flagged event; envelope | `test_screening`, `test_chat_pipeline` | heuristic: novel phrasings pass (see T10, T11 for the backstop) |
| T9 | Injection through conversation history the client supplies | history treated as data with role labels; screened; truncated | `test_chat_pipeline` | none known beyond T8 |
| T10 | Injected model tries to leak the prompt, a secret or internals | no secret in the prompt; output guard: marker, shingles, secret/internal rules | `test_outputguard_tools`, `test_chat_pipeline` | paraphrased prompt text may pass; the prompt is assumed public |
| T11 | Injected model tries to act (call tools, change data) | model request carries no tools unless decided; registry closed; caller's permission; strict args; handler gets the caller | `test_outputguard_tools` | a tool the project chooses to add: its own review |
| T12 | Tool abuse (path escape, SSRF, argument smuggling) | `confine_path`, `check_url` (hosts, schemes, public addresses), unknown arguments denied, results redacted and screened | `test_outputguard_tools` | DNS rebinding between check and fetch if the project fetches itself |
| T13 | Poisoned document (instruction in the text) | ingestion screening, quarantine, never retrieved or shown to the model | `test_rag_ingest`, RAG | unrecognised phrasing reaches the model: T10/T11 backstop |
| T14 | Hidden text (CSS, comment, script, zero-width) | removed; screened before cleaning; hidden instruction holds even curated documents | `test_rag_ingest`, RAG | formats not handled (PDF text, DOCX, images with text): not offered by the baseline |
| T15 | Hostile files (executable, archive, PDF with scripts) | sniffing, refusal, no extractor shipped | `test_rag_ingest`, RAG | the project's own extractor |
| T16 | Cross-tenant retrieval | server filter, second check, critical event, per-tenant cache keys | `test_rag_retrieval`, RAG | a data model with no tenant; a backend adapter that returns chunks without tenant ids |
| T17 | Fake citations, fabricated quotes | citation verification | `test_rag_answer` | a real citation attached to a false sentence |
| T18 | Data exfiltration through the answer (links, images, new identifiers) | links/images removed; novel identifiers flagged; strict leak mode | `test_rag_answer`, RAG | covert encodings in plain words |
| T19 | Poisoning by contradiction (a document that disagrees with the truth) | numeric conflict surfacing; provenance recorded | `test_rag_answer` | a plausible falsehood: needs human review |
| T20 | Secrets or source shipped by mistake | `secbase check` in CI | `test_cli_check` | a secret with no recognisable shape |
| T21 | The security code itself regresses | contract tests, purity test, parity test, mutation checks (TESTING.md) | CI | the tests only cover what they were written for |

## 5. The honest summary

Controls T1 to T7, T20 are **deterministic**: they either hold or the contract test fails. Controls T8, T13, T14 are
**heuristic**: they stop the common and the documented, not the novel. Controls T10, T11, T16, T18 are the **backstops**
that make a passed attack uninteresting: nothing valuable in the prompt, few powers, tenant checks that do not depend on the
model, an answer that is checked on the way out. A project that gives its model sensitive data in the prompt, or write access to
important systems, has removed the backstops and should not rely on the heuristics.

## 6. Assumptions that must hold

- The authentication in front of the shield is sound (tokens are random, expire, can be revoked).
- The reverse proxy sets the client address headers correctly and strips ones the client sent, and the server trusts them from that proxy only.
- Secrets are in a secret manager or environment, not in the repository (checked) or the image.
- The provider's account has spend limits and the key is scoped to what the project uses.
- Dependencies are patched. The baseline does not scan them.
