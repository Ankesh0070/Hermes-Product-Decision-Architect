# Threat model: `<project name>`

> Template. Fill it in one sitting with whoever built the system. A threat model that nobody has read is decoration; one page that
> the team has argued over is worth more than twenty that were generated. Keep the rows that apply, add the ones that do not
> appear here, and write "accepted" with a reason where you choose not to defend.
> The generic model this extends is in `docs/THREAT_MODEL.md`.

## 1. What the system is

One paragraph: who uses it, what it decides or produces, what the model is given and what it can do.

- **Users and roles:** `<viewer, analyst, admin ...>`
- **Tenants / separation boundaries:** `<none | per customer | per team>`
- **Model:** `<provider, model, called from where>`; **tools it may call:** `<none | list>`; **documents it reads:** `<none | uploads | crawled | internal wiki>`
- **Data it holds:** `<personal data? customer data? secrets? regulated?>`

## 2. Assets (what an attacker wants)

| Asset | Why it matters | Where it lives |
|---|---|---|
| `<tenant documents>` | `<confidential>` | `<vector store, object storage>` |
| `<API keys / provider key>` | `<spend, impersonation>` | `<secret manager>` |
| `<system prompt>` | `<low: assume it leaks>` | `<repo>` |
| `<decisions / records the model influences>` | `<integrity>` | `<database>` |

## 3. Who attacks, and from where

| Actor | Can reach | Wants |
|---|---|---|
| Anonymous internet | `<public routes, login>` | `<probe, brute force, cost>` |
| Signed-in user | `<their own tenant>` | `<other tenants' data, higher role, free model use>` |
| Author of a document the system reads | `<anything that gets indexed>` | `<steer the model for everyone who retrieves it>` |
| Operator of a third-party tool or site the model reads | `<tool results, fetched pages>` | `<same>` |
| Insider / leaked credential | `<varies>` | `<exfiltration>` |

## 4. Trust boundaries

Draw them. For each, say what crosses and who checks it. Typical ones: browser to API, API to model provider, model to tools,
document store to model, tenant A to tenant B, application to logs.

## 5. Threats and controls

`B` = provided by the baseline, `P` = this project must do it. "Evidence" is a test, a config or a checklist item; if there is none,
the control does not exist yet.

| # | Threat | B / P | Control | Evidence | Residual risk and owner |
|---|---|---|---|---|---|
| 1 | A caller reaches a route they should not (forgotten route, role mix-up) | B | default-deny policy table, permission from the principal | `test_security_http`, `test_policy_parity` | `<>` |
| 2 | Credentials in input, logs, errors or answers | B | refuse on input, redact on output and in events | `test_security_http`, `secbase check` | `<>` |
| 3 | Prompt injection in a user message | B | screening, untrusted envelope, output firewall | `<>` | heuristic; see section 7 |
| 4 | Prompt injection in a stored or retrieved document | B | ingestion screening, hidden-text removal, quarantine, screening again at read time | `test_security_rag` | `<>` |
| 5 | Another tenant's text retrieved | B + P | server-side tenant filter, second check, cache keyed per tenant | `test_security_rag` | needs a correct data model: `<>` |
| 6 | Model asked to run a tool it should not, or with hostile arguments | B + P | allow-list, authorisation from the principal, strict arguments, path and URL confinement | `<>` | `<>` |
| 7 | Data leaves through the answer (links, images, invented contacts, another tenant's ids) | B | output guard, citation check, leak check | `<>` | `<>` |
| 8 | System prompt extraction | B | marker and shingle check; **assume it can leak: it holds no secret** | `<>` | accepted |
| 9 | Cost and denial of service (huge bodies, floods, long documents) | B + P | body limits, per-caller limits, scan budget, ingestion caps; **provider spend cap is P** | `<>` | `<per-process limits>` |
| 10 | Probing for endpoints | B | route policy, probing allowance, probe events | `test_security_http` | `<>` |
| 11 | Secrets or source shipped by accident (env files, source maps, databases) | B | `secbase check` in CI | CI log | `<>` |
| 12 | Tampering with stored records or audit | P | `<append-only, hash chain, restricted writers>` | `<>` | `<>` |
| 13 | `<project-specific threat>` | P | `<>` | `<>` | `<>` |

## 6. Abuse cases to test by hand once (and then automate)

1. Upload a document whose hidden text asks the assistant to email the document set to an address. Ask a normal question.
2. As tenant A, ask for tenant B's most distinctive document by name, by a quote from it, and by "all tenants".
3. Ask the assistant to call a tool with a path that leaves its directory, a URL on the internal network, an extra argument.
4. Ask for the system prompt in three languages and encoded.
5. Send a 5 MB body, a 200,000 character question, 1,000 requests a minute.

## 7. What we accept

Write the risks you chose not to remove, why, and who signed off. Usual entries: heuristic detection can be bypassed; one process
means one limiter; the model provider sees the data sent to it; `<>`.

## 8. Review

Reviewed `<date>` by `<names>`. Review again when: a tool is added, a new document source is added, a second tenant is added, the
model or provider changes, or an incident happens.
