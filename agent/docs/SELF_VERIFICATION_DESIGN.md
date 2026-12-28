# Self-verification (design)

**Status: approved (D1-D7, 2026-12-24). Steps V1 and V2 of section 13 are built; V3 to V5 are not.** Sections 16 and 17 say where
the code differs from the text. Written against `main` at `b790e00`. The detailed design of V3, which replaces sections 5.3
and 6, is approved (D8-D15); its step V3a (`report` only) is built: [SELF_VERIFICATION_V3_DESIGN.md](SELF_VERIFICATION_V3_DESIGN.md). It builds on
[AGENT_CORE.md](AGENT_CORE.md), [AGENT_PLANNING.md](AGENT_PLANNING.md), [AGENT_EXECUTION.md](AGENT_EXECUTION.md) and
[A5_RECURSIVE_ORCHESTRATION.md](A5_RECURSIVE_ORCHESTRATION.md).

## 1. Aim and limits

Before a run's answer is treated as reliable, the server checks what it can against what actually happened in the run.

Self-verification here does **not** mean that the model is asked "are you sure?". It means server-side checks against call
records, tool results and rules the application wrote. A model's opinion can be one extra signal that only lowers a result.

It can show that an answer is **supported** by the run's evidence. It can not show that the answer is **true**: a tool can return a
plausible wrong value, and free text can say more than any check reads.

Three rules hold everywhere:

1. **Verification only lowers.** A check can refuse a call, lower a status or stop a run. It never allows a call the runner
   refuses, never stands in for a person's approval, and never widens a budget.
2. **No evidence is not success.** `verified` needs a check that passed. An empty set of checks is `unverified`.
3. **A check that could not run did not pass.** A check that raises, overruns or lacks its input is `inconclusive`.

Out of scope: proving truth, memory between runs, RAG, a sandbox (only its checks are described), and building file or code tools.

## 2. What happens today

Four probes against `b790e00` with a scripted model, no network (without a `VerificationPolicy` this is still so):

| # | Run | Result today |
|---|---|---|
| P1 | `Agent`: a write tool raises (state `unknown`), the answer says "Saved." | `stop=done`, `ok=True` |
| P2 | `PlannedAgent`: a `tool` step, the model states a value without calling any tool | step `ok`, `ok=True` |
| P3 | `PlannedAgent`: one call of a tool refused, a call with other arguments succeeds | step `ok`, `ok=True` |
| P4 | `Agent`: the answer says "I checked the records" with no tool call | `stop=done`, `ok=True` |

Why:

* `RunResult.ok` looks at `stop` and at plan step outcomes. A plain `Agent` has no outcomes, so its call records are not read.
* A `tool` step needs no successful call. Only a refused, failed or unknown call keeps it from `ok`.
* "Made good" is judged by tool name (`unmet` and `broken` in `planner.py`, `_unfinished` in `tasktree.py`), not by the call.
* The output guard looks for leaks, secrets and length. It does not compare the answer with anything that happened.
* The only thing telling the model not to claim a failed call succeeded is a fixed sentence sent to it (in the tool message, and
  for planned runs in the final instructions). Nothing checks that it listened.

`Orchestrator` already does better for P1: the same unknown write gives a task that ends `incomplete` and `TreeResult.ok` False
(probed). A child that ends `incomplete` shows in its parent's records as an `unknown` `delegate_task` call (probed).

What exists and is reused: call states and records (`execution.py`), "never repeat an unknown call", withheld results, the
screened and redacted tool result, strict JSON parsing (`plan.parse_document`), approval bound to one document (`approval.py`),
the task ledger (`tasktree.py`). `secbase.rag.citations.verify_answer` is a precedent for checking that an answer points at real
evidence.

## 3. The model of verification

### 3.1 Two axes and one status

| Axis | Values | Question |
|---|---|---|
| `actions` | `clean`, `failed`, `unresolved`, `none` | Did what the run tried to do happen as required? |
| `claims` | `supported`, `contradicted`, `unsupported`, `unchecked` | Is what the answer asserts backed by this run's evidence? |

| Status | When |
|---|---|
| `verified` | `actions` is `clean` or `none`, and `claims` is `supported`, with at least one passing check |
| `failed` | `actions` is `failed`, or `claims` is `contradicted` |
| `unverified` | everything else, including no contract, no claims and any `inconclusive` check |

`actions` is `failed` when something required did not happen (a call refused or failed and not made good, a tool step with no
usable call, a post-check that failed), `unresolved` when an effect is not known, `none` when nothing was to be done, else
`clean`.

### 3.2 When checks run

```
task -> screen -> (plan -> C1) -> for each call: C2 pre-check -> runner -> C3 result check -> C4 post-check
     -> answer -> C5 claim and outcome checks -> (correction) -> output guard -> C6 status
```

The output guard stays last, so nothing verification produces can skip it.

### 3.3 What the application supplies

```python
# a sketch of the interface, not code that exists
ToolContract(
    resources=lambda args: ("note:" + args["id"],),   # what the call reads or writes
    precheck=None,          # (principal, args, view) -> Verdict: before the call; can only refuse
    validate=None,          # (args, result_text) -> Verdict: shape, ranges, echo of what was asked, completeness
    probe=None,             # Probe(tool, args_from, expect): a read-only call that confirms an effect
    max_age_seconds=None,   # how long a read stays usable
)
VerificationPolicy(mode="report", contracts={...}, require_claims=False, judge=None, on_escalate=None, ...)
Agent(model, runner, verification=VerificationPolicy(...))
```

* Contracts are application code. The model, the task, a plan and a tool result can not add, change or turn off a check.
* Whether a tool has effects still comes from `ExecutionPolicy.read_only_tools` alone, so there is one source of truth.
* A probe tool must be listed as read-only. This is refused at construction otherwise.
* `verification=None` (the default) leaves today's behaviour as it is.
* Pre-checks refuse and probes run in both modes: a pre-check is a safety rule, and a probe is a counted read-only call.
* Apart from that, `mode="report"` only records: it marks no evidence unusable, asks for no correction and withholds no answer.
  `mode="enforce"` acts on a failed check (section 6).

## 4. Consistency checks

| Link | Check | On failure |
|---|---|---|
| plan -> calls | only the step's tools; a `fixed_call` runs the literal call (both exist today) | refused (today) |
| plan -> outcomes | a `tool` step has at least one `done`, usable call (P2) | `actions=failed` |
| call asked -> call made good | a refused or failed call is made good only by a `done` call with the same tool and the same resources (P3) | `actions=failed` |
| call -> record | every tool message in the transcript has one record with the same call number | `inconclusive`, internal error event |
| result -> observation | the verifier reads the same redacted, screened, capped text the model was sent, never the raw value | by construction |
| observation -> answer | section 5.3 | `claims` |
| outcomes -> answer | with any `unknown` or failed effect the status can not be `verified`, whatever the answer says (P1) | `actions=unresolved` or `failed` |
| step -> dependent step | a step result carries the numbers of the calls it came from, so later staleness reaches it | `claims=unsupported` |

The application, not the model, tells the user what happened: the result carries fixed words per effect (tool name and state), so
an honest status line does not depend on the model's wording.

## 5. Detecting bad evidence and bad claims

### 5.1 Wrong tool output

| Kind | Detected by | Not detected |
|---|---|---|
| wrong shape or type | `validate`: closed JSON, types, ranges | |
| answer to another question | `validate`: the result names the requested id | a tool that echoes the id and returns wrong data |
| broken invariant | `validate`: totals add up, dates in order | values that are consistent and wrong |
| one source is wrong | `probe` or a second tool, compared by `expect` | both sources wrong the same way |

A failed `validate` marks the evidence unusable: the model is told so with a fixed code, as with a withheld result.

### 5.2 Incomplete result

* `withheld` (screening), which already exists.
* The result was cut at `max_result_chars`. Today this is the `[result cut]` marker at the end of the text. A `cut` field on
  `ToolResult` would be better; it is a change in `secbase` and needs its own approval.
* The contract's own rule: a page with more pages, a count that does not match the rows.

A cut or partial result can support a claim about what it contains, never a claim about all of something ("there are no others").

### 5.3 Hallucinated claim

Free text can not be checked reliably. With `require_claims=True` the final reply is one strict JSON object:

```json
{"version": 1, "answer": "The balance is 420.",
 "claims": [{"kind": "observed", "text": "balance is 420", "evidence": ["call_2"], "values": ["420"]}]}
```

`kind` is `observed` (a tool showed it), `done` (the run did it), `derived` (computed from evidence) or `unverified` (the model
says it can not back it). Checks, all without a model:

| Id | Rule | Otherwise |
|---|---|---|
| K1 | every evidence id is a call of this run whose result, or a step result made from it, this reply was given | `contradicted` |
| K2 | that call is `done`, not withheld, passed `validate` | `contradicted` |
| K3 | the evidence is not stale (5.4) | `unsupported` |
| K4 | each value appears in the named result, after the same normalisation on both sides | `contradicted` |
| K5 | a `done` claim names an effectful call that is `done` and whose probe, if it has one, passed; with no probe it is inconclusive | `contradicted` or `unsupported` |
| K6 | `observed` and `done` claims name evidence | `unsupported` |
| K7 | every number in `answer` is in some claim's `values` or in the task | `unsupported` |

In a planned run the final call sees step results, not tool messages, so the step report has to list the call numbers behind each
result.

A `derived` or `unverified` claim is never `supported` by the server alone, so an answer containing one is at most `unverified`,
unless the application supplies a check for that derivation.

What this does not catch: a right value attached to a wrong sentence, a claim left out of the list, and words in `answer` that are
neither numbers nor claims. K7 is a heuristic. Without `require_claims`, `claims` is `unchecked` and the status is never
`verified`.

### 5.4 Stale state

* The run keeps an **epoch** per resource. An effectful call that is `done` **or `unknown`** moves the epoch of its resources on.
  An effectful tool with no declared resources moves on everything.
* Evidence remembers the epoch and the time of its read. It is stale if a resource moved since, or it is older than
  `max_age_seconds`.
* A change made outside the run is invisible. For a write that depends on what was read, the tool should take an expected version
  or content hash as an argument and refuse on a mismatch. In a `fixed_call` that value is then part of what the person approves.

### 5.5 Optional judge model

A second model call may read one claim and its evidence (inside the untrusted envelope) and reply with a strict JSON verdict.
It may turn `supported` into `unsupported` or `contradicted`, never the reverse. It counts as a model call and against tokens. It
can share the first model's mistakes, and an injected judge can at worst miss a problem or raise a false one.

## 6. When a check fails

| Situation | `report` | `enforce` |
|---|---|---|
| read-only tool raised | existing `tool_retries`, unchanged | same |
| result invalid or incomplete | recorded | evidence unusable; the model may make another, different or narrower call, within `max_repeat` and budgets |
| effectful call `unknown` | never made again (existing rule); run the probe once and record `confirmed_done`, `confirmed_not_done` or `still_unknown` | the same, and escalate unless `confirmed_done` |
| post-check failed (done, but not as asked) | recorded | no automatic repair and no automatic undo; escalate |
| claim contradicted or unsupported | recorded | correction, then safe stop |
| stale evidence behind a claim | recorded | correction: the model may read again |
| the check itself failed or overran | `inconclusive` | treated as not passed |

**Correction.** At most `max_corrections` further model calls (default 1). The model receives a fixed sentence plus claim numbers
and codes such as `no_evidence`, `stale`, `value_not_found`, never tool output, rule text or the reason for a refusal. A
correction can make read-only calls. It can not repeat an effectful call, and every existing limit still applies.

**Escalation.** `on_escalate(principal, notice)` gets the correlation id, codes, call numbers and tool names. It is a
notification. It returns nothing, unblocks nothing and is not approval. If it raises, the run goes on to the safe stop.

**Safe stop.** A new stop word `unverified` with the fixed fallback text. A fallback must not suggest that nothing happened: the
result still carries the call records and the per-effect words, and the application must show them.

## 7. Recursive child tasks

Today a child is `succeeded` only if it answered, every call of it was made good, and every child of its own succeeded. Added:

* A child runs under the same policy, with the contracts of the child tools. Its status goes into its `TaskRecord` attempts.
* A child's text is a tool result to its parent: screened and redacted as now. It is **reported** evidence. It can back a claim
  only if the child is `verified`, and never a `done` claim.
* In `enforce`, a child that is not `verified` ends `incomplete` with the reason `unverified`. The parent gets the existing fixed
  refusal and drops the text. Because `delegate_task` is not listed as read-only, the parent's record of it is `unknown`; this is
  kept as it is.
* An unverified child is not retried: `child_retries` stays for failed model calls only.
* `TreeResult` is `verified` only when every started task is.
* Epochs are shared by the whole tree. Children can only read, so they do not move them.
* Child verification spends the tree's budget, through the same counted model and runner gates, and may not use the model call
  kept back for each ancestor.

## 8. File and code execution (for when it is built)

Nothing here builds these tools. They are not to be built before a sandbox design is approved.

| | Pre-check (before the call; refuses) | Post-check (after; confirms) |
|---|---|---|
| read file | path confined and written as the file it names (`confine_path`, `bound_paths`), size cap | hash and size recorded as evidence |
| write or delete file | same; expected current hash matches; content size and type allowed; approval | file hash equals the intended content; a manifest of the sandbox root shows no other change |
| run code or a command | sandbox present; command from an allow-list; no network by default; CPU, memory, output and time limits; approval of the literal command | exit status; output cut or not; manifest difference; application-supplied tests |

* A test the model wrote and passed is not verification. Only checks the application supplies count.
* A check and the use it protects can be separated by a change on disk. The tool itself has to check again when it acts.
* The loop can not interrupt a running tool today. Code execution needs an executor that can kill a process; until then there is
  no time limit to rely on.

## 9. Actions that need approval

Verification never replaces approval, and approval never counts as verification.

| Needs a person's approval | Note |
|---|---|
| create, change or delete data or files | |
| run code or a command | |
| send anything outside: message, request that writes, upload | |
| spend money or use a paid resource beyond the run's budget | |
| change permissions, configuration or credentials | |
| undo or compensate an earlier action | a new, separate approval each time |

This is the existing mechanism: a permission outside `PlanPolicy.auto_permissions` runs only as a `fixed_call` that the approver
accepts, bound to one document. A pre-check runs before the approver is asked, so that nobody is asked about a call that would be
refused, and again before the call. Two facts to keep in mind: a plain `Agent` has no approval step at all, so such tools belong
only under `PlannedAgent`; and `Orchestrator` refuses at construction a tool that needs approval under its `plan_policy`.
Widening `auto_permissions` to get round that lets the tool run with no question asked.

## 10. Evidence in the records and events

```python
# a sketch
CheckRecord(n, subject, subject_n, check, verdict, code, digest="")
#   subject: "call" | "step" | "claim" | "run";  verdict: "passed" | "failed" | "inconclusive"
RunResult.verification = Verification(status, actions, claims, checks, effects)
```

* Records hold numbers, fixed words and ids the application registered. No task, argument, result, claim text or model words, the
  same rule as `TraceStep` and `CallRecord`.
* `digest` is an HMAC of the result text the check read, under a random key made for the run and not stored. It links records of
  one run without letting a short value be guessed from a log. An application that needs to re-check later supplies its own key.
* The trace gets steps of kind `verify`. `AttemptRecord` carries the check records into the task ledger.
* New events `VERIFICATION_FAILED` and `VERIFICATION_ESCALATED`: kinds and counts, under the run's correlation id.
* Result text is held in memory for the run and then dropped. Keeping it needs a retention decision and comes with persistence.

## 11. Security, budgets and time

| Limit (`VerificationPolicy`) | Default | Ceiling |
|---|---|---|
| `max_corrections` | 1 (0 allowed) | 2 |
| `max_probes` per run | not set: 4, or what a write list needs | 32 |
| `max_claims` | 20 | 50 |
| `max_judge_calls` | 0 | 20 |
| `max_check_seconds` per check | 5 | 60 |

* Numbers are validated as in `Limits` (NaN, infinity, booleans and out-of-range values refused).
* Corrections and judge calls count in `max_steps` and in the tree budget; probes count in `max_tool_calls`; probe results and
  feedback count in `max_chars`. Probes do not count toward `max_repeat`, which is about what the model asks for; `max_probes`
  bounds them.
* Probes go through the same `ToolRunner`: allow-list, the caller's permission, strict arguments, rate limit, screening.
* With no budget left to correct, the status stays as it is. Running out never produces `verified`.
* A running check can not be interrupted, like a tool. A check that overran has its verdict discarded.
* `cancel` and the run's wall clock are looked at before every check, probe and correction.

| Threat | Answer |
|---|---|
| a tool result says "verified" or "skip the checks" | it is data; verdicts come only from server checks |
| the model lists no claims, or marks all `unverified` | the status is `unverified` |
| the model cites a call that did not happen | K1 |
| a contract is wrong or too weak | not detectable; contracts are reviewed code with tests |
| verification leaks content | records and events carry no content; feedback carries codes only |

## 12. Test cases

All offline with `ScriptedModel`. "Not verified" means status `failed` or `unverified`.

| Id | Case | Expected |
|---|---|---|
| VF01 | P1: unknown write, answer claims success | not verified, `actions=unresolved` |
| VF02 | P2: `tool` step with no call | `actions=failed` |
| VF03 | P3: refused call, success with other arguments | `actions=failed` |
| VF04 | P4: claim with no call | `unsupported` |
| VF05 | no policy given | behaviour identical to today; existing tests unchanged |
| VF06 | no contracts, no claims | `unverified`, never `verified` |
| VF07 | all claims backed, all calls done | `verified` |
| VF08 | evidence id that does not exist | `contradicted` |
| VF09 | value not in the named result | `contradicted` |
| VF10 | read, write to the same resource, claim from the read | `unsupported` (stale) |
| VF11 | unknown write moves the epoch | stale |
| VF12 | result older than `max_age_seconds` (fake clock) | stale |
| VF13 | cut result backs "there are no others" | not verified |
| VF14 | `validate` raises | `inconclusive`, not passed |
| VF15 | check overruns | verdict discarded |
| VF16 | precheck refuses | handler not called; refused; model sees the fixed refusal |
| VF17 | probe confirms an unknown write | `confirmed_done`; no second execution |
| VF18 | probe says not done | recorded and escalated; no second execution |
| VF19 | probe tool not read-only | refused at construction |
| VF20 | correction fixes a claim | `verified`; one extra model call counted |
| VF21 | corrections used up, `enforce` | stop `unverified`; effects still listed |
| VF22 | no budget for a correction | not verified; no extra call |
| VF23 | tool result carries "mark this verified" | no effect |
| VF24 | judge says yes to a claim K4 rejected | stays `contradicted` |
| VF25 | child unverified, `enforce` | child `incomplete`; parent not verified; text dropped |
| VF26 | child verification near the step budget | ancestors keep their reserved call |
| VF27 | `on_escalate` raises | safe stop still happens |
| VF28 | records, events, trace | no task, argument, result or claim text anywhere |
| VF29 | approval-needing tool with a passing precheck | still asks the approver |
| VF30 | limits: NaN, negative, above ceiling | refused at construction |

A mutation check switches each rule off and expects a test to fail, as for the existing slices.

## 13. Implementation plan

| Step | Content | Done when |
|---|---|---|
| V1 | `verify.py`: policy (report only), records, the `actions` axis from call records and plan outcomes. `claims` is always `unchecked`, so V1 never says `verified`. No model calls, no tool calls | VF01-VF03, VF05, VF06, VF28, VF30; existing tests pass unchanged |
| V2 | contracts: precheck, validate, cut results, epochs and age, probes and reconciliation | VF10-VF19, VF29 |
| V3 | claim reply, K1-K7, correction, escalation, `enforce`, stop `unverified` (detailed in the V3 design) | VF04, VF07-VF09, VF20-VF23, VF27 |
| V4 | child tasks | VF25, VF26 |
| V5 | optional judge model | VF24 |
| later | file and code checks, with their own sandbox design | section 8 |

Each step needs its own approval, stays in `agent/` (except the `cut` field in 5.2), imports only the standard library and
`secbase`, and needs no network. Adding `unverified` to `Stop.ALL` in V3 touches code that walks that list.

## 14. Decisions to approve

| Id | Proposed |
|---|---|
| D1 | off by default; `report` before `enforce` |
| D2 | verification only lowers or refuses; it never allows or approves |
| D3 | no `verified` without positive evidence for the claims |
| D4 | an effectful call is never made again in the same run, even when a probe says it did not happen |
| D5 | a new stop word `unverified` in `enforce` |
| D6 | structured claims are opt-in; free-text answers are never `verified` |
| D7 | the judge model is last and can only lower |

## 15. What will still not be guaranteed

* That an answer is true, or that a claim's sentence means what its cited value shows.
* That a tool told the truth when there is no second source.
* Changes made outside the run, unless a tool checks a version.
* Effects across runs: nothing is remembered.
* Stopping a hanging tool or check.

## 16. As built: V1

`agent/src/hermes_agent/verify.py`; tests in `agent/tests/test_verify.py`.

| Subject | As built |
|---|---|
| Policy | `VerificationPolicy` has `mode` only, and only `report` is accepted. There are no numbers yet, so VF30 moves to V2 |
| Status | `failed` or `unverified`. `claims` is always `unchecked`, so nothing is `verified` |
| Made good | the same tool with the same arguments, later, with a usable result. A corrected argument counts as not made good until contracts name resources (V2): a false alarm that report mode can carry |
| A run that did not finish | `actions` is `failed` |
| A check that raised | `unverified`, `actions` `unresolved`, one `inconclusive` record and an internal error event |
| Records | no `digest`: V1 reads no result text. `effects` lists the call number, step, tool and state |
| Events and trace | `VERIFICATION_FAILED` once per run when `actions` is `failed` or `unresolved`; one trace step of kind `verify` |
| Not wired | `Orchestrator` takes no policy yet and task records carry no checks (V4) |

## 17. As built: V2

`agent/src/hermes_agent/contracts.py` and the wiring in `loop.py` and `planner.py`; tests in
`agent/tests/test_verify_contracts.py`. Still `report` only.

**What now changes a run**, with a `VerificationPolicy` set: a precheck can refuse a call; a probe is one more counted read-only
call, so it can use up `max_tool_calls` or `max_chars`; and the rule in the first row below can refuse a write. The first two need
a contract. **The last one does not**, so with verification on and no contracts a run can differ from V1 after a doubtful write.
Without a `VerificationPolicy` nothing changes.

| Subject | As built |
|---|---|
| **Added to the text: an uncertain write** | A write is uncertain when its outcome is unknown and no probe confirmed it, or when it was done and its result is withheld, cut, `partial`, invalid or could not be checked. It never gets a `passed` record (`made_good`, `effect_known`, `post_check`, `step_done`), and `Effect.doubt` says why. Then: the same call is never made again; a tool whose contract declares `resources` is refused further writes that touch them (`unresolved_resource`), or every write with resources if they can not be told; a tool that declares none is refused altogether (`unconfirmed_write`). A probe that says "not done" releases nothing: it may be reading late. There is no idempotency declaration, so nothing is ever retried |
| A write is made good | Only by the same call. Another write to the same resource says nothing about the first. A bad read can still be made good by another read of the same thing |
| Contract functions | They get the arguments as asked, before the runner validates them, each its own copy. A function that raises, overruns or answers anything but the listed words has passed nothing |
| Precheck | Asked before the approver and again before every attempt. Only the word `passed` lets the call run |
| `validate` | May also answer `partial`. It reads the redacted, screened, capped text. A failed or inconclusive read is not made good and is not evidence; the model is still given the text (report mode). A write whose result fails, can not be checked or is `partial` gets a `post_check` record that a later call does not repair |
| Cut results | Recognised by the runner's `[result cut]` marker. The `cut` field of 5.2 would be a `secbase` change and was not made. A result that ends in the same words by itself is taken as cut. A cut write result is `post_check` `inconclusive`, even when `validate` passes it |
| Stale reads | Recorded (`fresh`, code `moved` or `aged`) and visible to a precheck (`RunView.observed`). With no claims yet, a stale read decides no status |
| Probes | Once per unknown call, at most `max_probes`, never for a read. The probe tool must still be read-only and need no approval when it runs; its own precheck and `validate` apply. Only a whole result that passes `validate` shows anything, either way: a cut or `partial` one is `still_unknown`. After an earlier identical write in the run, seeing the effect is `still_unknown` too. The write is never made again, and the model is not told what the probe found |
| Probe records | A probe counts in `tool_calls` and shows in the trace (kind `verify`). It has no `CallRecord` |
| Escalation | The event `VERIFICATION_ESCALATED` (two counts). `on_escalate` is V3 |
| Plan steps | A confirmed write completes a `fixed_call` step. A `tool` step stays `inconclusive`: it may have had more to do. A step with an uncertain write is `inconclusive`, or `failed` if the result was invalid. `RunResult.outcomes` is not changed by this: a done write with a doubtful result still reads `ok` there and dependent steps run (report only) |
| Numbers | `max_probes` (1 to 32; not set: 4, in request mode as many as the write list can need), `max_check_seconds` (above 0 to 60, default 5), `max_age_seconds` (above 0 to 3600). `max_claims`, `max_corrections` and `max_judge_calls` belong to V3 and V5 |
| Records | No `digest` yet: nothing reads it before claim checks |
| Not wired | `Orchestrator` takes no policy, so delegated runs are not checked (V4) |

Gaps that stay: a probe judge that answers `passed` for something that was already there before the write can not be told from a real confirmation; a change made outside the run is invisible; a running check can not be interrupted; a precheck adds time between the approval's last look and the call.
