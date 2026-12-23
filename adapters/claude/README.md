# hermes-claude-adapter

Turns a Claude Messages API client into the model callable of the [agent loop](../../agent/docs/AGENT_CORE.md). Design:
[AGENT_MODEL_ADAPTER.md](../../agent/docs/AGENT_MODEL_ADAPTER.md).

**Tested only against a fake client.** No request has ever been sent to the real API with this package.

```python
from hermes_agent import Agent, ExecutionPolicy
from hermes_claude_adapter import ClaudeModel

# `client` is yours. Create it with its own retries off: the loop does the retrying.
model = ClaudeModel(client, model="claude-opus-5-5", on_call=record_usage)
agent = Agent(model, runner, execution=ExecutionPolicy(model_retries=0))
```

* The package imports no provider SDK, reads no key and no environment variable, writes no file or log and keeps no state
  between calls. Where the request goes and what credential it carries are properties of the client you pass in.
* It sends only `model`, `max_tokens`, `system`, `messages`, `tools` and `output_config.effort`.
* A failed call raises `ModelCallFailed(kind)` with a fixed word; the provider's message is not kept.
* A truncated, refused or otherwise unfinished reply gives an empty turn: no tool runs from it.
* A live call would send the task and tool results to the provider. The loop's redaction is not complete (a generic
  `password = ...` line is not removed), so do not point this at real data without deciding that on purpose.

## Tests

From a checkout (the agent and secbase are taken from this repository when they are not installed):

```bash
cd adapters/claude
python -m pytest -q
python tools/mutation_check.py     # switches one rule off at a time; every mutant must be caught
python -m claude_evals             # the offline evaluation through this adapter: claude_evals/README.md
```

To install, give pip all three local packages together, so that none is looked up in a package index:

```bash
pip install ./baseline ./agent ./adapters/claude
```

## Live evaluation

`python -m claude_live` runs 13 tasks against the real API. It costs money, is opt-in, never runs in CI and has not been run
yet: [claude_live/README.md](claude_live/README.md).
