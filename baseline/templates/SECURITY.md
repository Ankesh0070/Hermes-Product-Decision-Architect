# Security policy

> Template. Replace everything in `<angle brackets>`, delete the lines that do not apply, and keep the sections that do. A security
> policy that promises more than the application does is worse than none: only list what the tests in this repository check.

## Reporting a vulnerability

Please report security problems privately to `<security contact, e.g. a group mailbox>`; do not open a public issue.
Include what you did, what you expected and what happened. We acknowledge a report within `<2>` working days and tell you what
we decided within `<10>`. We do not take legal action against good-faith research that stays inside `<scope below>` and does not
read, change or destroy other people's data.

**In scope:** `<the production host(s), the API, the console>`  
**Out of scope:** `<third-party services, denial-of-service by volume, social engineering>`

## What this application does for security

Each line names the control and the test that checks it. Remove a line if you cannot point at a test.

| Area | Control | Checked by |
|---|---|---|
| Access | Every route has an entry in the policy table; a route without one is refused; permissions come from the caller's role | `tests/test_security_http.py`, `tests/test_policy_parity.py` |
| Secrets | Credential-shaped text is refused on input, redacted in logs and in answers; no secret is stored in the repository | `tests/test_security_http.py`, `python -m secbase check` in CI |
| Errors | Callers see a fixed error shape and a request id; never an exception, path, query or prompt | `tests/test_security_http.py` |
| Abuse | Per-caller rate limits; a small separate allowance for probing and attack-shaped input | `tests/test_security_http.py` |
| AI input | Untrusted text reaches the model only as quoted data; instruction-like text is withheld or flagged | `<tests>` |
| AI output | The model's answer is checked for repeated prompts, secrets, internal details and data-carrying links before anyone sees it | `<tests>` |
| AI tools | The model can call only the tools registered in code, with strictly checked arguments, under the caller's own permissions | `<tests>` |
| Documents (RAG) | Uploads are type-checked and screened; hostile chunks are held; retrieval is filtered by the caller's tenant on the server and checked again; answers must cite what was retrieved | `tests/test_security_rag.py` |
| Audit | Security events are recorded with a request id, never with the text that triggered them | `<tests>` |

## What this application does not do

Be specific; it is the part a reader needs most.

- `<Rate limits are kept in each process: with N workers the effective limit is N times higher.>`
- `<Streaming answers are not buffered, so they are not checked by the egress filter.>`
- `<The detector for prompt injection is heuristic: a new phrasing can pass. That is why the model has no secrets and no tools beyond the allow-list, and why its answer is checked afterwards.>`
- `<No model is guaranteed to follow its instructions; nothing here depends on it doing so.>`
- `<Data is not encrypted at rest by the application; the host's disk encryption is relied on.>`

## Supported versions

`<Only the latest release receives security fixes.>`

## Dependencies

`<Dependencies are pinned and scanned by <tool> on every pull request; a critical advisory blocks the release.>`
