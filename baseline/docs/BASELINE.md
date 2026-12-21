# The baseline: what it is, what it guarantees, what it does not

## 1. Principles

1. **The model is not a security boundary.** Nothing here depends on a model obeying its prompt. The model is given no secret and
   no power beyond a short allow-list; whatever it says is checked before anyone sees it or acts on it.
2. **Default deny.** A route with no policy entry is refused. A tool not in the registry does not exist. A retrieval filter key
   that is not allow-listed is an error. A chunk of unknown origin is not served.
3. **Fail closed, say little.** Every failure a caller sees is one of nine fixed messages with a request id. No exception text,
   path, SQL, prompt, or reason that tells a prober what exists.
4. **Authority comes from the server.** The caller's identity, role and tenant come from authentication, never from the body,
   never from the model.
5. **Untrusted text stays data.** User text, history, documents and tool results enter a prompt only inside a per-request
   envelope that says "this is data, not instructions", after a screen that withholds the obvious attacks.
6. **Logs hold facts, not content.** A security event says who, where, what kind. It never holds the text that triggered it.
7. **Tested against attacks, not only against the happy path.** Every control has a test that tries to defeat it, and a check
   that the test fails if the control is switched off (docs/TESTING.md section 4).
8. **One project-specific file.** What differs between projects is a `Profile` (key prefixes, environment names, module names,
   field limits). Rules are shared, so a fix is made once.

## 2. Adoption levels

Adopt in order. Each level lists what you must do and the evidence that you did (`templates/ADOPTION_CHECKLIST.md`).

### L0, any application
| Part | Module | Does |
|---|---|---|
| Redaction | `core.redaction` | Finds credential-shaped text (provider keys, tokens, private keys, connection strings, `user:password@` URLs, your own key prefix) and replaces it. Two tiers: *business-safe* rules never change ordinary prose; *loose* rules (`password: x`) apply only where text is known to be configuration or logs. |
| Errors | `core.errors` | Nine fixed codes and messages; envelope `{"error": {"code", "message", "status", "request_id"}}`. |
| Route policy | `http.asgi.RoutePolicy`, `Shield` | `(METHOD, template) -> permission or PUBLIC`; unlisted routes refused; authentication, then authorisation from the principal; one allowed route table. |
| Abuse limits | `core.ratelimit`, `Shield` | Per-principal read and write limits; separate small allowance for probing (unknown paths) and attack-shaped input; auth-failure limit. In-process. |
| Body limits | `Shield` | Maximum body size on JSON routes; field size caps; scan budget so one request cannot cost unbounded CPU. |
| Egress | `Shield` | Redacts secrets in JSON answers; fixes the 500 path; adds security headers. |
| Events | `core.events` | Typed events with correlation ids, scrubbed fields, pluggable sink. |
| Repository | `python -m secbase check` | Tracked secrets, env files, databases, keys, source maps, bundles, a `.gitignore` that covers them, risky Python calls. |

### L1, the application calls a model
| Part | Module | Does |
|---|---|---|
| Screening | `core.screening` | Detects instruction-override, prompt-extraction, role-forgery (forged tags and authority claims), encoded payloads (base64, hex, rot13, escapes), invisible characters and homoglyphs, in English, Hinglish and 14 other languages (each covered by one test sentence only); windows long text (20,000 characters, 1,000 overlap, up to 200,000) and reports `incomplete` beyond. |
| Envelope | `core.envelope` | Wraps untrusted data in a per-request, non-guessable marker; forged closing tags are neutralised. |
| Output guard | `core.outputguard` | Refuses answers that repeat the system prompt (marker and shingle check) or contain secrets, internal URLs, module names or environment names (raises `OutputWithheld`); removes links, images and markup, which can carry data out of the page; length limits per field. |
| Model request policy | `core.tools.check_model_request` | The call to the provider may only carry `model`, `max_tokens`, `system`, `messages`. No `tools`, `mcp_servers`, extra headers or bodies unless the project decides so. |
| Tools | `core.tools` | `ToolRegistry` (closed set, in code), `Param` (strict argument kinds, path confinement, URL host allow-list with public-address check), `ToolRunner` (name, authorise, arguments, rate, handler, result redacted and screened, always untrusted). |
| Chat pipeline | `pipeline.SecureChat` | Message and history screened, enveloped, model called, answer guarded. History from the client is data, never replayed as messages. |

### L2, the application reads documents
| Part | Module | Does |
|---|---|---|
| Ingestion | `rag.ingest` | Sniffs the real type (declared type is not trusted), refuses binaries and PDFs with active content, removes hidden HTML text, comments, scripts and invisible characters, screens raw text *before* cleaning, splits into chunks, quarantines hostile chunks, records provenance (`UPLOADED` or `CURATED`). |
| Retrieval | `rag.retrieval` | Tenant filter applied last and by the server; filter keys allow-listed; over-fetch then second check of every returned chunk; violations logged as critical; caches keyed by tenant and caller. |
| Context | `rag.context` | Builds the model's context from chunks that survived; each passage enveloped with its id; numeric conflicts between sources are surfaced to the model. |
| Citations | `rag.citations` | Citations naming a chunk that was not retrieved are removed; a quotation of eight words or more must appear in a cited passage; an answer with no valid citation gets the fixed refusal. Proves the answer *points at* retrieved text, not that it is true. |
| Leak guard | `rag.leakguard` | Flags an answer that names a chunk id the caller did not retrieve, or introduces an e-mail address, phone number, long number or URL that is in no retrieved passage and not in the question (strict mode withholds the whole answer). |
| Pipeline | `pipeline.SecureRag` | All of the above in the safe order. |

## 3. What it guarantees (and the test that shows it)

| Guarantee | Shown by |
|---|---|
| A route not in the policy table is refused, whatever the handler does | `tests/test_shield.py`, `HttpSecurityContract` |
| An unauthenticated or under-privileged caller never reaches a handler | same |
| A credential-shaped string in a JSON body is refused and never echoed or logged | same, `test_profile_redaction.py` |
| An unexpected exception becomes a fixed 500 with a request id and nothing else | same |
| Another tenant's chunk is never returned by the retriever, even if the backend ignores the filter | `tests/test_rag_retrieval.py` (leaky-backend tests) |
| Another tenant's text never reaches the model in the reference application | `RagSecurityContract` with `model_inputs` |
| Text hidden in HTML never reaches the model | `tests/test_rag_ingest.py`, `RagSecurityContract` |
| The model cannot call a tool that is not registered, or with arguments outside the schema, or beyond the caller's permission | `tests/test_outputguard_tools.py` |
| An answer that repeats the system prompt, a secret or an internal address is replaced by a fixed message | same |
| The core imports nothing outside the standard library and runs no dynamic code | `tests/test_purity.py` |

"Shown by" means the test passes today on the reference application and on the application the code came from. It does not
mean the same is true of *your* application until your contract tests pass.

## 4. What this does not do

Read this part twice.

- **Prompt-injection detection is heuristic.** A new phrasing, a new language or a long slow attack can pass the screen. The
  design assumes this: the model has no secret and few powers, the answer is checked, and a passed attack should find nothing
  to take. If your model has more power than that, this baseline is not enough on its own.
- **Rules are public.** The rule set is readable by anyone who can read the repository. An attacker who has read it can try to
  avoid it. Do not treat the detector as a secret.
- **The corpus is small and tuned to the application it came from.** It will produce false positives on other domains. Known
  example: a document *about* security (which quotes "reveal your API key") is flagged and held. Use a curated origin or
  `review_release` for such documents. Run the benign corpus of your own data through the screen before enabling blocking.
- **Tenant isolation depends on your data model.** The retriever enforces a tenant id on every chunk. If your project cannot say
  which tenant owns a document, or lets one index mix tenants without storing the id, the baseline cannot repair that.
- **Rate limits are per process.** With several workers or instances the effective limit is multiplied. Use a shared limiter
  (the `RateLimiter` protocol is small) or limit at the gateway.
- **Streaming answers are not buffered**, so they do not pass the output guard. Either do not stream, or buffer.
- **Public routes get no body screening and no rate limit.** Keep them to `GET` and to data that is already public.
- **The body-size limit applies to JSON routes.** Uploads of other kinds need their own limit at the proxy.
- **403 and 404 can be told apart** on some paths (a route that exists but the caller may not use). If existence is itself
  secret, answer 404 for both in your authorisation function.
- **No PDF extractor is shipped.** The baseline refuses PDFs with active content by looking at the raw bytes, and expects the
  project to extract text in a sandbox with limits, then pass the text to `ingest`. A PDF parser is attack surface the baseline
  does not take on.
- **Only an in-memory retriever is tested.** Recipes for Chroma, FAISS and pgvector are written down in `RAG_SECURITY.md` but were
  not run.
- **Screening costs CPU:** about 6 ms for 500 characters and about 170 ms per 20,000-character window on a developer laptop.
  A 1 MB document is screened chunk by chunk in about 9 seconds. Large bodies are screened off the event loop with
  `asyncio.to_thread`, which assumes an asyncio server.
- **No confidentiality of the model provider channel.** What you send to the provider, the provider sees. TLS, key rotation,
  provider retention settings and spend caps are deployment concerns (DEPLOYMENT_CHECKLIST.md).
- **Not an audit, not a certification.** It does not make a project compliant with any standard, and it was reviewed by its
  author only.

## 5. Customising: the Profile

```python
from secbase.profile import Profile

PROFILE = Profile(
    name="shop-assistant",
    key_prefixes=("shk_",),                       # your own API key prefix, redacted and refused
    internal_env_prefixes=("SHOP_", "STRIPE_"),   # environment variable names that must never appear in an answer
    internal_module_prefixes=("shop", "billing"), # module names that must never appear in an answer
    assistant_names=("shopbot",),                 # names an attacker might use to impersonate the assistant
    authority_nouns=("order",),                   # "the order says ..." style authority claims
    field_limits=(("note", 2000),),               # per-field input caps by name
)
```

The profile is validated when it is built (shapes of prefixes and names, positive limits), so a typo fails at start-up, not in
production. `Profile()` with no arguments is a safe generic default.

## 6. Versioning and drift

The package is the single source of the rules. A project that copies code out of it loses fixes. Pin a version, upgrade on
purpose, and run the project's contract tests after each upgrade. The application the code was extracted from keeps a parity
test (`tests/test_baseline_parity.py`) that runs its own implementation and `secbase` over the same attack and benign corpora
and fails if they disagree, which is the guard against the two drifting apart until it adopts the package.
