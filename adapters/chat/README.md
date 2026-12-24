# hermes-chat-adapter

Turns a chat completions client for Groq or Gemini into the model callable of the [agent loop](../../agent/docs/AGENT_CORE.md).
Design: [A6_CHAT_ADAPTER.md](../../agent/docs/A6_CHAT_ADAPTER.md).

**Tested only against a fake client, and there is no network client yet.** No request has been sent to Groq or Gemini. The
fake replies are written from the providers' documentation, so passing tests do not show that either provider accepts these
requests.

```python
from hermes_agent import Agent
from hermes_chat_adapter import GROQ, ChatModel

# `client` is yours: client.create(request: dict) -> dict. Keep its own retries off; the loop does the retrying.
model = ChatModel(client, profile=GROQ, model="openai/gpt-oss-20b", max_tokens=1024, on_call=record_usage)
agent = Agent(model, runner)
```

* The package imports no provider SDK and no networking, reads no key and no environment variable, writes no file or log and
  keeps no state between calls.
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

CI does not run these tests yet; the job is part of the next milestone.
