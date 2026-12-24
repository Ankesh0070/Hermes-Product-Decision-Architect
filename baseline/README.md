# secbase: a reusable security baseline for LLM and RAG applications

`secbase` is a small Python package of security controls that were first built and tested inside one application (a decision
agent that calls Claude once, behind a FastAPI service) and then separated from it, so that other projects can use the same
controls and the same tests instead of rebuilding them.

It is **a baseline, not a guarantee**. It removes the common, avoidable mistakes (a forgotten route, a secret in a log, a model that
is handed a tool it should not have, one tenant reading another tenant's document) and it gives each project tests that
prove those mistakes are absent *in that project*. It does not make a model safe, and it does not replace a review of the
project's own data model. Read [docs/BASELINE.md](docs/BASELINE.md) section 4 ("What this does not do") before relying on it.

## Status

Version 0.1.0, first release. Verified on the application it was extracted from and on a small reference application in this
repository. **It has not yet been adopted by any other project.** No test calls a real model; a scripted one stands in. The only
live use so far is a small smoke run on 2026-12-24 of an agent loop in this repository that is built on this package, against
two hosted models. It did not set out to test these controls. Treat the first adoption as the real test of the design.

## What you get

| Level | For | Provided |
|---|---|---|
| **L0** | any application | secret redaction, safe error envelope, default-deny route policy, security headers, rate limits, probing throttle, audit events, `python -m secbase check` for the repository |
| **L1** | an application that calls a model | + prompt-injection screening, untrusted-data envelope, output firewall, tool allow-list with strict arguments, model-request policy |
| **L2** | an application that reads documents (RAG) | + ingestion screening and quarantine, hidden-text removal, server-side tenant filtering with a second check, citation verification, answer leak guard |

The core uses the **Python standard library only** and runs on Python 3.10 and later. The HTTP adapter needs `starlette` (extra
`asgi`); the reusable tests need `pytest`, and the reference application needs `fastapi` (extra `test`).

## Quick start

```powershell
pip install ./baseline                 # core only, no dependencies
pip install "./baseline[asgi]"         # + the Starlette/FastAPI adapter
pip install "./baseline[test]"         # + pytest, FastAPI, httpx for the contract tests
python -m secbase check .              # repository checks: secrets, tracked env/db/map files, risky code
```

Then follow [docs/INTEGRATION_GUIDE.md](docs/INTEGRATION_GUIDE.md). The shortest useful adoption is L0 (about a day): put the
`Shield` in front of the application, write one policy table, run the HTTP contract test and `secbase check` in CI.

## Documents

| Read | When |
|---|---|
| [docs/BASELINE.md](docs/BASELINE.md) | first: what each part does, and what it guarantees and does not |
| [docs/INTEGRATION_GUIDE.md](docs/INTEGRATION_GUIDE.md) | wiring it into a project, with code |
| [docs/CONFIG.md](docs/CONFIG.md) | describing a project in one JSON file (`secbase init`, `secbase validate-config`), every setting, the overrides |
| [docs/RAG_SECURITY.md](docs/RAG_SECURITY.md) | any project that stores or retrieves documents |
| [docs/THREAT_MODEL.md](docs/THREAT_MODEL.md) | the generic threat model the controls answer |
| [docs/DEPLOYMENT_CHECKLIST.md](docs/DEPLOYMENT_CHECKLIST.md) | before the first production use |
| [docs/TESTING.md](docs/TESTING.md) | what the tests prove, what they cannot, how to extend them |
| [templates/](templates/) | `SECURITY.md`, threat model, adoption checklist, test and CI templates to copy |

## Layout

```
src/secbase/
  profile.py            what is specific to a project (key prefixes, env names, field limits); everything else is generic
  core/                 redaction, screening, envelope, outputguard, tools, ratelimit, events, errors      (stdlib only)
  http/                 ASGI Shield, route discovery, Starlette route table helpers                          (needs starlette)
  rag/                  chunks, ingest, retrieval, context, citations, leakguard                              (stdlib only)
  pipeline.py           SecureChat and SecureRag: the parts above wired in the safe order
  testing/              attack corpus, scripted model, reference application, reusable contract tests
  cli/check.py          python -m secbase check
templates/              files an adopting project copies
tests/                  the package's own tests
```

## Licence

Apache License 2.0: see [LICENSE](LICENSE). It applies to everything in this folder. The text is the standard, unmodified one; no
copyright-holder line has been filled in, because that is the owner's to state (add a `NOTICE` file or file headers if you want one).
