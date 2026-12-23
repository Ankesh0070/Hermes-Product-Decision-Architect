# Agent core (slice A3): execution outcomes and recovery

**Status: implemented.** Base: `main` at `40a86b1`; the line numbers in section 7 are those of the base.

## 1. Scope

In: execution outcomes, recovery behaviour, a record of every tool call, retries, fault-injection tests.

Out: a model provider, file or code tools, memory, persistence or resume, timeouts, parallel steps, re-planning, any change to
the output guard or to a leak guard, and anything under `app/`, `ui/` or the top-level `tests/`.

## 2. What happens today

Each line was reproduced on the base commit with a scripted model and in-memory tools.

| Case | Today |
|---|---|
| A tool handler raises | the model is told the call "was not allowed"; three of them end the run `denied` |
| A handler writes, then raises | reported `call_refused`, although the write happened |
| The model asks again after such a failure | the handler runs again: three writes in one run |
| A handler writes, then raises `ToolDenied` itself | reported as refused |
| A result can not be turned into text after the handler ran | the run ends `error` / `tool_failed`; nothing says the write happened |
| One model call fails after a completed write | the run ends; running the task again writes a second time |

## 3. State contract

### 3.1 Call states

Every call the agent hands to the runner, or refuses itself, gets one `CallRecord` per attempt.

| State | Meaning | Effect |
|---|---|---|
| `done` | the handler returned | it ran. `withheld=True` when its result can not be used |
| `refused` | turned down before the handler was entered, or turned down by a tool listed as read-only | none |
| `failed` | a listed read-only tool raised | none, by the application's declaration |
| `unknown` | any other call whose handler was, or may have been, entered and did not return a usable reply | it may or may not have happened |

`done` means the handler returned. It does not mean the effect was verified.

A call that ends the run before it is attempted (a run limit, the repeat limit, too many calls in one reply) has no record.

### 3.2 Types

```python
class CallState:
    DONE, REFUSED, FAILED, UNKNOWN = "done", "refused", "failed", "unknown"

@dataclass(frozen=True)
class CallRecord:
    n: int                 # the number of the call in this run
    step: int              # the plan step's position, 0 outside a plan
    tool: str              # the registered name, or "(unknown)"
    attempt: int           # 1, higher for a retry
    state: str             # one of CallState
    withheld: bool = False

@dataclass(frozen=True)
class ExecutionPolicy:
    read_only_tools: frozenset = frozenset()   # by tool name; a tool not listed is assumed to have effects
    model_retries: int = 0                     # 0 to 3
    tool_retries: int = 0                      # 0 to 3
```

`RunResult` gains `call_records: tuple = ()`. Records carry no arguments, results, model text or exception text.
`ExecutionPolicy` refuses a single string as the tool set, a boolean, a negative number and a value above 3.

### 3.3 How a call is classified

| What happened in `_call_tool` | Listed read-only | Not listed |
|---|---|---|
| the agent refused it (`not_in_step`, `bad_arguments`, `ambiguous_path`, `unknown_outcome`) | `refused` | `refused` |
| the runner refused it, handler not entered | `refused` | `refused` |
| the handler raised an ordinary exception | `failed` | `unknown` |
| the handler raised `ToolDenied` | `refused` | `unknown` |
| the runner itself raised (the run ends, `tool_failed`, as today) | `failed` | `unknown` |
| the handler returned | `done` | `done` |

**Decision D1.** The agent can not tell from a `ToolDenied` whether the handler was entered: a handler may raise it with any
reason. Proposed: `secbase.core.tools.ToolDenied` gains `handler_ran: bool = False`, set to `True` by `ToolRunner.run` on the two
paths that follow the handler call. It adds an attribute and changes no behaviour. The agent reads
`getattr(err, "handler_ran", True)`, so a missing attribute counts as entered.

Without D1 the agent would classify by the reason word, and "a handler that raises `ToolDenied` has done nothing" would be a
rule the application must keep and nothing could check.

### 3.4 What the model, the step and the run are told

| State | Model is told | Trace outcome | Planned step status |
|---|---|---|---|
| `done` | the result, as today | `ok`, `flagged`, `withheld` | `ok`, `withheld` |
| `refused` | `DENIED_TEXT`, as today | `denied` | `call_refused` |
| `failed` | `FAILED_TEXT`: it failed and returned nothing; do not say it succeeded | `failed` | `call_failed` |
| `unknown` | `UNKNOWN_TEXT`: whether it had an effect is not known; do not repeat it, do not say it did or did not happen | `unknown` | `call_failed` |

`call_failed` is the only new step status. In a `tool` step:

* any `unknown` call makes the step `call_failed`, whatever happens afterwards (also instead of `step_budget` or `withheld`);
* a `failed` call is made good by a later success of the same tool, like a refused one today; otherwise `call_failed`;
* when both a failure and a refusal are left, `call_failed` wins;
* a run that ends during the step still reports `stopped`; the records keep the call states.

`FINAL_INSTRUCTIONS` gains: a step whose status is `call_failed` returned nothing and may or may not have taken effect; say that
it is not known.

### 3.5 Limits and stop words

One counter, one limit, as today: `max_denials` now counts every call that did not succeed (`refused`, `failed`, `unknown`),
once per call the model or the plan asked for, after any retries. The bound is not looser. The stop follows the call that reached
it: a refusal gives `denied` / `tool_denied` as today; a failure gives `error` / `too_many_failures`. No new `Stop` value.

## 4. Recovery

### 4.1 No blind repeat after an unknown outcome (decision D2)

After a call ends `unknown`, the same tool with the same canonical arguments is refused (`unknown_outcome`) for the rest of the
run. For a `fixed_call` this is checked before the approver is asked. This is on by default and is stricter than today.

### 4.2 Retrying a tool call

Off by default. The agent retries only when **all** of these hold:

1. the tool is listed in `read_only_tools`;
2. the call ended `failed` (the handler raised an ordinary exception);
3. retries are left (`tool_retries`);
4. no cancel request, and the run's time and text budgets are not used up;
5. `max_tool_calls` has room, and so does the plan step's slice;
6. the registry still holds the same tool object.

**Never retried:** a tool that needs approval (listing one is a `ValueError` when a `PlannedAgent` is built, and it is treated as
not listed if registered later); a tool not listed; `refused` of any kind, the rate limit included; a `ToolDenied` raised by the
handler; `unknown`; a `withheld` or flagged result; a failure of the runner itself.

Each attempt goes through the whole runner again (permission, rate limit, argument rules) with a fresh copy of the same
arguments, counts against `max_tool_calls` and the step's slice, and gets its own trace entry and record. Attempts do not count
against `max_repeat`; `RunResult.tool_calls` counts every attempt. There is no delay between attempts: timing belongs with a
later slice. The model sees only the last attempt.

### 4.3 Retrying a model call

Off by default. A model call is repeated only when it **raised**, with the same system prompt, transcript and tools. Nothing runs
from a call that raised, so this can not repeat an effect inside a run. Every attempt counts as one model call against
`max_steps`; cancel and the clock are checked before each.

**Never retried:** a reply the loop does not accept (`bad_turn`, `bad_arguments`, `arguments_too_large`, `empty_answer`,
`calls_per_turn`), a withheld answer, or a refused plan (planning keeps its own `max_plan_retries`). The agent can not tell a
passing error from a permanent one, so the ceiling is small. `BaseException` is not caught.

## 5. Backward compatibility

Public signatures stay. New: `execution=ExecutionPolicy()` on `Agent` and `PlannedAgent`, `RunResult.call_records`, and the
exports `ExecutionPolicy`, `CallRecord`, `CallState`, `FAILED_TEXT`, `UNKNOWN_TEXT`. `RunResult.ok` is unchanged, so an `Agent`
run can be `ok` with a failed call in it: read `call_records`.

With the default policy, runs in which every handler returns normally behave as before. What changes:

| # | Before | After |
|---|---|---|
| 1 | a crash is told to the model as "not allowed" | `UNKNOWN_TEXT` (`FAILED_TEXT` for a listed tool) |
| 2 | trace `denied` | trace `failed` or `unknown` |
| 3 | step `call_refused` | step `call_failed` |
| 4 | three crashes: `denied` / `tool_denied` | `error` / `too_many_failures` |
| 5 | the same failed call runs again, up to `max_repeat` | refused |
| 6 | a handler's own `ToolDenied` in an unlisted tool is a refusal | `unknown` |
| 7 | final instructions | one more sentence |

The `TOOL_DENIED` event with reason `handler_failed` is still recorded by `secbase`. No event type is added or renamed.

Two existing assertions change, both from `call_refused` to `call_failed` for the raising tool:
`tests/test_plan_execution.py` (a failed step skips what depends on it) and `tests/test_plan_budgets.py` (refused calls are
counted across steps). Found by reading the tests; the full run after implementation has to confirm there are no others.

## 6. Guarantees that must not move

| Guarantee | How it is kept |
|---|---|
| F2: invalid arguments reach neither approval nor execution | the checks before approval are untouched; a retry reuses the same arguments and goes through the runner's rules |
| F3: a withheld or rejected result is not success and is not handed on | only `ok` hands anything on; a withheld result is never retried |
| F4: cumulative model-bound character budgets | every message that reaches the model is counted as today; attempts the model does not see add none |
| Approval binding | `approval.py` is not touched; gated tools are never retried, so one `True` still covers one execution |
| F1: Unicode limitations | unchanged, see [AGENT_PLANNING.md](AGENT_PLANNING.md#what-is-still-not-guaranteed). This is not complete Unicode security |

## 7. Integration points

Line numbers are those of the base commit.

| Where | Change |
|---|---|
| `types.py` 104-118 `RunResult` | add `call_records` |
| `loop.py` 43-49 `_State` | records; signatures that ended `unknown` |
| `loop.py` 55-66 `Agent.__init__` | the `execution` argument |
| `loop.py` 104-123 `_ask` | model retry; takes `cancel` (callers: `loop.py` 84, `planner.py` 111, 135, 183) |
| `loop.py` 128-167 `_call_tool` | repeat rule, classification, tool retry, record, stop word |
| `loop.py` 242, 263 | both `RunResult` constructions carry the records |
| `planner.py` 50-53 | the added sentence |
| `planner.py` 60-71 `__init__` | refuse a gated tool listed as read-only |
| `planner.py` 156-213 `_run_step` | step status rules |
| `planner.py` 215-233 `_run_fixed` | repeat rule before the approver; status mapping |
| `secbase/core/tools.py` 32-37, 234-239 | D1 only |

## 8. Files

```
agent/
  docs/AGENT_EXECUTION.md              new (this file)
  docs/AGENT_CORE.md                   changed: stop words, slice numbering (A3 is no longer "files")
  docs/AGENT_PLANNING.md               changed: statuses, pointers here
  README.md                            changed
  src/hermes_agent/execution.py        new: ExecutionPolicy, CallState, CallRecord
  src/hermes_agent/loop.py             changed
  src/hermes_agent/planner.py          changed
  src/hermes_agent/types.py            changed
  src/hermes_agent/__init__.py         changed
  tests/test_execution_outcomes.py     new
  tests/test_execution_retry.py        new
  tests/test_execution_faults.py       new
  tests/execution_helpers.py           new: the small application the three files share
  tests/test_plan_execution.py         changed: one assertion
  tests/test_plan_budgets.py           changed: one assertion
  tools/mutation_check.py              changed: new mutants; patterns moved with the code
baseline/                              D1 only
  src/secbase/core/tools.py            changed: the handler_ran attribute
  tests/test_tool_handler_ran.py       new
  CHANGELOG.md                         changed
```

No data migration. CI needs no change: the `agent`, `baseline` and `test` jobs already run these folders.

## 9. Test cases

Exception texts that look like secrets or instructions are built at run time.

**Outcomes**

| ID | Fault | Expected |
|---|---|---|
| O1 | listed read-only tool raises | `failed`, `FAILED_TEXT`, run continues |
| O2 | unlisted tool writes, then raises | `unknown`, step `call_failed`, never `refused` |
| O3 | unlisted tool writes, then raises `ToolDenied` | `unknown` |
| O4 | listed tool raises `ToolDenied` | `refused`, not retried |
| O5 | unknown tool, no permission, bad argument, rate limit, outside the step | `refused`, handler not entered |
| O6 | result can not be turned into text | `unknown`, `tool_failed` |
| O7 | three failures; two failures and one refusal | `too_many_failures`; `tool_denied`; same bound |
| O8 | step with an unknown call, then a success of the same tool | step `call_failed` |
| O9 | failed step with a dependent | dependent `skipped`, no input handed on |
| O10 | the model says it succeeded after `unknown` | status stays `call_failed`, `ok` False |

**Recovery**

| ID | Fault | Expected |
|---|---|---|
| R1 | the model asks again after an unknown write | one execution; `refused` |
| R2 | two identical `fixed_call` steps, the first fails | approver asked once |
| R3 | listed tool fails once, one retry | `done`, two records, one model message |
| R4 | listed tool always fails, two retries | three attempts, one counted failure |
| R5 | gated tool listed | `ValueError` at construction; registered later, never retried |
| R6 | unlisted tool fails, retries on | not retried |
| R7 | cancel, clock, `max_tool_calls` or the step's slice used up between attempts | no further attempt |
| R8 | permission revoked, or tool object replaced, between attempts | handler not entered again |
| R9 | the retried call returns instruction-like text | `withheld`, no further retry |
| R10 | model raises once, one retry, after a write | run completes, one write |
| R11 | model raises every time | `model_failed` after 1 + retries, all counted in `max_steps` |
| R12 | bad turn, empty answer, oversized arguments, withheld answer | no retry |

**Adversarial and invariants**

| ID | Case | Expected |
|---|---|---|
| A1 | exception text with a secret, a path, an instruction | nowhere in model input, trace, events, records, `repr(result)` |
| A2 | an exception whose `__str__` and `__repr__` raise | classified all the same |
| A3 | two runs on one agent at once | records and unknown calls not shared |
| A4 | `KeyboardInterrupt` from a handler | propagates |
| A5 | `ExecutionPolicy` given a string, a boolean, -1, 4 | `ValueError` |
| A6 | fault matrix: each injection point (model call, handler, result, approver, cancel) x read-only or not x `Agent` or `PlannedAgent` | the invariants below |

Invariants checked across the matrix:

1. `refused` implies no effect was possible.
2. One approval, at most one execution.
3. After `unknown`, the same call never enters the handler again in that run.
4. Handler entries never exceed `max_tool_calls`; model calls never exceed `max_steps`.
5. No exception text anywhere.
6. With the default policy and no failing handler, a run is identical to the base commit (differential comparison).

Also required: all existing tests (only the two assertions above changed), the 165 parity tests, `secbase check --strict`,
repository hygiene, and every mutant caught with none skipped. New mutants at least: a crash classified as refused; an unlisted
tool treated as read-only; the repeat rule removed; a gated tool retried; retry after a refusal; retry limit ignored; records
dropped; `unknown` not marking the step; model retry not counted in `max_steps`.

## 10. Implementation order

1. D1 and its test, if approved.
2. Types, classification, records.
3. Step statuses, stop words, the repeat rule, the two assertions.
4. Retries.
5. Fault matrix, mutants, documents, differential comparison, full verification.

## 11. What will still not be guaranteed

* No timeout: a handler that hangs holds the run.
* Running the same task again can repeat an effect: nothing is kept between runs.
* The repeat rule matches exact arguments; a slightly different call runs.
* Listing a tool that writes as read-only is the application's error and can not be detected.
* A handler that swallows its own errors and returns is `done`.
