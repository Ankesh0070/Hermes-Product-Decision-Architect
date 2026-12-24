# Hermes A6: Groq and Gemini model adapter (design specification)

**Status: design approved; M1 (adapter), M2 (network client, CI job) and M3 (smoke runner) written and tested offline.
The live smoke run was made once, on 2026-12-24, and passed on Groq and on Gemini** (section 8). Provider facts below come
from their documentation as read on 2026-12-24; section 11 lists what that documentation did not settle.

## 0. Goal and boundaries

Let the agent run on Groq or Gemini through the same kind of explicit boundary the Claude adapter has.

* **One adapter, two provider profiles.** Both providers offer an OpenAI-style chat completions endpoint. What differs is data
  in a profile, not a second loop.
* **No change to the agent core, the Claude adapter or their tests.** The core already takes any
  `model(system, transcript, tools) -> Turn`, and `Turn.provider_state` already carries what a provider needs sent back.
* **No new dependency.** No provider SDK: the request is a small JSON document sent with the standard library.
* Not in scope: streaming, images or files, provider-side tools, structured output, the planned agent's live use, RAG.

## 1. Layout

```
adapters/chat/
  pyproject.toml            hermes-chat-adapter; depends on secbase and hermes-agent-core only
  src/hermes_chat_adapter/
    profiles.py             GROQ and GEMINI: endpoint, key variable, request keys, stop reasons, schema keywords
    convert.py              transcript and tool specs to a request; reply to a Turn (pure functions)
    errors.py               the one exception, fixed words only
    adapter.py              ChatModel and CallInfo
    transport.py            HttpsClient: the only module that opens a connection
  chat_live/                the live smoke run; not in the wheel
  tests/                    offline, with a fake client
```

```python
client = HttpsClient(GROQ, api_key, timeout_s=30)                       # the caller supplies the key
model = ChatModel(client, profile=GROQ, model="openai/gpt-oss-20b", max_tokens=1024, effort="low", on_call=record)
```

`client.create(request) -> dict` is the only thing the adapter uses, so a test hands in a fake. The adapter itself reads no
key and no environment variable, writes no log, keeps nothing between calls and does not retry.

## 2. Profiles

| | Groq | Gemini |
|---|---|---|
| Endpoint | `https://api.groq.com/openai/v1/chat/completions` | `https://generativelanguage.googleapis.com/v1beta/openai/chat/completions` |
| Key variable | `GROQ_API_KEY` | `GEMINI_API_KEY` |
| Auth | `Authorization: Bearer` | `Authorization: Bearer` |
| Proposed smoke model | `openai/gpt-oss-20b` | `gemini-3.5-flash-lite` |
| Output limit field | `max_completion_tokens` | `max_completion_tokens` (not documented, section 11) |
| Reasoning | `reasoning_effort`, `include_reasoning: false` | `reasoning_effort` |
| `name` on a tool result | never (`messages[].name` is refused) | the tool's name, as the examples do |
| Signature to send back | none | `tool_calls[].extra_content.google.thought_signature` |

The provider documents its OpenAI compatibility for Gemini as beta.

## 3. Request

Only these keys may be sent, checked with `check_model_request` against a policy per profile:
`model`, `messages`, `tools`, the output limit, `reasoning_effort` and, for Groq, `include_reasoning`.

Never sent: `stream`, `n`, `temperature`, `tool_choice`, `parallel_tool_calls`, `store`, `logprobs`, `metadata`, any
provider-side tool.

**Transcript.**

| Loop message | Request message |
|---|---|
| system text | `{"role": "system"}`, first |
| `user` | `{"role": "user"}`; adjacent ones joined |
| `assistant` with `provider_state` | the stored message, after its call names are checked against `message.calls` |
| `assistant` without it (hand-built) | Groq: rebuilt with ids `hx_N`. Gemini with calls: `bad_transcript`, nothing is sent |
| `tool` | `{"role": "tool", "tool_call_id", "content"}` |

Results are paired with calls by position, one for one, in order, directly after the reply that asked. Anything else is
`bad_transcript`. Both `Agent` and `PlannedAgent` take every assistant message from a model reply, so both carry
`provider_state`.

Google documents a placeholder signature for hand-built calls and strongly discourages it. It is not used.

**Tools.** Each spec becomes `{"type": "function", "function": {name, description, parameters}}` with the same JSON Schema
mapping as the Claude adapter. The Gemini profile leaves out `additionalProperties` and `maxLength`, which its schema subset
does not list. The schema only guides the model: `ToolRunner` alone decides about arguments.

## 4. Reply

| Reply | Turn |
|---|---|
| `finish_reason` `stop`, text, no calls | the text |
| `finish_reason` `tool_calls`, one or more calls | the calls, and any text as a note |
| any other reason, or reason and content disagree | empty `Turn()`; no tool runs from it |
| not one choice, wrong types, missing fields | `bad_response` |

For each call: `type` is `function`; `id` is a non-empty string, unique in the reply; `function.arguments` is a JSON string
of at most 100,000 characters that parses to an object. Duplicate keys, `NaN` and infinities are refused, so what runs is
what was written.

**`provider_state`** is an allow-listed copy of the reply: `role`, `content`, and for each call `id`, `type`, the function
name, the argument string exactly as received, and for Gemini the thought signature exactly as received. Reasoning text and
every other field are dropped. The loop counts this string against `max_chars` and never reads or logs it. A signature that
is missing where Gemini requires one is a provider error on the next call, not something the adapter repairs.

## 5. Errors and retries

The adapter raises `ModelCallFailed(kind)`: the same fixed words as the Claude adapter, never the provider's text, and the
provider's error is not chained. The response body of an error is not read.

| Signal | Kind |
|---|---|
| timeout (also 408, 504) | `timeout` |
| no connection, redirect | `connection` |
| 401, 403 | `auth` |
| 402 | `billing` |
| 400, 404, 413, 422 | `invalid_request` |
| 429 | `rate_limited` |
| 498, 503 | `overloaded` |
| other 5xx | `server` |
| reply too large or not JSON | `bad_response` |
| anything else | `unknown` |

Retries stay where they are: `ExecutionPolicy.model_retries`, unchanged. Two consequences:

* The loop retries at once and does not wait for `retry-after`, so a retry after 429 is likely to fail again.
* Groq answers a badly formed tool call with a 400. It arrives as `invalid_request`, and a retry may succeed.

## 6. Usage and token limits

`CallInfo` carries no content: `model`, `finish_reason`, `error_kind`, `input_tokens`, `output_tokens`, `reasoning_tokens`,
`total_tokens`, `seconds`. A count that is missing is 0.

Under an orchestrator the application reports
`report_tokens(max(c.total_tokens, c.input_tokens + c.output_tokens))`, which counts thinking tokens whichever way the
provider totals them. With `TreeBudget(max_tokens=...)` set, a reply with no usage is discarded, as A5 already does.

## 7. Security

* **Endpoint fixed in code.** No setting or environment variable changes where the key goes.
* **No redirects**, so the key is never re-sent to another address. **Proxy variables are ignored.** Certificates and host names are
  checked against the system's authorities. The context is built directly, as `ssl.create_default_context` writes session
  secrets to a file when `SSLKEYLOGFILE` is set. `SSL_CERT_FILE` and `SSL_CERT_DIR` still apply.
* **Key handling.** The caller passes it in. It goes into one header, is absent from `repr`, exceptions, `CallInfo` and
  logs, and is never put into `os.environ` by this code.
* **Response size** is capped at 2 MB before parsing.
* **The model is untrusted**, as before: the loop's screening, `ToolRunner`, output guard and limits are unchanged.
* **Timeout** applies per network operation, not to the whole call. `max_seconds` does not interrupt a call already running.

`secbase` redaction has rules for Google (`AIza...`) and Groq (`gsk_...`) keys, and since M2 the repository hygiene check
(`scripts/check_repo_hygiene.py`, a protected file; change approved in section 13) has them too.

Google AI Studio has created **auth keys** instead of standard keys since 28 May 2026. Its pages give no format; users
report keys starting `AQ.`. The hygiene check looks for that shape. **`secbase` redaction does not yet**, so such a key on
its own in text would not be redacted.

**What the providers do with prompts.**

* Gemini unpaid tier: Google uses inputs and outputs to improve its products, human reviewers may read them, and its terms
  say not to send sensitive or personal information. The paid tier does not use them for that.
* Groq: inference data is not retained by default; abuse-monitoring logs may be kept up to 30 days unless switched off.
  Whether prompts are used for training is not stated on the page read.

An application must not send real user data on an unpaid key.

## 8. Live smoke run (`python -m chat_live`)

Synthetic data and one read-only lookup tool. It refuses to start without `HERMES_LIVE_EVAL=1`, or in CI. It reads exactly
one key variable for the chosen provider, from the file named with `--env-file` or else from the environment; other lines of
that file are not kept.

| Task | What it shows |
|---|---|
| S1 | one lookup, then an answer |
| S2 | the parent delegates the lookup to one child (`max_depth=1`) |

| Limit, per provider | Value |
|---|---|
| Requests | 6 in all |
| Retries | 1 in the whole run, enforced by the runner on top of `model_retries=1` |
| Output tokens per request | 1,024 |
| Tree | `max_tokens` 20,000, `max_steps` 8, `max_tool_calls` 8, `max_seconds` 90 |
| Recursion | `max_depth` 1, `max_nodes` 2, `max_children` 1, `child_retries` 0, read tool only |
| Network timeout | 30 s |

It stops at once on `auth`, `billing`, `invalid_request` or `timeout`, on a second failed request, or if a reply reports more
output tokens (thinking included) than were allowed. A failed request that may be tried again and reports no usage is charged
1,024 tokens against the tree, as the tree would otherwise stop before the retry. A model that does not delegate in S2 is
reported as "child path not exercised", not run again. The two tasks use all 6 requests, so after a retry the last one may
not be sent.

Reported: provider, model, success per task, latency, tokens, retries, stop reason, estimated cost at the paid list price
with the date the price was checked. At the limits above the estimate stays under USD 0.01 for Groq and USD 0.06 for Gemini;
the token limit is checked after each reply, so it can be passed by one reply.

### First run, 2026-12-24

One run on each provider, from commit `738f7f7`.

| | Groq | Gemini |
|---|---|---|
| Model | `openai/gpt-oss-20b` | `gemini-3.5-flash-lite` |
| S1 | ok, 1.4 s | ok, 4.0 s |
| S2, the lookup made by the child | ok, 2.8 s | ok, 6.5 s |
| Requests / failed / retried | 6 / 0 / 0 | 6 / 0 / 0 |
| Finish reasons | `stop` 3, `tool_calls` 3 | `stop` 3, `tool_calls` 3 |
| Tokens, input / output | 3,470 / 196 | 3,276 / 138 |
| Reasoning tokens, as reported | 82 | 0 |
| Estimated cost at list price (not a bill) | USD 0.00066 | USD 0.00133 |

No stop rule fired and both used all 6 requests. No key was found in the output. This shows that these requests were
accepted and the replies were read. It does not show how good either model is, and no failure happened, so the retry and
stop rules have been exercised offline only.

## 9. Tests (all offline)

* Request: allow-list per profile; transcript pairing; tool schemas.
* Reply: every row of section 4; argument strings that are not JSON, not an object, duplicated, non-finite or too long.
* Signature: returned byte for byte; missing on a hand-built Gemini call is refused before sending.
* Errors: every row of section 5; no error text or key in any exception, `repr` or `CallInfo`.
* Transport, with an injected opener: redirect refused, proxy variables ignored, size cap, header shape.
* The existing offline evaluation scenarios replayed through both profiles.
* Purity: only `transport.py` imports networking; nothing reads the environment outside `chat_live`.
* A mutation check for the conversion and the guards.

The fake replies are written from the documentation. They are not recordings, so passing tests do not show that a provider
accepts these requests. Only the live run does.

CI gets one new job for this package on Python 3.10 to 3.13. No live call is ever made in CI.

## 10. Milestones, each with its own approval

1. **M1:** profiles, conversion, errors, `ChatModel`, offline tests. No networking code.
2. **M2:** `transport.py`, its tests, the CI job.
3. **M3:** `chat_live`, the two key names in `.env.example`, README.
4. **Live smoke run**, one provider at a time, only when asked. Run once, on 2026-12-24.

## 11. Not settled by the documentation

None of these was assumed to work. The first run (section 8) needed no fix; the last column says what it did and did not
settle.

| Question | What the design does meanwhile | First run |
|---|---|---|
| Gemini: are auth keys accepted as a bearer token by the compatibility address (users report 401s) | sends it; a 401 stops the run as `auth` | accepted, with one auth key |
| Gemini: `finish_reason` on a tool call | requires `tool_calls`; anything else runs no tool and is visible in `CallInfo` | `tool_calls` |
| Gemini: `max_completion_tokens` or `max_tokens` | sends the former; the runner stops if the reply exceeds the limit | accepted; no reply reached the limit, so it was not seen to be enforced |
| Gemini: usage fields, and whether thinking tokens are in them | takes the larger of the total and the sum | reported on every reply; whether thinking is inside is still not known |
| Gemini: shape of call ids | requires a non-empty unique string | passed that check |
| Gemini: which schema keywords the compatibility layer refuses | omits the two unlisted ones | the schemas as sent were accepted; no refused keyword was tried |
| Gemini: signature path | taken from Google Cloud's page, not the Gemini API's | the requests after tool calls were accepted; the run does not show whether a signature came back |
| Groq: `include_reasoning: false` with tools | sent; a 400 stops the run | accepted |
| Groq: free-tier rate limits | pages disagree; the account's limits page is authoritative | not reached |

## 12. Sources

* Groq: `console.groq.com/docs/` `openai`, `tool-use`, `tool-use/local-tool-calling`, `api-reference`, `errors`,
  `rate-limits`, `models`, `reasoning`, `your-data`.
* Gemini: `ai.google.dev/gemini-api/docs/` `openai`, `function-calling`, `thought-signatures`, `models`, `pricing`,
  `rate-limits`, `troubleshooting`, `terms` (served from `aistudio.google.com/docs/`).
* Google Cloud: `docs.cloud.google.com/vertex-ai/generative-ai/docs/thought-signatures`.

## 13. Decisions (approved 2026-12-24)

| # | Question | Decision |
|---|---|---|
| 1 | Models | `openai/gpt-oss-20b` and `gemini-3.5-flash-lite` |
| 2 | How requests are sent | the standard library, not an SDK |
| 3 | Smoke tasks | the same 2 on each provider, 4 runs in all |
| 4 | Groq and Google key patterns in the hygiene check | added in M2 |

Each milestone and the live run still need their own approval.
