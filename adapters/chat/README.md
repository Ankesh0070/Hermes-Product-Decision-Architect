# hermes-chat-adapter

Turns a chat completions client for Groq or Gemini into the model callable of the [agent loop](../../agent/docs/AGENT_CORE.md).
Design: [A6_CHAT_ADAPTER.md](../../agent/docs/A6_CHAT_ADAPTER.md).

**Tested offline; smoke-tested live once.** The tests use a fake client, a stand-in connection and a server they start on
127.0.0.1, with replies written from the providers' documentation, so passing tests do not show that either provider accepts
these requests. On 2026-12-24 the opt-in smoke run ([chat_live](chat_live/README.md)) passed on Groq and on Gemini: two
small tasks on each. That covers requests that succeeded, not failures; see
[the result](../../agent/docs/A6_CHAT_ADAPTER.md#first-run-2026-12-24).

```python
from hermes_agent import Agent
from hermes_chat_adapter import GROQ, ChatModel
from hermes_chat_adapter.transport import HttpsClient

# You read the key; the package never looks for it. Any object with create(request: dict) -> dict works as the client.
client = HttpsClient(GROQ, api_key, timeout_s=30)
model = ChatModel(client, profile=GROQ, model="openai/gpt-oss-20b", max_tokens=1024, on_call=record_usage)
agent = Agent(model, runner)
```

* The package (`src/`) imports no provider SDK, reads no key and no environment variable, writes no file or log and keeps no
  conversation state between calls.
* `transport.py` is the only module that opens a connection, and `import hermes_chat_adapter` does not load it. It posts to
  the provider's fixed address, follows no redirect, reads no proxy variable, reads at most 2 MB and never retries.
* Certificates are checked against the system's authorities. OpenSSL's `SSL_CERT_FILE` and `SSL_CERT_DIR` still change which
  authorities those are.
* It sends only `model`, `messages`, `tools`, `max_completion_tokens`, `reasoning_effort` and, for Groq, `include_reasoning`.
* A failed call raises `ModelCallFailed(kind)` with a fixed word; the provider's message is not kept.
* A truncated, filtered or otherwise unfinished reply gives an empty turn: no tool runs from it.
* Gemini's thought signature is kept and sent back unchanged. A hand-built transcript with tool calls has none, so the
  Gemini profile refuses it before sending.
* A live call would send the task and tool results to the provider. Gemini's unpaid tier lets Google use them and human
  reviewers read them; do not send real data on an unpaid key.

## Tests

From a checkout (the agent and secbase are taken from this repository when they are not installed):

```bash
cd adapters/chat
python -m pytest -q
python tools/mutation_check.py     # switches one rule off at a time; every mutant must be caught
```

CI runs them in the `chat-adapter` job on Python 3.10 to 3.13.
