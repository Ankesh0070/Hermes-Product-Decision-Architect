# Configuration

One JSON file per project holds everything that is specific to that project. The engine is the same for every project; the
file says which routes exist and who may call them, which tools the model may use, what the project's secrets look like and how
strict to be. This page lists every setting. Nothing in the file is accepted and then ignored: each key is used by the code and
has a test that shows it changes behaviour.

```
secbase init --kind api --name shop-api       # writes secbase.config.json (never overwrites)
secbase validate-config secbase.config.json   # exit 0 fine, 1 errors, 2 could not run;  --strict: warnings fail too
```

```python
from secbase.config import load_config
from secbase.guard import Guard

guard = Guard(load_config("secbase.config.json"))                  # ConfigError lists every problem, never a value from the file
app = guard.shield(app, authenticate=my_authenticate)               # the HTTP door, around any ASGI application
runner = guard.tool_runner({"lookup_order": lookup_order})          # the tool allow-list, from the file
rag = SecureRag(model, retriever, **guard.rag_options())            # citation and leak settings, from the file
```

The project still supplies what only it can: who the caller is (`authenticate`), the handler of each tool, its retriever, and a
shared rate limiter when the file says `rate_store: external`. The JSON Schema in `spec/config.schema.json` describes the shape
for editors and other languages; the rules that look across settings (roles, overrides, levels) are in
`spec/conformance/config_cases.json`, which every implementation must pass.

## Three rules

1. **An unknown key is an error.** A misspelled security setting must never fall back to its default in silence. The message
   says which key and, when there is a close match, what you probably meant.
2. **Weaker than the default needs a reason.** A setting weaker than the secure default is an error unless the file also lists
   an override for it (see below). The override names who owns the decision and when it ends.
3. **Closed by default.** A route the file does not list is refused, even for an administrator. There is no setting that turns
   this off.

## Settings

| Section | Key | Meaning | Default |
|---|---|---|---|
| (top) | `version` | Format version. Must be `1`. | required |
| `project` | `name` | 2-41 characters: lowercase letters, digits, `-`. | required |
| | `kind` | `web`, `mobile`, `api`, `agent`, `rag`, `saas`, `automation`. | required |
| | `level` | `L0` HTTP door only; `L1` adds the model call and tools; `L2` adds documents (RAG). | required |
| | `environment` | `development`, `test`, `staging`, `production`. Limits how long an override may run. | `development` |
| `vocabulary` | the lists | `key_prefixes`, `internal_env_prefixes`, `internal_module_prefixes`, `assistant_names`, `authority_nouns`, `forged_tag_prefixes`, `trusted_paths`: what this project's secrets, internals and assistant look like. | the built-in profile |
| | `field_limits`, `list_limits`, `default_field_limit`, `marker_prefix` | Length limits for fields the model may see, and the prefix of the output-leak marker. | the built-in profile |
| `auth` | `roles` | Roles from lowest to highest. A higher role includes the lower ones. `public` and `authenticated` are reserved. | none |
| | `tenant_key` | The attribute of the caller that names the tenant (`org_id`...). Needed when anything is `tenant_scoped`. | none |
| `routes` | `match` | `"METHOD /template"` with `{name}` for a parameter. No wildcards. | required |
| | `access` | `public`, `authenticated`, or `role:<name>`. | required |
| | `tenant_scoped` | Declares that the handler filters by the caller's tenant. Documentation for reviewers; **the engine does not enforce it** (the data layer does, see RAG_SECURITY.md). | `false` |
| `limits` | `body_bytes` | Largest request body. | 262144 |
| | `rate_read_per_min`, `rate_write_per_min` | Requests per caller per minute (reads, writes). `0` switches the limit off. | 120, 30 |
| | `probe_per_min` | Requests to paths that do not exist, per caller per minute, before they are throttled. | 8 |
| | `auth_failures_per_min` | Failed sign-ins per client address per minute. | 20 |
| `tools` | `name`, `access` | A tool the model may call, and who may run it (`authenticated` or `role:<name>`; never public). | required |
| | `args` | Each argument: `kind` (`str`, `int`, `float`, `bool`, `enum`, `path`, `url`, `uuid`), `required`, and the limits that fit the kind. `path` needs `root`; `url` needs `hosts`; `enum` needs `choices`. | none |
| | `per_minute`, `max_result_chars` | Calls per caller per minute (`0` = off), and the longest result handed back to the model. | 30, 8000 |
| | `with_principal`, `tenant_scoped` | The handler receives the caller; the handler filters by tenant (needs `with_principal`). | `false` |
| `rag` | `require_citations` | An answer must cite what was retrieved. | `true` |
| | `strict_leaks` | An answer with leaked material is withheld, not cleaned and returned. | `true` |
| `audit` | `sinks` | Where events go. Only `logging` exists today. `[]` writes nowhere. | `["logging"]` |
| | `logger` | Name of the logger. | `secbase.security` |
| `deployment` | `target` | `generic`, `vercel`, `serverless`, `docker`. | `generic` |
| | `rate_store` | `memory` (counters live in this process) or `external` (the project passes a shared limiter to `Guard`). | `memory` |
| `overrides` | | See below. | none |

Rules across settings: `mobile` projects define no routes, tools or RAG (those controls live in the server that the app talks
to); tools need level `L1` or higher; a `rag` section and kind `rag` need `L2`; kind `agent` needs `L1` or higher.

## Overrides

An override is a note in the file, not a switch. It lets the validator accept one specific weaker setting. The setting still has
to be written; the override carries `id`, `reason` (at least 10 characters), `owner` and `expires` (`YYYY-MM-DD`). It must not
have passed; it may not run longer than 90 days in `production`, 180 in `staging`, 365 elsewhere. An override nothing needs is a
warning. Every active override is written to the security log as `OVERRIDE_ACTIVE` each time the application starts, and
`Guard` refuses to start once one has expired.

| Id | What it allows |
|---|---|
| `routes.public_write` | A route with access `public` accepts POST, PUT, PATCH or DELETE, so anyone can write without signing in. |
| `rate.unlimited` | A request rate limit or a tool rate limit is switched off (`0`). |
| `rate.memory_store_serverless` | Rate counters are kept in one process on a platform (`vercel`, `serverless`) that runs many short-lived ones, so each counts alone and the real limit is far looser than written. |
| `limits.large_body` | Request bodies larger than 1 MiB are accepted. |
| `audit.no_sink` | Security events are not written anywhere. |
| `rag.no_citations` | RAG answers are not required to cite the passages they were built from. |
| `rag.lenient_leaks` | A RAG answer containing leaked material is cleaned and returned instead of being withheld. |
| `tools.http_url` | A tool may fetch a plain `http://` address (no transport security). |

Adding an id to the catalogue is a security decision: it needs a rule in `validate.py`, a conformance case that shows it is
refused without the override and accepted with it, and a row here. Tests fail until all three exist.

## What the configuration does not do

- It does not authenticate anyone. The project writes `authenticate`.
- It does not enforce tenant isolation by itself. `tenant_scoped` documents the intent; the data layer (database policies, the
  RAG retriever's server-side filter) enforces it, and it must not be duplicated or weakened here.
- It does not make a per-process rate limiter work across processes. On `vercel` or `serverless` use `rate_store: external`
  with a shared limiter, or take the `rate.memory_store_serverless` override and accept the looser limit.
- It does not read environment variables or secrets, and it must not contain any: `validate-config` never prints a value from
  the file.
