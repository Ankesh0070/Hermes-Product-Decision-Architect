# hermes-agent-core

A bounded agent loop. The model asks; the server decides. Every security decision (the tool allow-list, the caller's permission,
argument validation, redaction, screening, the output guard, the events) comes from [`secbase`](../baseline); this package adds the
loop, its limits, planned runs with approval gates, delegation to read-only child runs, the trace, and a record of what happened to
each tool call.

Status: slices A1 (the loop kernel, `Agent`), A2 (planned runs, `PlannedAgent`), A3 (execution outcomes and recovery), the offline
part of A4 (the [Claude adapter](../adapters/claude/README.md) and the [evaluation harness](evals/README.md)) and A5 (child runs,
`Orchestrator`). A4's live run, against Claude, has not been made: see
[docs/AGENT_MODEL_ADAPTER.md](docs/AGENT_MODEL_ADAPTER.md). The loop and one child run have run against real models only in the
[chat adapter](../adapters/chat/README.md)'s smoke run of 2026-12-24, on Groq and on Gemini; planned runs, approval gates and
recovery have not. Read [docs/AGENT_CORE.md](docs/AGENT_CORE.md), [docs/AGENT_PLANNING.md](docs/AGENT_PLANNING.md),
[docs/AGENT_EXECUTION.md](docs/AGENT_EXECUTION.md) and
[docs/A5_RECURSIVE_ORCHESTRATION.md](docs/A5_RECURSIVE_ORCHESTRATION.md) for the guarantees and, as important, for what they do not
do yet.

```
pip install ./baseline ./agent[test]
cd agent && python -m pytest -q
cd agent && python -m evals          # offline evaluation with a scripted model: see evals/README.md
```

## Checking what a run did

`Agent(..., verification=VerificationPolicy())`, and the same for `PlannedAgent`, adds `RunResult.verification`: whether every
action the run tried worked (`actions`), which calls had or may have had an effect (`effects`), and the checks behind it. It is
off by default. With it on, a write that is not conclusively confirmed (unknown outcome, or a result that is withheld, cut,
partial, invalid or unchecked) is never reported as passed, is not made again, and further writes that could repeat it are
refused: by resource where a contract names it, otherwise the whole tool. On its own it does not read the answer, so it never
says `verified`. An application should tell its user about `effects` from these records, not from the model's words.
Design and limits:
[docs/SELF_VERIFICATION_DESIGN.md](docs/SELF_VERIFICATION_DESIGN.md).

The application can say more about a tool with a `ToolContract`: what a call touches (`resources`), when it must not run
(`precheck`), what a right result looks like (`validate`), how long a read stays usable (`max_age_seconds`), and which read-only
call shows whether a write of unknown outcome happened (`probe`). Contracts are code, not something the model can see or change.
A precheck can only refuse, never allow or approve, and a write is never made a second time. A probe's judge must answer
`PASSED` only for something this write alone could have produced: a value that was there before looks the same.

```python
resources = lambda args: ("note:" + args["id"],)
contracts = {
    "read_note": ToolContract(resources=resources, max_age_seconds=60),
    "save_note": ToolContract(resources=resources,
                              probe=Probe("read_note", lambda args: {"id": args["id"]},
                                          lambda args, text: Verdict.PASSED if text == args["text"] else Verdict.FAILED)),
}
Agent(model, runner, execution=ExecutionPolicy(read_only_tools=frozenset({"read_note"})),
      verification=VerificationPolicy(contracts=contracts))
```

### Checking the answer too

`VerificationPolicy(require_claims=True)` asks the model for typed parts in place of free text, builds the answer from them and
checks each one ([the V3 design](docs/SELF_VERIFICATION_V3_DESIGN.md)). The sentence about a write is written by the server from
the records. A sentence the model wrote is checked against its evidence and is never `verified`, however well it is backed.

By default it **reports**; it is not a gate. An answer with a wrong figure is still delivered, with `claims` `contradicted` and
`ok` `True`: read `verification.claims`, `advice` and `notices` and decide what to show. The one exception: while a write is not done or not
known, or a plan step did not finish, a sentence of the model's that announces an action or a check is left out. That rests on
a word list (English; add your own with `Wording`), so it can be passed by paraphrase.

### Refusing an answer that fails (`enforce`)

```python
VerificationPolicy(mode="enforce", require_claims=True, contracts=contracts,
                   max_corrections=1,          # 0 to 2 further model calls
                   on_escalate=None)           # (principal, Escalation): told, never asked
```

Off unless asked for ([design](docs/V3B_ENFORCE_DESIGN.md)). A reply with a failed check is never delivered. The model may be
asked again, and from then on only tools listed as read-only, needing no approval, are run. If it still fails, or a budget runs
out, or a check breaks, the run stops `Stop.UNVERIFIED` and the text is a fixed sentence plus one line for every write and every
unfinished plan step. A delivered answer labels the model's unchecked sentences "Not verified:" and says any write it left out.
It checks evidence, not meaning, and a sentence the model wrote is still never `verified`.

It has been tested with scripted and fake models only. Measure it on your own model before relying on it: a model that often
misses the reply shape will have good runs stopped.

## Delegating to a child run

A run can hand a self-contained part of its task to a child run. The child is the same loop with fewer tools, and the parent and
every child share one budget. It is off unless you build an `Orchestrator` **and** your `authorize` grants `agent.delegate`.

```python
from dataclasses import dataclass

from hermes_agent import ExecutionPolicy, Orchestrator, RecursionPolicy, TreeBudget
from hermes_agent.testing import ScriptedModel, call, say, use
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner


@dataclass(frozen=True)
class User:
    id: str
    permissions: frozenset


registry = ToolRegistry()
registry.register(Tool("lookup", "read", {"key": Param("str", max_len=100)}, lambda key: f"{key} is 7"))
runner = ToolRunner(registry, authorize=lambda user, permission: permission in user.permissions)

# A scripted stand-in for a model: the parent delegates, the child looks the value up, the parent answers.
model = ScriptedModel([
    use(call("delegate_task", task="Look up the value of a.")),
    use(call("lookup", key="a")),
    say("a is 7"),
    say("The value of a is 7."),
])

orchestrator = Orchestrator(
    model, runner,
    budget=TreeBudget(max_steps=10),                                  # model calls, for parent and children together
    policy=RecursionPolicy(child_tools=frozenset({"lookup"})),        # what a child may call: nothing unless listed
    execution=ExecutionPolicy(read_only_tools=frozenset({"lookup"})),
)
result = orchestrator.run(User("u1", frozenset({"read", "agent.delegate"})), "What is the value of a?")

assert result.ok and result.text == "The value of a is 7."
assert [task.state for task in result.tasks] == ["succeeded", "succeeded"]
```

**Tools and permissions**

- The parent gets the tools the runner holds when the `Orchestrator` is built, plus `delegate_task`. A tool registered later is not
  seen.
- A child gets only `child_tools`, each of which must also be listed in `read_only_tools`. It runs as the same caller.
- No tool of the runner may need approval under the `PlanPolicy` (by default only the `read` permission runs without it). An
  application that needs approvals stays on `PlannedAgent`, which has no child runs.

**Limits** (defaults)

- `TreeBudget`: 24 model calls, 48 tool calls, 180 seconds and 400,000 characters for the whole tree; no token limit.
- `RecursionPolicy`: depth 1, 6 runs in all, 3 children per run, no retry, tasks of up to 600 characters.
- One model call is kept back for every parent, so a child can not spend the call its parent needs to answer. A repeated task is
  refused.

**Reading the result**

- Check `result.ok`, not only `result.stop`: a parent can answer (`done`) although a child failed or was refused, and `ok` is then
  False.
- `result.tasks` lists every run that was asked for, with its state and a fixed reason word. It holds no task text.

**Optional**

- Tokens: set `TreeBudget(max_tokens=...)` and call `report_tokens(count)` inside every model call. With a limit set, a reply that
  reports nothing is discarded and the whole tree stops. With the Claude adapter:

  ```python
  on_call=lambda c: report_tokens(c.input_tokens + c.output_tokens + c.cache_read_tokens + c.cache_write_tokens)
  ```

- Retry: `RecursionPolicy(child_retries=1)` tries a child again after a failed model call, if it started no child of its own.
- Stop: pass `cancel=` to `run`. It is checked between calls; a call already running is not interrupted.

A child's answer is not checked for truth, screening is a heuristic, and children run one after another.
