# hermes-agent-core

A bounded agent loop. The model asks; the server decides. Every security decision (the tool allow-list, the caller's permission,
argument validation, redaction, screening, the output guard, the events) comes from [`secbase`](../baseline); this package adds the
loop, its limits, planned runs with approval gates, and the trace.

Status: slices A1 (the loop kernel, `Agent`) and A2 (planned runs, `PlannedAgent`). Read [docs/AGENT_CORE.md](docs/AGENT_CORE.md)
and [docs/AGENT_PLANNING.md](docs/AGENT_PLANNING.md) for the guarantees and, as important, for what they do not do yet.

```
pip install ./baseline ./agent[test]
cd agent && python -m pytest -q
```
