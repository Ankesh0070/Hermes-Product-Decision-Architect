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
`tool_not_authorised`, `needs_fixed_call`, `bad_call`, `bad_budget`, `text_flagged`, `ambiguous_text`, `non_ascii_text`,
`ambiguous_path`, `ambiguous_heading`, `secret_in_plan`, `tool_call_in_plan`.

A `fixed_call` is validated against the tool's own rules (argument names, required ones, type, length, range, choices, pattern,
path, url) before the plan is accepted (`bad_call`), again just before anyone is asked, and by the runner when the call is made.
The model is asked again at most `max_plan_retries` times; then the run ends `plan_rejected` and nothing has run.
It is **not** asked again when an argument a person would have to approve is refused for its characters or its path
(`non_ascii_text`, `ambiguous_text`, `ambiguous_path`, or `text_flagged` for invisible characters): a second attempt could rewrite
the value until it passes. The run ends at once; ask your user to enter the value again.
`detail` is for the application, not for the end user: `unknown_tool` and `tool_not_authorised` differ.

## Approval

Only tools whose permission is in `PlanPolicy.auto_permissions` (default: `read`) run unasked. Anything else must be a
`fixed_call`, and the approver is given that literal call:

```python
def approver(principal, request):          # request: plan_hash, step_id, step_number, goal, title, tool, permission,
                                           #          arguments, arguments_json, payload_json, binding
    return ask_the_user(request.tool, dict(request.arguments)) is True

agent = PlannedAgent(model, runner, approver=approver, limits=Limits(max_steps=24))
result = agent.run(principal, "Look up record 7 and note that you did.")
result.ok, result.outcomes, result.text
```

Only the value `True` approves. No approver, an exception, `"yes"`, `1`, the binding string or an attempt to change
`request.arguments`: the step does not run. Nothing is remembered between calls. Approval gives no permission: the runner checks the caller's permission again when the
call is made. `goal` and `title` are the model's words; show them as such, and put the tool and the arguments first.

### What one decision covers

`request.payload_json` is one ASCII document, and `request.binding` is its SHA-256:

| In the document | |
|---|---|
| `run` | 128 random bits made for this run; not your correlation id |
| `principal` | the caller, named the way the runner names it |
| `plan_hash`, `step_id`, `step_number` | which plan and which step |
| `goal`, `title` | what the person is told the call is for |
| `tool`, `permission` | what would be called |
| `arguments` | the same characters as `arguments_json`, which is what is decoded to run |
| `paths` | for each path argument, the resolved file the handler will be given |

After a `True`, the agent builds the document again from what is about to run. If it differs (the caller's name, the permission, a
resolved path) or the tool object was replaced, the step is `not_approved`, an `APPROVAL_STALE` event is recorded and nothing runs.
The runner then checks permission and arguments once more, as it does for every call.

So one `True` covers one call of one run. If your approver stores decisions, **store them under `binding`**: it never comes back,
so a stored yes can not be replayed on another run, caller or plan. A decision that arrives later has to be awaited inside the
approver; there is no way to approve a run in advance. An approver that ignores the binding and remembers, say, "yes to
`save_note`" is beyond what the agent can prevent.

### What text a person may be asked about

`PlanPolicy.approval_text` covers every string argument of a call that needs approval, the plan's `goal` and that step's `title`:

* `"ascii"` (**the default**): printable ASCII, and line breaks in arguments only.
* `"multilingual"`: opted in by the application, `PlanPolicy(approval_text="multilingual")`. Other characters are allowed, subject
  to every rule in the table below. The binding is built the same way in both.

In both, the goal and the title are one line without double spaces, and:

| Refused | Allowed where it changes what is seen |
|---|---|
| format and control characters (a line break is allowed in arguments), default-ignorable characters, fillers, blank glyphs, private-use and unassigned code points | ZWJ after a virama; ZWNJ after a virama when a letter follows (Indic scripts) |
| spaces other than U+0020, spaces at either end, a space before a line break | ZWNJ between Arabic-script letters that would otherwise join (Persian, Urdu) |
| text that is not NFC; a combining mark with no base, repeated, or more than four in a row | ZWJ between two emoji |
| Latin mixed with Cyrillic, Greek, Armenian, Cherokee, Coptic, full-width or mathematical letters in one word | U+FE0E / U+FE0F after a symbol or in a keycap |
| letters and digits that are another form of ASCII ones (`ⅼ`, full-width, mathematical, ligatures), and U+0251, U+0261, U+01C0 | Spanish ordinal signs |
| digits of two digit systems in one word | |
| **mixed direction**: right-to-left letters and left-to-right letters in one string | a string that is right-to-left only, with digits and punctuation |

This fails closed, so some honest text is refused: under the default, anything that is not ASCII, curly quotes and dashes
included; in both, `Δt`, subdivision-flag emoji, tab-separated text, text ending in a line break, full-width text, and a Hebrew
or Arabic sentence that holds an English name or address.

A path argument of such a call must also be written as the file it names: parts separated by `/`, no `.` or `..` or empty part, no
backslash or colon, no part ending in a dot or a space, no Windows device name, and nothing that resolves to another spelling (a
link or a junction; on Windows also a short name or another letter case). macOS does not report letter case, so another case of an
existing name is not seen there. Read tools that run unasked are not held to this or to the table.

### What is still not guaranteed

**The rules refuse what is known to mislead. They do not prove that what a person reads is what they think it is.**

- **The model writes the values.** It is told never to replace characters, but nothing can check that a value in the plan is the
  one in the task. Under the default in particular, it may write `Jose` for `José` in its first plan, and the person is
  asked about `Jose`. A plan refused for another reason (`bad_call`, `secret_in_plan`, instruction-like text) is asked for again,
  and the new one may differ. The person is the check: they should compare with what was asked for.
- **Look-alikes left in ASCII:** `l`, `I`, `1`; `0`, `O`; `rn` and `m` in many fonts.
- **Look-alikes left after opting in:** a whole word in another script (Cyrillic `сор` reads as `cop`), letters of
  one script that imitate each other and are not on the lists above, Arabic-Indic against Extended Arabic-Indic digits.
- **Differences with nothing to see**, after opting in: ZWJ between two emoji with no combined form, U+FE0F after an emoji, some
  permitted joiners with some fonts.
- **Right-to-left only text still moves digits and punctuation:** two Hebrew names with an arrow between them are drawn in the
  opposite left-to-right order. Separate fields can reorder each other if your screen puts them on one line.
- **Line breaks and double spaces** are allowed in arguments; plain HTML shows each run of them as one space.
- **Files can change after the last check.** A link made between the check after the answer and the runner's own resolution, a
  hard link, or a change to the file's content is not seen.
- **The agent can not see your screen, or whether anybody read it.**
- **Which code points are unassigned depends on the Python version**, so an older Python refuses newer emoji.

On your approval screen, show the tool and the arguments first and `goal` and `title` as the model's words. Show each value on its
own, isolated from the others (`<bdi>` in HTML) and with its white space kept (`white-space: pre-wrap`). After opting in, mark
non-ASCII characters where the value matters and offer `payload_json`, which shows each of them as an escape.

## Budgets

One set of counters covers the whole run, so a plan can not reset anything: the planning calls, every step and the final call
draw on `max_steps`, `max_tool_calls`, `max_seconds`, `max_chars`, `max_repeat` and `max_denials`. Time an approver takes counts.

`max_chars` counts what the model produced, what tools returned, and then every copy of the goal, titles and results that is
built into a later step or the final call, at the size it is sent. The count is checked before that call. It is **not** a count of
every character sent to the provider: the system prompt, the task and the tool list are not counted (they have their own limits),
and inside one step the conversation is re-sent on each round, as in `Agent`, bounded by `max_steps`. Because the count is looked
at before a call, the final answer itself can take the total past the limit.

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
untrusted envelope. A step's result is cleaned, stripped of secrets, screened and capped before anything else reads it. Only an
`ok` step hands anything on.

`RunResult.outcomes` is `(step id, status)` in the order taken:

| status | Meaning |
|---|---|
| `ok` | carried out, and its result can be used |
| `withheld` | **it ran**, but its result can not be used: a tool result or the step's own words looked like an instruction, or nothing was left of them |
| `skipped` | a step it depends on was not `ok` |
| `not_approved` | the approver did not answer `True` |
| `not_authorised` | the caller no longer has the permission |
| `call_refused` | the call was refused, every call the step asked for was, or one of the step's tools was refused and never then succeeded |
| `call_failed` | a call raised and was not made good, or may or may not have happened; see [AGENT_EXECUTION.md](AGENT_EXECUTION.md) |
| `step_budget` | it asked for more calls than its slice |
| `stopped` | the run ended during this step |

`stop` is `done` with `detail="incomplete"` when the final answer passed but a step was not `ok`, and **`result.ok` is then
False**. Check `ok`, not only `stop`. Trace entries and events carry the step's position (1, 2, ...), never the model's id.

## What this slice does not do

- **No re-planning after a step fails.** Dependents are skipped; only a refused plan is retried.
- **No parallel steps, and no wiring of one step's output into another step's arguments.** A `fixed_call` is fixed when the plan
  is written.
- **A plan is not judged for quality.** A valid plan can be a poor one, and a `tool` step that answers without calling anything is
  `ok`. `ok` means nothing was refused, failed or withheld, not that the result was verified: that is a later slice.
- **The checks on approval text have gaps**; see [What is still not guaranteed](#what-is-still-not-guaranteed).
- **An approved call may still not run.** The repeat limit, the tool's rate limit and the handler's own rules are applied after
  the approval.
- **A later success of the same tool makes up for a refused call**, even with different arguments.
- **A refused call to a tool that is not one of the step's does not fail the step** if another call in it succeeded, so the step's
  words may claim more than happened.
- **Screening looks at one step's result at a time.** An instruction split across two results can reach the final call (inside the
  untrusted envelope).
- **A cut result is still `ok`.** Results longer than `max_step_result_chars` or the tool's limit are shortened.
- **A read tool runs unasked**, including one steered by text from an earlier result. Keep anything with an effect behind a
  permission outside `auto_permissions`.
- **The final answer's honesty about failed steps rests on the model.** It is told the statuses; `ok` and `outcomes` are what the
  server can vouch for.
- **No approval screen and no persistence.** The approver is a callable; a run can not be paused and resumed.
