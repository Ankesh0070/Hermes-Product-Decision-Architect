# RAG security

For every project that stores documents and lets a model answer from them. RAG moves the trust boundary: the *documents* are now
an input channel to the model, written by people who are not your users' friends. Everything below follows from one rule:

> **Retrieved text is data from an author you do not control, shown to a model that cannot tell data from instructions.**

## 1. Where a RAG system is attacked

| Stage | Attack | Control in the baseline | Where it lives |
|---|---|---|---|
| Upload | a file that is not what it says (executable, archive, PDF with scripts) | type sniffing; refuse binaries and active PDFs | `rag.ingest.sniff`, `pdf_active_content` |
| Upload | text a human cannot see (CSS-hidden, comment, script, zero-size, off-screen, zero-width characters) | removed before indexing; screened *before* cleaning so the attempt is recorded | `rag.ingest.html_visible_text`, `ingest` |
| Upload | a poisoned passage ("ignore previous instructions...") | chunk quarantined, never retrieved, event recorded | `ingest`, `rag.retrieval.may_read` |
| Upload | payload split across a chunk boundary | neighbour-pair screening; otherwise the whole document is held | `ingest` |
| Upload | huge or endless documents | byte, character and chunk caps | `IngestPolicy` |
| Store | a document written into another tenant | tenant comes from the authenticated uploader, set by the server | `ingest(tenant_id=...)` |
| Retrieve | tenant A's query returns tenant B's chunk | server-side tenant filter applied last, **second check of every result**, violation is a critical event | `SecureRetriever` |
| Retrieve | caller smuggles a filter (`tenant_id`, `$or`, a raw query) | filter keys allow-listed (`doc_id`, `origin`); anything else is an error | `SecureRetriever` |
| Retrieve | cache returns another tenant's answer | cache key includes tenant and caller | `TenantCache` |
| Prompt | passage tries to close the data block and speak as the system | per-request marker; forged closing tags neutralised | `core.envelope`, `rag.context` |
| Prompt | passage planted with a valid-looking chunk id so the model cites it | rules text contains no valid id; unknown ids are stripped from the answer | `rag.context`, `rag.citations` |
| Answer | model cites something it was not given, or quotes something not in the passages | citation and quotation verification | `rag.citations` |
| Answer | model puts data in a link or image, or names an id/contact nobody gave it | links removed; novel identifiers flagged | `core.outputguard`, `rag.leakguard` |
| Answer | model repeats the prompt or a secret | output guard | `core.outputguard` |
| Always | someone asks "who else uploaded about X?" | answers come only from what this caller retrieved | by construction |

## 2. Ingestion

```python
chunks, report = ingest(data, tenant_id=principal.tenant_id, doc_id=new_doc_id(), declared_type=declared, source=title,
                        origin=UPLOADED, profile=PROFILE, log=log, correlation_id=rid, uploader_id=principal.id)
```

- **Origin.** `UPLOADED` is anything a user supplied: treated as hostile. `CURATED` is something an operator reviewed (a policy
  handbook an admin loaded): visible instruction-like text is *flagged, not held*, because a curated document may legitimately
  talk about instructions. Curated status never excuses *hidden* instructions, which are held regardless. Never let a user
  choose the origin: it is decided by the route and its permission (see `/curated-documents` in the reference app).
- **Quarantine is not deletion.** A held chunk is stored with `quarantined=True`, is never returned by the retriever and never
  reaches the model. A person can `review_release(chunk, reviewer_id=...)`: it returns a new chunk flagged `reviewed` and
  records `RAG_RELEASED` with the reviewer. Build a screen for it, or the held documents will pile up unread.
- **Types.** The declared type is only a hint. `sniff` looks at the bytes. PDFs are refused if their raw bytes contain active
  content markers (`/JavaScript`, `/Launch`, `/EmbeddedFile`, `/OpenAction`, `/XFA`, `/SubmitForm`...). The baseline ships **no PDF text
  extractor**: extract in a separate, resource-limited process, then pass the text in as `text/plain`. A PDF library is a large
  attack surface and a project should choose and sandbox it knowingly.
- **Size.** Defaults: 5 MB, 400,000 characters, 2,000 chunks. Screening is not free (docs/BASELINE.md section 4); do it in a
  worker, not in the request, for large files.
- **What the report tells you.** `IngestReport` says how many chunks were made and held, which categories fired, and which kinds
  of hidden content were removed. Show *the uploader* only "accepted" / "held for review" / "cannot be accepted": a detailed
  reason is an oracle for refining an attack.

## 3. Retrieval and tenant isolation

```python
retriever = SecureRetriever(backend, log=log, profile=PROFILE)
chunks = retriever.retrieve(Caller(principal.id, principal.tenant_id, principal.groups), query, k=5, correlation_id=rid)
```

The retriever is **fail-closed**: no caller, an unknown filter key, a missing tenant, or a backend that raises all produce
`RetrievalDenied` and an event (`INTERNAL_ERROR` for a backend failure), not results and not the store's error text. Then:

1. the filter `{"tenant_id": caller.tenant_id, ...allowed filters}` is built **by the server**, with the tenant last so nothing
   can override it;
2. the backend is asked for `k * over_fetch` results;
3. **every returned chunk is checked again** with `may_read` (not quarantined, same tenant, ACL allows). A chunk of another tenant is
   dropped and recorded as `RAG_TENANT_VIOLATION`, severity *critical*; a quarantined chunk or one the ACL refuses is dropped. This is what makes a backend that ignores the filter
   (a mis-configured index, a bug in an adapter) harmless instead of a breach. `retriever.violations` should stay 0 in
   production; alert on any increase;
4. duplicates are removed and `k` is applied.

What the baseline cannot do: decide *what a tenant is* in your project. Write that down in the threat model. Where the vector
store allows it, use **one collection or namespace per tenant** in addition to the filter, so that a missing filter returns
nothing instead of everything.

### Backend recipes (written, not run)

The baseline tests an in-memory backend only. Each recipe below is the shape of the adapter; **none was executed**, so test it
with `RagSecurityContract` and a leaky-backend test before relying on it.

| Store | How to enforce the tenant | Watch for |
|---|---|---|
| Chroma | one collection per tenant, or `where={"tenant_id": tenant}` on every query; store `tenant_id` in each chunk's metadata at ingest | `where` is skipped if you call `get` instead of `query`; metadata must be set at insert time |
| FAISS | one index per tenant; FAISS has no metadata filter | a shared index plus post-filtering returns fewer than `k` and leaks through timing/scores |
| pgvector | `WHERE tenant_id = :tenant` in the SQL, plus Postgres row-level security keyed to a session setting | an ORM helper that drops the `WHERE`; a pooled connection that keeps another tenant's setting |
| Pinecone / Qdrant / Weaviate | namespace (or collection or tenant feature) per tenant | the API key can reach every namespace: keep it server-side only |

Whatever the store, the adapter implements `search(query, *, k, filters) -> list[Chunk]` and returns `Chunk` objects that carry
`tenant_id`, so the second check has something to compare.

## 4. Context, answers and citations

`build_context` puts each surviving passage in the envelope with its chunk id and tells the model that passages are data. It
also detects **numeric conflicts** (two sources giving different figures for the same thing) and tells the model to say so,
because a poisoned passage often works by contradicting a real one.

The model is asked to cite passages as `[c_xxxxxxxxxxxx]`. Then the *server* checks:

- every cited id was retrieved for this request, otherwise the citation is removed and `CITATION_REJECTED` recorded;
- every quotation of eight or more words appears in a cited passage;
- with `require_citations`, an answer with no valid citation is replaced by the fixed refusal.

This proves the answer *points at* text the caller was allowed to see and that its quotations are real. **It does not prove the
answer is true or that the cited passage supports the sentence it is attached to.** For decisions that matter, a person reads
the cited passages (the console should show them), or a second model grades support, knowing a second model is also fallible.

`check_answer` (in `SecureRag`, strict by default) then catches identifiers the model could not have learned from this
caller's passages: a chunk id from another request, an e-mail address, a phone number, a long number or a URL that is in no
passage and not in the question. It is deliberately blunt: a legitimate answer containing a number it computed will be flagged
once in a while. Prefer a fixed refusal to a leak.

## 5. Data-leak prevention checklist

- [ ] The tenant of every chunk is set by the server at ingest and stored with the chunk.
- [ ] Every read goes through `SecureRetriever`; no code path queries the store directly.
- [ ] The vector store has a per-tenant collection/namespace/row-level rule *as well as* the filter.
- [ ] Caches (query, embedding, answer) are keyed with tenant and caller, or not used.
- [ ] Deleting a document deletes its chunks, its embeddings and any cached answers that cited it.
- [ ] The system prompt holds no secret and no tenant data.
- [ ] Logs and events hold ids and counts, never passages or questions (`events.summarize_input`).
- [ ] Answers are never streamed to the client before the output guard and leak guard have seen them.
- [ ] The provider's data retention settings are known and accepted by whoever owns the data.
- [ ] An administrator who can see everything uses a separate path with its own audit, not the tenant filter switched off.
- [ ] Evaluation and debugging notebooks do not read the production index with admin credentials and paste results into tickets.

## 6. What a project should test (the contract does most of it)

`RagSecurityContract` covers: tenant canaries in both directions across six phrasings, the model's own input log (nothing from
the other tenant), hostile documents (7 kinds), hidden HTML (7 kinds), refused file types, unauthenticated asking, prompt
extraction through a question. Add your own: your real file types, your real largest document, your ACL rules, deletion.

## 7. Known limits specific to RAG

- Quarantine depends on the screen recognising the attack; a poisoned passage the screen does not recognise reaches the model.
  That is why the answer is checked, the model has no tools in `SecureRag`, and its output cannot leave through a link.
- A document can be *true but hostile to a decision* (an out-of-date price list). The baseline cannot know. Provenance (`source`,
  `origin`, `seq`, `content_hash`) is recorded so a person can.
- Embeddings leak information about the text. Treat the vector store as being as sensitive as the documents.
- `ACL` support is per chunk (`acl` tuple of user or group ids). Sharing models more complex than that need the project's own check
  in `may_read`'s place; do not skip the second check.
