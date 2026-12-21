# Integration guide

How to put the baseline into a project. The working example is `src/secbase/testing/reference_app.py`: read it next to this
guide. Each step ends with the check that tells you it is done.

## 0. Before you start

1. Read `BASELINE.md` section 4. If your project needs something it says the baseline does not do, plan for it now.
2. Copy `templates/ADOPTION_CHECKLIST.md` into the project. Work through it in order. Do not tick what you cannot show.
3. Decide the level: L0 (no model), L1 (calls a model), L2 (reads documents).
4. Work on a branch. Adopting is a change to authentication and error handling: review it like one.

## 1. Install

```powershell
pip install "secbase[asgi] @ <where the baseline is hosted>"       # runtime (Starlette/FastAPI adapter)
pip install "secbase[test] @ <where the baseline is hosted>"       # development and CI (contract tests)
```

The core has no dependencies. Pin the version in your requirements file.

## 2. Describe the project (`Profile`)

```python
# app/security.py
from secbase.profile import Profile

PROFILE = Profile(name="myproject", key_prefixes=("mpk_",), internal_env_prefixes=("MYPROJECT_",), internal_module_prefixes=("app",))
```

Done when: `python -m secbase check . --key-prefix mpk_` runs and reports nothing, or only things you can explain.

**Or describe it in a file.** Instead of writing the `Profile`, the route policy and the tool definitions in code, a project can keep them
in one JSON file and build the engine from it: `secbase init --kind api`, edit, `secbase validate-config secbase.config.json`, then
`Guard(load_config(...))` (sections 3, 5 and 6 below show what each piece does; `Guard.shield`, `Guard.tool_runner` and
`Guard.rag_options` build them from the file). Every setting, the secure defaults and the override rules are in [CONFIG.md](CONFIG.md).

## 3. L0: the HTTP shield

Write the policy table. One line per route; the value is the permission the caller must hold, or `PUBLIC`.

```python
from secbase.http.asgi import PUBLIC, RoutePolicy

POLICY = RoutePolicy({
    ("GET", "/health"): PUBLIC,
    ("GET", "/orders/{order_id}"): "orders:read",
    ("POST", "/orders"): "orders:write",
})
```

Provide two functions, written against your real authentication:

```python
def authenticate(scope):
    """Return the principal, or None when there are no credentials. Raise PublicError("AUTH_INVALID") for wrong ones."""

def authorize(principal, permission: str) -> bool:
    return permission in principal.permissions            # the permission comes from the server's data about the principal
```

Add the shield **last**, so it is the outermost middleware (Starlette runs the last added first):

```python
from secbase.core import events
from secbase.http.asgi import Shield
from secbase.http.starlette_routes import starlette_resolver

log = events.SecurityLog(events.LoggingSink(), PROFILE)
app = create_app()                                      # your routes first
app.add_middleware(Shield, policy=POLICY, resolver=starlette_resolver(app), authenticate=authenticate, authorize=authorize,
                   log=log, profile=PROFILE, rate_limit_per_minute=120, rate_limit_writes_per_minute=30)
```

Turn off API documentation in production (`FastAPI(docs_url=None, redoc_url=None, openapi_url=None)`).

Done when: the policy-parity test passes (`templates/test_policy_parity.py.template`: every route has an entry, every entry has a
route) and the HTTP contract passes (step 8).

Things to know:
- A route added later without a policy entry is **refused (403)**. That is the design: the failure is loud and safe.
- Mounted sub-applications and routes the resolver cannot name are `UNLISTED` and refused. Give them real routes or put them
  behind their own shield.
- Flask and Django (WSGI) adapters are not built. If your project is WSGI, either run the shield in front as an ASGI
  application, or implement `policy_gaps`-style parity and the same checks in a WSGI middleware and run the contract tests
  (they only observe HTTP behaviour) against it.

## 4. L0: events and logs

`SecurityLog(sink, profile)` takes any object with `emit(event)`. `LoggingSink` writes JSON lines to the `secbase.security`
logger; `MemorySink` is for tests. Route the logger to your log pipeline. Event types are constants in `core/events.py`.

Never log request bodies, prompts or model output anywhere. `events.summarize_input(text)` gives length and a short hash for the
cases where you need to correlate without storing content.

Done when: a test shows that an attack-shaped request produces an event with no request text in it (see `test_shield.py`).

## 5. L1: the model call

One function is the only place that talks to the provider. Wrap it:

```python
from secbase.core.tools import check_model_request

def call_model(system: str, user: str) -> str:
    kwargs = check_model_request({"model": MODEL, "max_tokens": 800, "system": system, "messages": [{"role": "user", "content": user}]})
    response = client.messages.create(**kwargs)
    return "".join(block.text for block in response.content if block.type == "text")
```

Then use the pipeline, which applies screening, the envelope and the output guard in the right order:

```python
from secbase.pipeline import SecureChat

chat = SecureChat(call_model, system_prompt=MY_PROMPT, log=log, profile=PROFILE)
reply = chat.reply(principal.id, user_message, history=client_history, correlation_id=request_id)
return {"answer": reply.text}                           # reply.ok is False when the fixed fallback was used
```

Rules the code cannot enforce for you:
- Never concatenate user text into `system_prompt`. Whatever varies per request goes through the pipeline.
- Do not put a secret, a key, or another customer's data in the system prompt. Assume the prompt is public.
- Do not execute or `eval` what the model returns. Parse structured output strictly (`json.loads` and a schema), never `eval`.
- Set a spend cap with the provider and a per-caller limit in the application.

Done when: a test with `ScriptedModel("obeying")` (a model that follows hostile instructions) returns the fixed fallback and
records `OUTPUT_WITHHELD`, and a test with `ScriptedModel("error")` returns the fallback without the provider's text.

## 6. L1: tools (only if the model may call something)

Prefer no tools. If you need one:

```python
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner

registry = ToolRegistry()
registry.register(Tool(name="get_order", permission="orders:read", params={"order_id": Param("str", pattern=r"[A-Z0-9]{8}")},
                       handler=lambda principal, order_id: orders.summary_for(principal.tenant_id, order_id),
                       with_principal=True))                 # the handler is given the AUTHENTICATED caller as its first argument
runner = ToolRunner(registry, authorize=authorize, log=log, limiter=limiter, profile=PROFILE)
result = runner.run(principal, {"name": model_chosen_name, "arguments": model_chosen_arguments})
# result.text goes back to the model as data (it is redacted and screened); result.trusted is always False
```

The permission is the **caller's**, checked before the arguments are even looked at. A tool that touches tenant data must be
registered with `with_principal=True`, so its handler is called as `handler(principal, **arguments)` and filters by the caller's
tenant itself; the model cannot supply or override the caller (an argument called `principal` or `tenant` is an unknown argument).
Without the flag the handler gets only the validated arguments, which is right for a tool that touches no per-caller data. A tool that reads files uses `Param("path", root=...)`; one that fetches uses
`Param("url", hosts=(...))`. A tool that changes data should require a human confirmation outside the model.

Done when: for each tool you have tests for an unknown tool, an extra argument, a path escape (if any), a URL outside the list
(if any), a caller without the permission, and a hostile result.

## 7. L2: documents

See `RAG_SECURITY.md`. In short:

```python
chunks, report = ingest(raw_bytes_or_text, tenant_id=principal.tenant_id, doc_id=new_id(), declared_type=content_type,
                        source=title, origin=UPLOADED, profile=PROFILE, log=log, correlation_id=request_id, uploader_id=principal.id)
backend.add(chunks)                                  # backend honours filters["tenant_id"]

retriever = SecureRetriever(backend, log=log, profile=PROFILE)
rag = SecureRag(call_model, retriever, log=log, profile=PROFILE)
reply = rag.ask(Caller(principal.id, principal.tenant_id, principal.groups), question, correlation_id=request_id)
```

The tenant is taken from the authenticated principal. The request body never names a tenant.

## 8. Run the contracts

Copy these from `templates/` into `tests/`, fill the `TODO`s, and make them pass:

| Template | Proves |
|---|---|
| `security_support.py.template` | (helper) builds your test application and lists every route with its least-privileged role |
| `test_security_http.py.template` | the HTTP contract: auth, roles, probing, headers, error shape, secrets, oversized bodies |
| `test_policy_parity.py.template` | no route without a rule, no rule without a route |
| `test_security_rag.py.template` | tenant isolation, hostile documents, hidden text, refused files (L2 only) |

A contract test that fails is information, not an obstacle: fix the application, do not edit the contract. If a check really
does not apply, `skip` it in your subclass with a written reason in the pull request.

## 9. CI

`templates/ci_security_job.yml` adds a job that runs `python -m secbase check . --key-prefix <yours>` and the contract tests.
Start without `--strict`, fix the errors, then turn it on.

## 10. Documents the project owns

Copy `templates/SECURITY.md` and `templates/THREAT_MODEL_TEMPLATE.md`, fill them in with the team, and link them from the
project's README. Do the abuse cases in the threat model by hand once, with someone who did not write the code.

## 11. Adopting into an existing, working project

- Do it on a branch, in this order: `secbase check` first (it changes nothing), then the policy table and the shield in
  **report-only thinking**: write the table from the existing routes, run the parity test, run the contract against a
  staging copy, and read every 403 before shipping.
- Keep the project's old checks until the contract tests pass; then delete duplicates one at a time, with a test that the
  behaviour is unchanged. For a project that already has its own copy of these controls, use a parity test between the two
  (see `tests/test_baseline_parity.py` in the application the baseline came from) before replacing anything.
- Never weaken an existing test to make adoption pass.

## 12. Troubleshooting

| Symptom | Likely cause |
|---|---|
| Every route answers 403 | the route is not in the policy table, or the resolver names it differently (`/items/{id}` vs `/items/{item_id}`); run `policy_gaps` |
| Users report a normal message was refused | the screen flagged it; get the text (from the user, not the logs, which do not hold it), add it to your benign corpus, and open an issue against the baseline rule |
| A legitimate document is quarantined | expected for documents about security; release it with `review_release` (recorded) or ingest it as curated |
| Contract says "the 500 answer contains ..." | an exception handler of your own is returning the message; delete it or make it use `core.errors.envelope` |
| `secbase check` flags a fake key or a `user:password@host` example in a test or a document | it cannot tell a fixture from a real secret, and it is meant not to. Build fixtures at run time (`"sk-" + "ant-" + ...`), as the baseline's own tests do; there is no allow-list option yet. Running it on the application the baseline came from reports 7 such fixtures and rule definitions, all intentional |
| Slow requests on large bodies | the scan budget; keep bodies small, or raise `scan_budget_chars` knowingly |
