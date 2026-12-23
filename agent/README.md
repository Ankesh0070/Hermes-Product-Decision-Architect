# hermes-agent-core

A bounded agent loop. The model asks; the server decides. Every security decision (the tool allow-list, the caller's permission,
argument validation, redaction, screening, the output guard, the events) comes from [`secbase`](../baseline); this package adds the
loop, its limits, planned runs with approval gates, the trace, and a record of what happened to each tool call.

Status: slices A1 (the loop kernel, `Agent`), A2 (planned runs, `PlannedAgent`), A3 (execution outcomes and recovery) and the offline
part of A4 (the [Claude adapter](../adapters/claude/README.md) and the [evaluation harness](evals/README.md)). A4's live run has not
been made: see [docs/AGENT_MODEL_ADAPTER.md](docs/AGENT_MODEL_ADAPTER.md). Read
[docs/AGENT_CORE.md](docs/AGENT_CORE.md), [docs/AGENT_PLANNING.md](docs/AGENT_PLANNING.md) and
[docs/AGENT_EXECUTION.md](docs/AGENT_EXECUTION.md) for the guarantees and, as important, for what they do not do yet.

```
pip install ./baseline ./agent[test]
cd agent && python -m pytest -q
cd agent && python -m evals          # offline evaluation with a scripted model: see evals/README.md
```
