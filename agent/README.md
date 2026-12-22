# hermes-agent-core

A bounded agent loop. The model asks; the server decides. Every security decision (the tool allow-list, the caller's permission,
argument validation, redaction, screening, the output guard, the events) comes from [`secbase`](../baseline); this package adds the
loop, its limits and its trace.

Status: slice A1 (the loop kernel). Read [docs/AGENT_CORE.md](docs/AGENT_CORE.md) for the guarantees and, as important, for what it
does not do yet.

```
pip install ./baseline ./agent[test]
cd agent && python -m pytest -q
```
