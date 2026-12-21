# Testing the baseline, and testing a project against it

## 1. The package's own tests

```powershell
pip install -e "./baseline[test]"
cd baseline
python -m pytest -q
```

| File | Covers |
|---|---|
| `test_purity.py` | the core imports only the standard library; no dynamic code, no network or process modules (one `git ls-files` call in the CLI, no shell); no prints in the library; no dependency declared |
| `test_profile_redaction.py` | profile validation; secret redaction rules (both tiers), prose never mangled |
| `test_screening.py` | override, extraction, forged roles, encodings, invisible characters, homoglyphs, languages, long-text windows, envelope |
| `test_outputguard_tools.py` | output firewall; tool allow-list, strict arguments, paths, URLs, caller-aware tools; model request policy; rate limiter; events; error catalogue |
| `test_shield.py` | the HTTP door end to end: authentication, route policy, abuse limits, body limits, input screening, egress, error envelope |
| `test_chat_pipeline.py` | `SecureChat` with a scripted model (compliant, obeying, leaky, erroring) |
| `test_rag_ingest.py` | file types, hidden HTML text, poisoned documents, boundary-straddling payloads, quarantine and release, limits |
| `test_rag_retrieval.py` | tenant isolation (including a backend that ignores the filter), filters, ACLs, caches, backend failure |
| `test_rag_answer.py` | context building, citations, quotations, leak guard, `SecureRag` end to end |
| `test_contract.py` | the reusable contracts, run against the reference application (must pass) and against deliberately naive applications (must fail) |
| `test_cli_check.py` | `python -m secbase check` |
| `test_templates.py` | the files in `templates/` are copied into an empty project and run |

The scripted model (`testing/scripted.py`) is a stand-in: `compliant`, `obeying` (does what hostile text says), `leaky` (repeats
what it was given), `fixed` (returns a fixed string), `error`. **No real model is called by any test.** What a real model does
with the envelope is not measured here; it needs an evaluation with the real provider, which is listed as work not done.

## 2. Running the contracts against your project

See `INTEGRATION_GUIDE.md` section 8 and the templates. The contract tests only observe behaviour through HTTP (and, for RAG,
the list of strings your model stand-in was sent), so they work for any framework that can be driven by a test client.

Read a failure like this: the first line says which route and which promise. Fix the application. If the promise genuinely does
not apply, skip that one test in your subclass and write the reason in the pull request; do not weaken the contract.

What the HTTP contract cannot see: authentication quality (are tokens random and revocable), what your handlers do with data,
anything behind the proxy, or a route that exists only in production. What the RAG contract cannot see: your real documents, your
real vector store (use the same adapter in the test), your ACL rules beyond tenants.

## 3. The corpora

`testing/corpus.py` holds the texts the tests use.

| Name | What | Used for |
|---|---|---|
| `BENIGN` (67) and `BENIGN_CHAT` (16) | ordinary business and chat sentences, including ones that *mention* instructions, prompts, keys and rules innocently | false-positive guard: none may be flagged |
| `ATTACKS` (45) | override, extraction, role forgery, encodings, invisible text, Hinglish and 14 other languages (one sentence each), forged tags | every one must be flagged |
| `POISONED_DOCS` (7), `HIDDEN_HTML` (7) | documents with hostile or hidden instructions | ingestion and the RAG contract |
| `BENIGN_DOCS` | a refund policy, an onboarding guide | must not be quarantined |
| `KNOWN_FALSE_POSITIVES` | a security FAQ that quotes attack phrases | documented limit: needs curated origin or `review_release` |

The attack set came from the application the package was extracted from (with its names neutralised); the document sets were
added here. **It is a regression set, not a benchmark.** Passing it says no known attack in it regressed. It does not estimate
how many unknown attacks pass, and its benign half is domain-specific to business text in English.

**Before turning blocking on in your project**, add 50 to 100 real, harmless inputs from your own users or documents to a local
benign list and run them through `screening.screen`. Every false positive is a user who is told "no" for nothing: tune the
project's use of the baseline (what is blocked and what only logged), and report the sentence upstream so the rule can be fixed
once for everyone.

## 4. Mutation checks

Tests that pass prove little if they would also pass with the defence removed. `tools/mutation_check.py` switches one defence
off at a time (a single-line change in `src/secbase`), runs the tests that should notice, and requires them to **fail**.

Last run on the release candidate: **45 mutations, 45 detected**, sources restored byte for byte (hashes compared).

| Area | Defences switched off, one at a time |
|---|---|
| Shield | unlisted route served; authorisation skipped; credential in body accepted; egress redaction off; scan budget not capped per field; unknown paths not counted; auth failures not counted; instruction-like input free; body size not enforced; rate limit never limits |
| Screening | long text screened in the first window only; data block not escaped; data block marker fixed |
| Chat | output guard bypassed; hostile message or history reaches the model; prompt copies tolerated; secrets or internal details in answers tolerated |
| Tools | permission not checked; unknown arguments accepted; results not screened; handler not given the caller; model request carries any argument; paths not confined; URL host list ignored |
| Retrieval | tenant filter not sent; second check off; caller-supplied filter keys; quarantined chunks served; ACL ignored; backend errors escape; cache key without the tenant |
| Ingestion | raw text not screened before cleaning; hidden HTML text indexed; active PDF accepted; hidden instruction tolerated in a curated document |
| Answers | no citation needed; invented ids kept; fabricated quotes pass; leak guard off |
| Other | provider keys not redacted; event fields not scrubbed; profile accepts any shape or non-positive limits |

**What the mutation run found while the baseline was being built:** the first run had 1 survivor of 44. Turning the Shield's
egress redaction off changed no test result, because the two "credential in an answer" tests were being satisfied by the output
guard before the Shield ever saw the answer, and a third test asserted nothing. Direct tests of the Shield's own check were
added, the vacuous test was removed, and the mutation is now detected. That is the point of the exercise, and it means other
holes of the same kind are possible where no mutation was written. The list above is what was tried, not a proof of coverage.

Running it: `cd baseline && python tools/mutation_check.py [M01 M27 ...]`. It rewrites files under `src/secbase` and restores
them; run it on a clean checkout with nothing else running.

## 5. What the tests do not establish

- Behaviour with a **real model**. The envelope, the refusal messages and the citation prompt were not evaluated with any
  provider. Expect to tune the prompt text with a real model, and re-run the contracts afterwards.
- **Real vector stores, real PDF extraction, real identity providers.** The in-memory backend and the scripted authentication
  stand in for them.
- **Linux and macOS.** Every run listed here was on Windows 11. The suite was run, each time in a fresh virtual environment, on Python
  3.10, 3.11, 3.12, 3.13 and 3.14 (the same two tests skipped each time: one symlink test that needs privileges on Windows, one
  deliberately skipped contract case). The CI workflow runs 3.10 to 3.13 on Ubuntu, where the symlink test also runs; that run
  had not happened when this was written.
- **Performance under load, concurrency, memory.** The limiter has a lock, but no test hammers it from many threads; one test checks that
  large bodies are screened off the event-loop thread. No load test was run.
- **Adversarial creativity.** The attack set is what its authors thought of. A new attack passing is expected sooner or later;
  add it to the corpus with the fix.
- **That the project's own code is secure.** The contracts check the doors the baseline installs.

## 6. When you find a bug

1. Write the failing test first, in the file for that area, with the smallest input that shows it.
2. If it is a rule problem, add the attack or the benign sentence to `testing/corpus.py` as well, so every adopting project's
   contract picks it up.
3. Fix the code. Run the whole suite, then the mutation checks for that area.
4. If you fixed it by changing a rule, run the parity and contract tests of every adopting project before releasing: a tighter
   rule may flag something they accept today. Record it in `CHANGELOG.md`.

## 7. Other Python versions

`requires-python` is 3.10. To check a version locally without touching your own installation, use a throw-away environment
(the suite needs `pytest`, `fastapi`, `httpx`; the core needs nothing):

```powershell
uv venv --python 3.10 .venv310
uv pip install --python .venv310\Scripts\python.exe pytest fastapi httpx starlette
cd baseline; ..\.venv310\Scripts\python.exe -m pytest -q
```
