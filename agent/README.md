# hermes-agent-core

A bounded agent loop. The model asks; the server decides. Every security decision (the tool allow-list, the caller's permission,
argument validation, redaction, screening, the output guard, the events) comes from [`secbase`](../baseline); this package adds the
loop, its limits, planned runs with approval gates, the trace, and a record of what happened to each tool call.

Status: slices A1 (the loop kernel, `Agent`), A2 (planned runs, `PlannedAgent`) and A3 (execution outcomes and recovery). Read
[docs/AGENT_CORE.md](docs/AGENT_CORE.md), [docs/AGENT_PLANNING.md](docs/AGENT_PLANNING.md) and
[docs/AGENT_EXECUTION.md](docs/AGENT_EXECUTION.md) for the guarantees and, as important, for what they do not do yet.

```
pip install ./baseline ./agent[test]
cd agent && python -m pytest -q
cd agent && python -m evals          # offline evaluation with a scripted model: see evals/README.md
```
