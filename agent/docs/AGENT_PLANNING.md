# Agent core (slice A2): planned runs

`PlannedAgent` puts a plan in front of the loop. The model proposes it as data, the server accepts or refuses it, and only then
does anything run. It is an `Agent`: the same task screening, the same allow-list runner, the same budgets, the same output guard.

```
task -> screen -> PLAN call -> parse and validate -> steps in dependency order (approval where needed) -> final call -> guard
```

## The plan

One JSON object and nothing else (no code fence, no words around it):

```json
{"version": 1, "goal": "file the report", "steps": [
  {"id": "find", "title": "look it up", "kind": "tool", "tools": ["lookup"], "max_calls": 3},
  {"id": "save", "title": "save a note", "kind": "fixed_call", "call": {"name": "save_note", "arguments": {"text": "seen"}},
   "depends_on": ["find"]},
  {"id": "sum", "title": "summarise", "kind": "reason", "depends_on": ["find"]}]}
```

| kind | What happens | Tools |
|---|---|---|
| `reason` | one or more model calls, no tools | none |
| `tool` | the model picks arguments at run time | only the 1 to 3 listed, and none that needs approval |
| `fixed_call` | the server runs the literal call; no model involved | the one named |

Unknown keys are refused. `id` is `[a-z][a-z0-9_]{0,19}`; `goal` up to 300 characters, `title` up to 120, `depends_on` up to 4.
Steps run dependencies first, ties broken by the order declared.

A plan is refused with one of these words (in `RunResult.detail` and the `PLAN_REJECTED` event, never told to the model):
`not_json`, `too_large`, `too_deep`, `duplicate_key`, `bad_shape`, `unknown_key`, `bad_type`, `empty_plan`, `too_many_steps`,
`bad_id`, `duplicate_id`, `unknown_dependency`, `self_dependency`, `cycle`, `too_many_deps`, `unknown_tool`,
`tool_not_authorised`, `needs_fixed_call`, `bad_call`, `bad_budget`, `text_flagged`, `secret_in_plan`, `tool_call_in_plan`.
The model is asked again at most `max_plan_retries` times; then the run ends `plan_rejected` and nothing has run.
`detail` is for the application, not for the end user: `unknown_tool` and `tool_not_authorised` differ.

## Approval

Only tools whose permission is in `PlanPolicy.auto_permissions` (default: `read`) run unasked. Anything else must be a
`fixed_call`, and the approver is shown exactly that call:

```python
def approver(principal, request):                    # request: plan_hash, step_id, step_number, goal, title, tool, permission, arguments
    return ask_the_user(request.tool, dict(request.arguments)) is True

agent = PlannedAgent(model, runner, approver=approver, limits=Limits(max_steps=24))
result = agent.run(principal, "Look up record 7 and note that you did.")
result.ok, result.outcomes, result.text
```

Only the value `True` approves. No approver, an exception, `"yes"`, `1` or an attempt to change `request.arguments`: the step does
not run. Nothing is remembered between calls. Approval gives no permission: the runner checks the caller's permission again when the
call is made. `goal` and `title` are the model's words; show them as such, and put the tool and the arguments first.

## Budgets

One set of counters covers the whole run, so a plan can not reset anything: the planning calls, every step and the final call
draw on `max_steps`, `max_tool_calls`, `max_seconds`, `max_chars`, `max_repeat` and `max_denials`. Time an approver takes counts.

| New limit | Default | Ceiling | Meaning |
|---|---|---|---|
| `max_plan_steps` | 8 | 20 | steps in a plan |
| `max_plan_retries` | 2 | 5 | further planning calls after a refused plan (at least 1: a limit of zero is refused) |
| `max_plan_chars` | 8000 | 50000 | size of the plan text |
| `max_step_calls` | 6 | 16 | tool calls inside one step; what a step declares is clamped to this |
| `max_step_result_chars` | 4000 | 50000 | what one step hands on |

`max_steps` (model calls, default 12) is often the one a longer plan reaches first: planning is one call, each `reason` step one,
each `tool` step at least two, and the final answer one. Raise it for plans with many tool steps.

A step that asks for more calls than its slice fails (`step_budget`) and the run goes on. A run limit ends the run.

## What a step sees, and what comes out

A step sees the task, the plan's goal, its own title and the results of the steps it **directly** depends on, all inside the
untrusted envelope. A step's result is cleaned, stripped of secrets, screened (instruction-like text becomes a fixed marker) and
capped before anything else reads it.

`RunResult.outcomes` is `(step id, status)` in the order taken:

| status | Meaning |
|---|---|
| `ok` | carried out |
| `skipped` | a step it depends on was not `ok` |
| `not_approved` | the approver did not answer `True` |
| `not_authorised` | the caller no longer has the permission |
| `call_refused` | the runner refused the call, or every call the step asked for |
| `step_budget` | it asked for more calls than its slice |
| `stopped` | the run ended during this step |

`stop` is `done` with `detail="incomplete"` when the final answer passed but a step was not `ok`, and **`result.ok` is then
False**. Check `ok`, not only `stop`. Trace entries and events carry the step's position (1, 2, ...), never the model's id.

## What this slice does not do

- **No re-planning after a step fails.** Dependents are skipped; only a refused plan is retried.
- **No parallel steps, and no wiring of one step's output into another step's arguments.** A `fixed_call` is fixed when the plan
  is written.
- **A plan is not judged for quality.** A valid plan can be a poor one, and a `tool` step that answers without calling anything is
  `ok`. Checking results is slice A6.
- **Look-alike characters** in an argument shown for approval are not detected (invisible ones are refused).
- **A read tool runs unasked**, including one steered by text from an earlier result. Keep anything with an effect behind a
  permission outside `auto_permissions`.
- **The final answer's honesty about failed steps rests on the model.** It is told the statuses; `ok` and `outcomes` are what the
  server can vouch for.
- **No approval screen and no persistence.** The approver is a callable; a run can not be paused and resumed.
