# Agent core (slice A1): the loop kernel

This is the first piece of the agent: a bounded loop that asks a model what to do, lets it ask for tools, and keeps every
decision about safety on the server. It uses `secbase` for the security decisions and adds nothing to it.

```
task -> screen -> envelope -> model -> (tool call -> ToolRunner -> envelope -> model)* -> output guard -> answer
```

## What the loop guarantees, whatever the model does

| Guarantee | Where it comes from |
|---|---|
| The model never runs anything. It *asks*; the allow-list, the caller's permission and strict argument checks decide. | `secbase.core.tools.ToolRunner` |
| A tool's output reaches the model only as untrusted data, redacted and screened. An instruction-like result is replaced by a fixed marker. | `ToolRunner` + `secbase.core.envelope` |
| A call that did not succeed is answered with a fixed sentence: refused, failed, or not known whether it happened. Never why, and a name the model chose is never echoed back. | `loop.py` |
| Every attempt at a call is recorded with a state, and a call that may have happened is not made again in the same run. | `execution.py`, [AGENT_EXECUTION.md](AGENT_EXECUTION.md) |
| The run is bounded: model calls, tool calls, calls per reply, wall clock, text volume, repeated calls, refused calls. A limit of zero, below zero, a boolean or above its ceiling is refused when the `Limits` is built. | `types.Limits`, `HARD` |
| The final answer goes through the output guard. A refusal is one fixed fallback, never a reason. | `secbase.core.outputguard` |
| The task is screened and stripped of secrets before the model sees it; an instruction-like task is refused and the model is never called. | `secbase.core.screening`, `redaction` |
| The trace and the events carry kinds, counts and tool names. Never the task, an argument, a result or the model's words. | `TraceStep`, `AGENT_STOPPED` |
| A model reply in a shape the loop does not recognise ends the run; nothing from it is run. | `Agent._read_turn` |
| One agent serves several callers at once; a run keeps no state after it ends. | tests |

## Stop reasons

`done` · `budget` (detail: `steps`, `tool_calls`, `calls_per_turn`, `seconds`, `chars`, and in request mode `probes`: a listed write could not be read back) · `denied` · `loop_detected` · `error`
(detail: `model_failed`, `tool_failed`, `too_many_failures`, `bad_turn`, `bad_arguments`, `arguments_too_large`, `empty_answer`) · `output_withheld` ·
`cancelled` · `input_refused` (detail: `bad_task`, `task_too_long`, `task_flagged`). Every run that does not finish leaves one
`AGENT_STOPPED` event with these words. The specific reason for a refused tool call is in secbase's `TOOL_DENIED` event.

## Using it

```python
from hermes_agent import Agent, Limits
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner

registry = ToolRegistry()
registry.register(Tool("lookup", "read", {"id": Param("int", minimum=1)}, lambda id: f"record {id}"))
runner = ToolRunner(registry, authorize=lambda principal, permission: permission in principal.permissions)
agent = Agent(model, runner, limits=Limits(max_steps=8), tool_help={"lookup": "Returns one record by its number."})
result = agent.run(principal, "Find record 7 and summarise it.", correlation_id=request_id)
result.text, result.stop, result.trace
```

`model` is any callable `model(system, transcript, tools) -> Turn`. A provider adapter wraps a provider's client in it; the loop
never imports one. The first is [adapters/claude](../../adapters/claude/README.md), so far tested only against a fake client.

An adapter may need its own reply back on the next call. It returns it as `Turn.provider_state`, a string the loop never reads:
it counts against `Limits.max_chars`, is copied to that reply's `Message`, and goes nowhere else.

## What this slice does not do

- **No planning of its own.** In `Agent` the model decides each step; the loop only bounds it. A plan as validated data, with
  approval gates, is `PlannedAgent` (slice A2): [AGENT_PLANNING.md](AGENT_PLANNING.md).
- **No files, no code execution, no memory.** Later slices. Until then the only tools are the ones an application registers.
- **No live provider call.** Tests use a scripted model. A model that is persuaded to misbehave is the case the loop is tested against;
  how often a real model misbehaves is not measured here.
- **A running tool is not interrupted.** The wall clock is checked between calls. A handler that hangs holds the run; per-tool
  timeouts belong with a later executor slice.
- **The trace is not a replay.** It says what happened, in order, with no content, so that it is safe to keep. Keeping the content
  of a run (to replay or audit it) needs a retention decision and comes with persistence.
- **Calls run one at a time.** No parallel tool calls.
- **Arguments from untrusted text.** If a tool result (data) influences what the model asks for next, that call is still held to the
  allow-list, the caller's permission and the argument schema, but a call that is *allowed* and *well formed* will run. The loop
  cannot tell that the model was nudged; keep dangerous tools behind permissions the caller does not have, or use `PlannedAgent`,
  where such a tool needs approval.
- **The task screening can refuse an honest task** that happens to read like an attack (for example one that quotes an injection
  string to study it). The run then ends with `input_refused`; nothing runs.
- **It does not check that an answer is true.** A `VerificationPolicy` reports whether the actions of a run worked, not whether
  what the answer says is right: [SELF_VERIFICATION_DESIGN.md](SELF_VERIFICATION_DESIGN.md).

## Tests

`pytest` in this folder (standard library + secbase only). `python tools/mutation_check.py` switches defences off one at a time
and expects the tests to notice; it is a development tool and is not run by CI.
