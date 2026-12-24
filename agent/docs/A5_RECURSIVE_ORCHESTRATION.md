# A5: controlled recursive orchestration (design)

**Status: design approved (D1-D8, 2026-12-24) and built in the three steps of section 15.** It was written against `main` at
`586bcc5` (tag `v1.0.0`). Section 17 says where the code differs from the text. Child delegation has run against real models
once, in the [smoke run of 2026-12-24](A6_CHAT_ADAPTER.md#first-run-2026-12-24): one small lookup each on Groq and Gemini.
Its limits, retries and stop paths were not exercised there.

A parent run may hand a part of its task to a child run. The child is the same `Agent` loop with fewer tools. The whole tree has one
budget, one ledger and one stop switch.

Two names to keep apart: "A5" here is the milestone; `AGENT_EXECUTION.md` also has a test row called `A5`. The tests below use the
prefix `RT` to avoid that.

## 1. Scope

In scope: creating child tasks, running them through the same loop, a depth limit, a tree-wide step / time / token budget, cycle
and duplicate detection, a parent-child ledger, propagation of child success, failure and timeout, a retry limit, user interrupt,
and safe stop conditions.

Not in scope: any change to A1-A4.2 behaviour; parallel children; persistence or resume; `PlannedAgent` as parent or child;
children that change anything; approvals inside a child; detecting that two differently worded tasks are the same; interrupting a
call that is already running; live API or real SDK use.

## 2. What happened before A5

Nothing in the repository created a child run. An application could register a tool whose handler calls `Agent.run`. These were
checked on `main` with a scripted model (no network):

| # | Observation | Consequence for this design |
|---|---|---|
| 1 | A nested run has its own counters. With `max_steps=2` on both, four model calls were made and both runs ended `done`. | A tree budget must exist outside `Limits`. |
| 2 | A handler that raises `ToolDenied` is recorded `unknown`, or `refused` when the tool is listed read-only. In both cases the parent ended `done` and `RunResult.ok` was True. | The tree needs its own `ok`. |
| 3 | An instruction-like child answer was recorded `withheld` by the parent's runner. | The normal tool-result path already screens a child's answer. |
| 4 | A runner placed in front of `ToolRunner` that raises `ToolDenied` yields `refused`, and the handler is not called. | Spawn checks and the tool budget can be enforced without editing the loop. |
| 5 | A `cancel` that turns True stops before the next tool or model call; a final answer already received is still returned. | `cancel` can carry the tree budget. |
| 6 | A model wrapper that raises ends the run `error` / `model_failed`. | Raising is the wrong way to report a spent budget. |
| 7 | A flagged task is refused before any model call. | A child task written by a model is screened like any task. |
| 8 | In a `PlannedAgent` step limited to one tool, a child started by that tool ran a tool **outside** the step. | Planned runs are excluded from this milestone. |

## 3. Design in one picture

```
Orchestrator.run(principal, task)
  Agent (node 1, depth 0)
    model   -> model gate  (counts the call, checks token reports)
    tools   -> runner gate (counts, refuses, checks spawn rules) -> ToolRunner -> handler
                                                                      |
                                        delegate_task(task) ----------+
                                          Agent (node 2, depth 1): same class, same loop, fewer tools
    cancel  -> checkpoint  (user, deadline, steps, tokens, chars)
```

The model gets one new ability: to **ask** for `delegate_task` with a short text. Whether a child exists, what it may use and how
long it may run are decided by the server.

### Why a tool, and not a change to the loop

| Option | Verdict |
|---|---|
| A tool, `delegate_task`, plus gates around the model and the runner | **Chosen.** Allow-list, permission, strict arguments, redaction, screening, records and trace apply as they are. No existing source file changes behaviour. |
| A new plan step kind | Rejected: changes `plan.py` and `planner.py`. |
| A subclass that catches the name in `_call_tool` | Rejected: a call that does not go through `ToolRunner`. |
| A new hook in `loop.py` | Held back. It would give exact character counting and a more exact state for failed children (section 12). |

## 4. Files

| File | Change |
|---|---|
| `agent/src/hermes_agent/tasktree.py` | new: budgets, policy, signatures, ledger, state transitions. Pure data, no I/O |
| `agent/src/hermes_agent/orchestrator.py` | new: the delegate tool, the two gates, the checkpoint, `report_tokens` |
| `agent/src/hermes_agent/__init__.py` | new exports only |
| `agent/tests/test_tree_*.py` | new |
| `loop.py`, `planner.py`, `plan.py`, `types.py`, `execution.py`, `approval.py`, `baseline/`, `adapters/`, `app/`, `ui/`, top-level `tests/` | **unchanged** |

Standard library and secbase only, no provider name in the source (`test_purity.py`).

## 5. Interfaces

```python
@dataclass(frozen=True)
class TreeBudget:                      # one for the whole tree
    max_steps: int = 24                # model calls                                     ceiling 100
    max_tool_calls: int = 48           # calls that reach the runner, delegations too    ceiling 500
    max_seconds: float = 180.0         # wall clock                                      ceiling 3600
    max_chars: int = 400_000           # model text, tool results, delegated tasks       ceiling 5_000_000
    max_tokens: Optional[int] = None   # None: not enforced                              ceiling 20_000_000


@dataclass(frozen=True)
class RecursionPolicy:
    max_depth: int = 1                 # the root is depth 0                             1..4
    max_nodes: int = 6                 # started nodes, the root included                2..32
    max_children: int = 3              # children one node may start                     1..8
    child_retries: int = 0             # further attempts of one child                   0..2
    child_tools: frozenset = frozenset()          # what a child may call, by name
    child_limits: Limits = Limits(max_steps=6, max_tool_calls=12, max_seconds=60.0)
    max_task_chars: int = 600          # a delegated task


class Orchestrator:
    def __init__(self, model, runner, *, budget=TreeBudget(), policy=RecursionPolicy(), limits=Limits(),
                 execution=ExecutionPolicy(), plan_policy=PlanPolicy(), delegate_permission="agent.delegate",
                 system_prompt=BASE_PROMPT, guard_factory=None, log=None, profile=None, tool_help=None,
                 clock=time.monotonic): ...

    def run(self, principal, task, *, correlation_id="", cancel=None) -> TreeResult: ...


def report_tokens(count: int) -> None:
    """Charge the tree that is running in this context. Outside a tree it does nothing."""
```

```python
@dataclass(frozen=True)
class AttemptRecord:                   # one attempt of one node: no text of any kind
    n: int
    stop: str                          # the run's own stop word
    detail: str
    steps: int
    tool_calls: int
    trace: tuple                       # TraceStep, as the run produced it
    call_records: tuple                # CallRecord, as the run produced it


@dataclass(frozen=True)
class TaskRecord:
    node: int                          # server-made, 1 is the root
    parent: Optional[int]
    depth: int
    signature: str                     # SHA-256 of the normalised task, never the task
    state: str                         # one of TaskState.ALL
    reason: str                        # a fixed word
    attempts: tuple                    # AttemptRecord; empty when the node never started


@dataclass(frozen=True)
class TreeResult:
    result: RunResult                  # the root's, unchanged
    stop: str                          # one of Stop.ALL (no new words)
    detail: str
    tasks: tuple                       # TaskRecord, in the order they were asked for
    steps: int
    tool_calls: int
    chars: int
    tokens: int
    seconds: float

    @property
    def ok(self) -> bool:              # stop is done AND every TaskRecord succeeded
        ...
```

### Construction is refused (`ValueError`) when

- a budget or policy number is a boolean, NaN, infinite, below its floor or above its ceiling;
- the runner already has a tool named `delegate_task`;
- `delegate_task` is listed in `execution.read_only_tools`;
- a `child_tools` name is unknown, is not in `execution.read_only_tools`, or `plan_policy.needs_approval` its permission;
- any tool of the runner needs approval under `plan_policy` (the root is a plain `Agent`, which asks nobody);
- `child_limits.max_task_chars` is smaller than `policy.max_task_chars`.

### The delegate tool

| Field | Value |
|---|---|
| name | `delegate_task` |
| permission | `agent.delegate` (nobody has it unless the application grants it) |
| arguments | `task`: str, at most `policy.max_task_chars` |
| told to the model | "Give one self-contained part of the task to a helper that can only read. It returns text." |
| result | the child's guarded answer, then redacted, cut and screened by `ToolRunner` like any result |

It is built per node, as a handler bound to that node, and is in the registry only when the node may still have children. The
application's registry and runner are not modified. Each node gets its own registry (the root: the application's tools plus
`delegate_task`; a child: `child_tools` plus `delegate_task` while `depth < max_depth`) over the same `authorize`, log, rate
limiter, profile and principal naming.

A child receives the task text and nothing else: none of the parent's transcript, results or notes. `limits` are the root's own,
as for `Agent`; they apply as well as the tree budget.

### The gates

**Model gate.** Around the model, one per node, one shared counter. It counts every attempt (retries included), adds the sizes of
the reply's text, arguments and `provider_state` to the tree's characters, and, when `max_tokens` is set, requires that
`report_tokens` was called during the call. It changes nothing that goes to the model. The one reply it changes is one that
reported no tokens: it is replaced by an empty stand-in, so that nothing of it is used (section 10).

**Runner gate.** In front of `ToolRunner`, with the attributes `Agent` uses (`registry`, `authorize`, `profile`, `run`). It can
only refuse, never allow. It refuses when the tool budget is spent, and, for a well-formed `delegate_task` from a principal who
may delegate, when a spawn rule fails: `depth`, `nodes`, `children`, `cycle`, `duplicate`, `tree_budget`. A refusal here happens
before the handler, so it is recorded `refused` (nothing happened) and the model gets today's fixed refusal sentence.

**Checkpoint.** The `cancel` callable of every run in the tree. For a node at depth `k` it returns True when:

| Condition | Reason | Lasts |
|---|---|---|
| the caller's `cancel` returned True, or raised | `user` | the whole tree |
| the tree deadline passed | `tree_seconds` | the whole tree |
| `tokens >= max_tokens`, or a call made no token report | `tree_tokens`, `tokens_unreported` | the whole tree |
| `chars > max_chars` | `tree_chars` | the whole tree |
| `steps >= max_steps - k` | `tree_steps` | this node |

The `- k` keeps one model call for each ancestor, so a child can not spend the call its parent needs to answer.

The tree deadline is `min(limits.max_seconds, budget.max_seconds)` from the start of the run. A child's `max_seconds` is
`min(child_limits.max_seconds, what is left)`.

## 6. State model

### Node states

```
asked for ──spawn rule fails──> REFUSED
    │
    └──> RUNNING ──> SUCCEEDED | INCOMPLETE | FAILED | TIMED_OUT | CANCELLED
              ^                                 │
              └──────── retry (section 8) ──────┘
```

Every state but `RUNNING` is final, apart from the one retry edge out of `FAILED`. A refused request is kept in the ledger but is
not a started node: it does not count against `max_nodes`.

| The run ended | And | Node state | Reason |
|---|---|---|---|
| `done` | nothing below applies | `SUCCEEDED` | |
| `done` | a record is `unknown` or withheld; or a tool's last record is `refused` or `failed`; or there were calls and none is `done`; or any child entry is not `SUCCEEDED` | `INCOMPLETE` | `incomplete` |
| `cancelled` | checkpoint said `user` | `CANCELLED` | `user` |
| `cancelled` or `budget` | seconds (its own or the tree's) | `TIMED_OUT` | `seconds`, `tree_seconds` |
| `cancelled` | any other checkpoint reason | `FAILED` | that reason |
| `input_refused`, `denied`, `loop_detected`, `error`, `output_withheld`, `budget` | | `FAILED` | the run's `detail` |
| orchestration code raised | | `FAILED` | `internal` |

The first matching row from the checkpoint rows wins over the run's own words.

### The tree's result

| Situation | `TreeResult.stop` | `detail` |
|---|---|---|
| root answered, every entry succeeded | `done` | the root's |
| root answered, some entry did not succeed | `done` | `incomplete` (`ok` is False) |
| root stopped by checkpoint `user` | `cancelled` | `cancelled` |
| root stopped by checkpoint `tree_seconds`, `tree_steps`, `tree_tokens`, `tree_chars` | `budget` | that word |
| root stopped by `tokens_unreported` | `error` | `tokens_unreported` |
| anything else | the root's | the root's |

## 7. Child success, failure and timeout

| Child state | What the handler does | What the parent records | What the parent's model is told |
|---|---|---|---|
| `SUCCEEDED` | returns the child's answer | `done` (or `done`, withheld, if screened out) | the answer as untrusted data |
| `INCOMPLETE`, `FAILED`, `TIMED_OUT`, `CANCELLED` | raises `ToolDenied` with a fixed word; the answer is dropped | `unknown` | today's fixed "did not succeed" sentence, never why |
| `REFUSED` | not called (runner gate) | `refused` | today's fixed refusal sentence |

`delegate_task` is never listed read-only, so the loop never retries it by itself, and the same arguments are never run twice in
one run. A child that failed shows as `unknown` although, in this milestone, it could not have changed anything. That is
conservative on purpose: it is the only honest state once children may write. Each failure counts toward `max_denials`, and
`ToolRunner` logs it as `TOOL_DENIED`.

## 8. Retry

Retries belong to the orchestrator. `child_retries` further attempts, default none, and only when all of these hold:

1. the attempt ended `error` / `model_failed`;
2. it started no child (a second attempt would meet its own grandchildren as duplicates);
3. every tool it could call other than `delegate_task` is read-only (guaranteed at construction);
4. the checkpoint allows another call.

A retry is a new `AttemptRecord` on the same node, spends the same tree budget, and is not a duplicate. Timeouts, budgets, refusals,
loops, withheld output, incomplete answers and cancels are never retried. `ExecutionPolicy.model_retries` still works inside an
attempt. The root is never retried.

## 9. Cycles and duplicates

`signature = SHA-256(casefold(NFKC(strip_invisible(task)), with all whitespace collapsed to one space and trimmed))`

- **Cycle:** the signature of any ancestor, the root task included. Checked first.
- **Duplicate:** the signature of any other node that was started, whatever became of it. No cached answer is returned.

Both are refused before the child exists. This catches exact and near-exact repeats only: a reworded or translated task passes, and
so do look-alike letters that NFKC does not fold. So do texts that differ only by a zero-width joiner, a zero-width non-joiner
or a variation selector: these can carry meaning and are kept. **Termination does not rest on this check.** It rests on `max_depth`,
`max_nodes` and the tree budget.

## 10. Safe stop conditions

| Condition | Where | Effect |
|---|---|---|
| User interrupt | checkpoint | nothing new starts; running nodes end `CANCELLED` from the deepest up |
| Tree deadline | checkpoint | same, `TIMED_OUT` |
| Model calls spent | checkpoint | that node stops; ancestors keep their one call |
| Token budget spent | checkpoint | tree stops |
| Token budget set and a call reports nothing | model gate | that reply is discarded, tree stops (`tokens_unreported`) |
| Characters spent | checkpoint | tree stops |
| Tool calls spent | runner gate | further calls refused; the model may still answer |
| Depth, nodes, children, cycle, duplicate | runner gate | that spawn refused |
| Too many failures or refusals | loop (today) | that node ends |
| Repeated call | loop (today) | that node ends |
| `Orchestrator.run` called while a tree is already running in this context | orchestrator | refused: no tree inside a tree |

The caller's `cancel` can not stop a model call or a tool that is in progress. `KeyboardInterrupt` and other `BaseException`s pass
through: there is no `TreeResult`, and the context is reset.

### Tokens

`Turn` carries no usage, so the core can not measure tokens. The application reports them, for example:

```python
on_call=lambda c: report_tokens(c.input_tokens + c.output_tokens + c.cache_read_tokens + c.cache_write_tokens)
```

A count that is not a non-negative integer is treated as no report. The budget is checked before a call, so one call can overshoot
it. A call that failed reports zero with the Claude adapter, although the provider may still charge for it. A report made from
another thread does not reach the tree and fails closed.

## 11. Invariants

| # | Invariant |
|---|---|
| INV1 | `Agent` and `PlannedAgent` used without the orchestrator behave as before; the existing tests pass unchanged. |
| INV2 | Every child starts through `delegate_task`, after `ToolRunner` has checked allow-list, permission and arguments. |
| INV3 | A child has the same principal, and its tools are never more than its parent's. Child tools are read-only and need no approval. |
| INV4 | Depth, started nodes and children per node never exceed the policy. |
| INV5 | Model calls and calls reaching the runner never exceed the tree budget. No call starts after the deadline or a cancel. Characters and tokens can overshoot by one call. |
| INV6 | No node has an ancestor's signature; no two started nodes share one. |
| INV7 | A child's answer reaches its parent only if the child `SUCCEEDED`, and only through `ToolRunner`'s redaction and screening. |
| INV8 | A child that did not succeed reaches the parent as a fixed sentence, never a reason. |
| INV9 | `TreeResult.ok` is True only if the root is `done` and every ledger entry is `SUCCEEDED`. |
| INV10 | Every node in a `TreeResult` is in a final state. |
| INV11 | Ledger, events and trace hold no task text, argument, result or model words. |
| INV12 | The gates can only narrow what `ToolRunner` allows. |
| INV13 | Every tree ends: nodes, model calls and tool calls are finite. This assumes each model call and tool call returns. |

## 12. Failure cases

| # | Case | Outcome |
|---|---|---|
| X1 | A model delegates its own task again, or an ancestor's | refused `cycle` |
| X2 | Two branches ask for the same subtask | the second refused `duplicate` |
| X3 | A model rewords a task endlessly | stopped by `max_nodes`, `max_children`, `max_denials` or the budget |
| X4 | A tool result injects "delegate this: ..." | the child can only use `child_tools`, all read-only; the text is screened; screening is heuristic |
| X5 | A child asks for a tool outside `child_tools` | unknown to its registry: refused |
| X6 | A child answer carries instructions | the child's own output guard withholds it: child `FAILED` / `output_guard`, parent `unknown`. A guard that lets it pass leaves the parent's runner to withhold it |
| X7 | The first child spends the budget | later spawns refused `tree_budget`; each ancestor keeps one call |
| X8 | A child hangs inside a tool or a model call | not interrupted; the tree times out at the next checkpoint. Timeouts belong to the tool and the adapter |
| X9 | A model call inside a child raises | that attempt `error`; retried only under section 8 |
| X10 | `cancel` raises | treated as a cancel (today's rule) |
| X11 | The user cancels while a grandchild runs | all three end `CANCELLED`; the root does not make another model call |
| X12 | A delegated task encodes to more than `max_argument_chars` as JSON | today's rule ends that node: `error` / `arguments_too_large`. Non-ASCII text grows about six times when encoded |
| X13 | An application tool handler calls `Agent.run` itself | a fresh budget, outside the tree: today's behaviour. The orchestrator can not see it |
| X14 | An application tool handler calls `Orchestrator.run` | `run` raises, so that tool call fails |
| X15 | Orchestration code raises inside the handler | node `FAILED` / `internal`; parent records `unknown`; tree not `ok` |
| X16 | One orchestrator, several threads | each `run` has its own tree; the rate limiter and the log are shared, as today |
| X17 | The root's answer says a failed part was done | the root's words are not verified; `TreeResult.ok` is False |

### What will still not be guaranteed

- A child's answer is not checked for truth.
- Screening is a heuristic and looks at one text at a time.
- A strict success rule discards an answer that a model recovered well (one refused call with no later success of that tool).
- `max_chars` for the tree counts the parts named in section 5, not the envelope around them, so it is a little lower than the sum
  of the per-run counts.
- Calls the loop refuses itself (unknown outcome, repeat) never reach the runner, so the tree's tool count does not include them.
  They are bounded by each run's own limits.

## 13. Events

`CHILD_SPAWN_REFUSED` (depth, reason), `CHILD_NOT_SUCCEEDED` (node, depth, state, reason), `TREE_STOPPED` (reason, steps,
tool_calls). Kinds and counts only, all under the root's correlation id. Today's events, `AGENT_STOPPED` among them, still occur
per node.

## 14. Test plan

Offline, scripted model, fake clock. No network, no key, no provider SDK.

| # | Setup | Expected |
|---|---|---|
| RT1 | root delegates once, child answers | both `SUCCEEDED`, `ok`, ledger of two, child answer reaches the root inside the untrusted envelope |
| RT2 | the existing agent suite, unchanged | passes |
| RT3 | each policy and budget field: 0, -1, True, NaN, inf, above ceiling | `ValueError` |
| RT4 | each construction refusal of section 5 | `ValueError` |
| RT5 | a principal without `agent.delegate` | tool not listed, call refused, no ledger entry |
| RT6 | `max_depth` 1 and 2 | the tool is absent at the last depth; a forced call is refused |
| RT7 | `max_nodes`, `max_children` at and above the limit | exact refusal, handler not called |
| RT8 | four delegations in one reply, budget for two | two run, two refused `tree_budget`, root still answers |
| RT9 | child tries to use every remaining model call | ancestors each get one; exact counts |
| RT10 | grandchild, then the child continues | the reservation still holds |
| RT11 | tool budget spent | refused, model can answer, handler count exact |
| RT12 | tree deadline passes inside a child (fake clock) | child `TIMED_OUT`, no further call anywhere, `budget` / `tree_seconds` |
| RT13 | character budget passed by a child's results | tree stops before the next call |
| RT14 | tokens: reported, exceeded, missing, negative, boolean, from another thread | exact stop words; missing fails closed |
| RT15 | same task, changed case, spacing, zero-width characters | `duplicate` |
| RT16 | child repeats the root task; grandchild repeats the child's | `cycle` |
| RT17 | child `INCOMPLETE`, `FAILED`, `TIMED_OUT`, withheld | parent `unknown`, answer absent from the parent transcript, `ok` False |
| RT18 | instruction-like child answer | parent record withheld; not `ok` |
| RT19 | instruction-like delegated task | child `FAILED` / `task_flagged`, no model call |
| RT20 | child model raises, `child_retries` 0, 1, 2 | attempts exact; budgets spent; no retry after a grandchild |
| RT21 | every non-retriable ending with `child_retries=2` | one attempt |
| RT22 | cancel before the run, between calls, inside a grandchild, raising | `CANCELLED` everywhere it applies; no new node |
| RT23 | `KeyboardInterrupt` from a child's tool | propagates; a following run works |
| RT24 | `Orchestrator.run` inside a tool; two runs on two threads | refused; independent ledgers |
| RT25 | secrets (built at run time) in task, result and answer | absent from ledger, events and trace; redacted on the way to a model |
| RT26 | adversarial model: random names, arguments and delegations, many seeded runs | INV4, INV5, INV6, INV9, INV10 hold in every run |
| RT27 | arguments over `max_argument_chars` | `arguments_too_large`, no child |

Also: `test_purity.py` green with the new files; the 165 parity tests green; `scripts/check_repo_hygiene.py` clean; a mutation
check that removes each gate and each row of the checkpoint and shows a test failing.

## 15. Rollout

The feature is opt-in: it exists only for an application that builds an `Orchestrator` **and** grants `agent.delegate`.

| Step | Content | Done when |
|---|---|---|
| M1 | `tasktree.py`: budgets, policy, signatures, ledger, transitions | RT3, RT15, RT16 (data level) pass |
| M2 | `orchestrator.py`: delegate tool, gates, checkpoint, propagation, interrupt | RT1, RT2, RT4-RT13, RT16-RT19, RT22-RT24, RT27 pass |
| M3 | retry, `report_tokens`, events, adversarial and mutation checks, status in this file | RT14, RT20, RT21, RT25, RT26 and the rest of section 14 pass |

M1 is `tasktree.py` (pull request 24) and M2 is `orchestrator.py` (pull request 25). M3 completes both.

Each step: its own branch and pull request, CI green, explicit approval before push and before merge. Rollback is a revert of that
pull request: no other module depends on the new ones, and nothing is stored.

Later, each with its own design: planned parents and children, write tools in a child with approval, parallel children,
scenarios in `agent/evals`, a live evaluation.

## 16. Approval checkpoint

All eight were approved as recommended on 2026-12-24. This approved the design; each step of section 15 was approved on its own.

| # | Decision | Approved |
|---|---|---|
| D1 | Tool and gates with no change to the loop, or add a hook to `loop.py` | tool and gates |
| D2 | Leave `PlannedAgent` out of this milestone | yes (observation 8) |
| D3 | Children read-only; no approval-gated tool anywhere in an orchestrated runner | yes; an application that needs approvals stays on `PlannedAgent` |
| D4 | Token budget: optional, reported by the application, fail closed, all four counts | yes; the alternative is characters only |
| D5 | Strict success: an `INCOMPLETE` child's answer is not passed up | yes, matches "withheld is not success" |
| D6 | Defaults: depth 1, nodes 6, children 3, retries 0, budgets of section 5 | yes, raise after use |
| D7 | Duplicates are refused, not answered from a cache | yes |
| D8 | A failed child is `unknown` to its parent and logs `TOOL_DENIED` (severity alert) | accept for now; changing it needs the hook of D1 or a secbase change |

## 17. What the implementation settled

| Subject | As built |
|---|---|
| RT18 / X6 | With the default guard the child's own output guard answers first (see X6). Both paths are tested. |
| The runner | It must be a `ToolRunner` (a subclass keeps its own checks). Its tools are taken as they are when the orchestrator is built; one registered later is not seen. |
| Further refusals at construction | A budget, policy or limits of the wrong type, and an empty `delegate_permission`. |
| Tool budget | A call to a name the node does not have counts too. |
| A token report | It is for the model call if it arrives during that call. A tool's report adds to the total and does not count for a model call. |
| A child whose model call raised and reported nothing | The child is `FAILED` / `model_failed` (the run's own words), is not tried again, and the tree stops at the next checkpoint. |
| `TREE_STOPPED` | Recorded once per run, when a reason that stops the whole tree was latched or the checkpoint ended the root. A child stopped by its share of the model calls is `CHILD_NOT_SUCCEEDED` only. |
| Event severity | The three new kinds are not in secbase's table, so they are `warn`. |

## Appendix: not verified

- Behaviour with a real model (whether it delegates sensibly) and real token numbers. The smoke run of 2026-12-24 saw one
  small delegation on each of two models, which is too little to judge either.
- Thread safety of the shared rate limiter and security log.
- Whether an application's model callable keeps the context across its own threads.
