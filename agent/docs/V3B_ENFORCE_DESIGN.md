# Self-verification V3b: enforce mode (design)

**Status: approved (D16-D22, 2026-12-25) and built. Tested offline only; no live model has run `enforce`.** Section 19 says
where the code differs. Written against `main` at `36502d6` (V3a merged). It details step V3b of
[SELF_VERIFICATION_V3_DESIGN.md](SELF_VERIFICATION_V3_DESIGN.md) and, where the two differ, replaces its sections 7 to 9 and
rows VC18 to VC29 of section 12. D1 to D15 stay. D11 stays strict: **a sentence the model wrote is never `verified`.** New
decisions are D16 to D22 (section 17).

Hermes is a general execution agent. Nothing here names an application, a domain or a tool.

## 0. What reading the V3a code changes

| Id | Found in `36502d6` or in the approved design | What this document does |
|---|---|---|
| F1 | V3 design 7.1 lists only actions that are not done, unknown or in doubt. In a safe stop a **confirmed** write would not be said, and a person told "I could not verify the answer" may do it again | every effect is listed (5.4) |
| F2 | VC18 and VC22 expect `verified` for replies that may hold an `observed` sentence, which D11 strict does not allow | expectations corrected (section 10) |
| F3 | `{"version": 1, "parts": []}` is delivered as "There is no answer to show." with `stop=done`, `ok=True` and no failed check (run offline on `36502d6`) | a violation in `enforce` (D18) |
| F4 | two V3a tests assert that V3b does not exist (`enforce` with `require_claims` is refused; `on_escalate` is not a field) | those assertions change (D16) |
| F5 | a write the tool merely reported, named by no part, is in neither the answer nor `notices`, only in `effects` (run offline on `36502d6`) | appended (D19) |
| F6 | when a checker raises, the report is `unchecked`, which is not a failing state | `enforce` treats it as a safe stop (5.1) |
| F7 | `_probe` takes the write to be the last record (`records[:-1]`, `signatures[-1]`). A later probe would compare the wrong write | the write is passed in (6.3) |

## 1. `report` and `enforce`

| | `report` (V3a, unchanged) | `enforce` (V3b) |
|---|---|---|
| purpose | say what is wrong | do not deliver what is wrong |
| a failed claim check | recorded; the answer is delivered, less any held-back sentence | correction, then safe stop |
| a reply that is not the shape | delivered as written, unless it announces something while a write is open or a step unfinished | **never delivered** |
| `advice` | recommended only | carried out |
| `derived`, `unverified` parts | delivered as written | delivered with a label |
| writes no part names | those not done or not known are in `notices`; all are in `effects` | all appended to the answer |
| a run that ends for another reason | fixed fallback | fallback plus one line for every effect |
| extra model or tool calls | none | at most the corrections and their reads and probes |
| `stop` | as before | may be `unverified` |
| `ok` | unchanged | `False` on `unverified` |

`enforce` acts on violations, not on honesty (D12): a reply that says what it does not know is delivered.

## 2. Opt-in

```python
VerificationPolicy(mode="report",          # "report" (default) | "enforce"
                   require_claims=False,   # default. "enforce" is refused without it
                   max_corrections=1,      # 0, 1 or 2. Read only in "enforce"
                   on_escalate=None)       # accepted only in "enforce"
```

* Nothing changes for an agent that does not set `mode="enforce"`: no policy, a V2 policy and a V3a policy behave as at
  `36502d6`.
* The mode belongs to the agent object and is fixed at construction. The model, the task, a plan and a tool result can not set
  or change it.
* `mode="enforce"` without `require_claims=True`, `on_escalate` outside `enforce`, and a `max_corrections` that is not a whole
  number from 0 to 2 raise `ValueError`. Nothing is silently switched on or ignored as a safety setting.

## 3. Claim lifecycle

`ClaimsState` keeps its four values. A new per-part state is derived from the codes V3a already records.

```
 proposed --bind evidence--> observed --value and wording checks--> reported
     |                          |                                      |
     |                          +--> stale | incomplete                +--> (model sentence ends here: never verified)
     +--> contradicted | unsupported

 server sentence about a write, built from the records --------------------> verified
```

| Part state | Meaning | Reached by | Codes | In `enforce` |
|---|---|---|---|---|
| `observed` (not final) | the cited result exists, was given to this reply and is usable | K2, K3 | | checked further |
| `reported` | true as far as the cited evidence goes, checked by nothing independent | an `observed` part that passed; a write the tool only reported | `backed`, `reported` | delivered |
| `declared` | the model says it has not checked | `derived`, `unverified` | `derived`, `unverified` | delivered, labelled |
| `verified` | **the sentence is the server's** and follows from the records. It can say "not done" or "not known": it does not mean success | `action` part, outcome confirmed, not done or not known | `confirmed`, `not_done`, `not_known` | delivered |
| `contradicted` | the records say otherwise | | `unknown_evidence`, `evidence_unusable`, `value_not_found`, `wrong_call` | violation |
| `stale` | the evidence is out of date | K4 | `stale` | violation |
| `incomplete` | the evidence is cut or partial | K5 | `incomplete_evidence` | violation |
| `unsupported` | nothing backs it | | `bad_reply`, `no_evidence`, `no_value`, `number_not_backed`, `ambiguous_text`, `completion_claimed` | violation |

With several codes the state is the first of: contradicted, stale, incomplete, unsupported. The run is `verified` only as at
V3a: `actions` clean or none, `claims` `supported`, at least one passed claim check. So **a run with any `observed`
sentence is never `verified`.**

## 4. Words that need evidence

| The answer says | Who may write it | Evidence required |
|---|---|---|
| "Done and confirmed: …" | server only | the write is `done`, not in doubt, and `validate` passed; or its outcome was unknown and the probe confirmed it |
| "The tool reported success, not independently checked: …" | server only | `done`, nothing checked it |
| done, saved, sent, created, updated, deleted, and the other action words | the model **only** in a passing `observed` part whose cited result holds the same word (it is reporting data) | otherwise `completion_claimed` |
| checked, confirmed, tested, reviewed, looked, inspected, validated, examined | the model only in a passing `observed` part | a usable, current, whole result holding each stated value |
| verified | never a model sentence | |

These are V3a's rules; `enforce` changes only what follows a failure. The lists are English; an application adds words through
`Wording`. They catch words, not meaning: "it is taken care of" passes.

## 5. Run behaviour

### 5.1 What is a violation

Any one of: a part `contradicted`, `stale`, `incomplete` or `unsupported`; `bad_reply`; no parts at all (D18); a checker
that raised (`review`, `notices` or `check_run`). A `check_error` gets **no correction**: it is a fault of the server, and the
run stops.

### 5.2 State machine

```mermaid
stateDiagram-v2
    [*] --> Running
    Running --> Checking: final reply
    Running --> Ended: budget, error, denied, loop, cancel
    Checking --> Guard: no violation
    Checking --> Ended: violation and cancel asked
    Checking --> SafeStop: checker broke, or no correction left, or no budget
    Checking --> Correcting: violation, correction left, budget left
    Correcting --> Correcting: read-only call, or a refused call
    Correcting --> Checking: final reply
    Correcting --> Ended: budget, error, denied, loop, cancel
    Guard --> Done: passed
    Guard --> Ended: withheld
    Done --> [*]
    SafeStop --> [*]: stop unverified
    Ended --> [*]: fallback plus effect lines
```

The decision after a violation is made in this order: cancel asked, then `cancelled`; checker broke, then `unverified`
(`check_error`); no correction left, then `unverified` (`claims` or `bad_reply`); `_before_model` refuses, then `unverified`
(`no_budget`); otherwise correct. Once a correction has started, whatever stops it is the stop. Running out never yields
`done` or `verified`.

### 5.3 Correction

* The server first looks again at unknown writes (6.3), then makes one further model call.
* The transcript gets the rejected reply as the assistant's message (whole, with its provider state, counted in `max_chars`
  before the call) and one server message: fixed sentences, then part numbers and codes. **No value, result, rule, word list,
  resource name, `describe` text or reason for a refusal.** The codes' meanings are fixed text in the code, not application
  wording.
* **No write and no approval after the first final reply.** A plain agent runs only tools that are listed read-only, need no
  approval and the caller may use. Any other call is refused (`not_in_step`, the existing narrowing) before anything runs,
  recorded and counted. This lasts for the rest of the run, not one turn. The list of tools the model is sent stays as it was
  (section 19, B1).
* A planned run's correction has no tools and gets no new ones. A tool call there ends the run as today
  (`unexpected_tool_call`).
* A rejected reply is never delivered, in whole or in part.
* Side effect of keeping records complete: a write a model asks for during a correction is refused and recorded, so the answer
  says "Not done: …" and `actions` is `failed`.

### 5.4 What the server adds, and the safe stop

* `Wording.label` ("Not verified:") before every `derived` and `unverified` part.
* After a delivered answer: one line for each write no `action` part names (all four outcomes), and one for each plan step
  that did not finish.
* Safe stop (`Stop.UNVERIFIED`): `Wording.unverified` ("I could not verify the answer to this.") plus a line for **every**
  effect, named or not, and each unfinished step. The same lines follow the fallback of every other non-`done` stop.
* Order: not known, not done, reported, confirmed, steps. At most 20 lines, then "and {n} more": the cap never drops an
  unknown before a confirmed one.
* The assembled text goes through the output guard, which stays last. If the guard refuses the lines, they are rebuilt with
  tool names instead of `describe` phrases; if it still refuses, the fixed sentence alone.

`RunResult.detail` on `unverified` is one of `claims`, `bad_reply`, `no_budget`, `check_error`. Because the run did not finish,
`check_run` records `actions=failed` and `status=failed`, as for any other stop; `effects` and `notices` say what did happen.

## 6. Writes that failed or are not known

### 6.1 Outcomes (unchanged from V3a)

| Records show | Server sentence | A model "success" sentence |
|---|---|---|
| confirmed | Done and confirmed | still a violation: only the server says it |
| reported | The tool reported success, not independently checked | violation |
| every attempt `refused` or `failed` | Not done | violation |
| `unknown` without a confirming probe; or `done` but withheld, cut, partial, invalid or unchecked | Not known whether this happened | violation |

A refused repeat after a lost write stays "Not known", never "Not done".

### 6.2 What a correction can and can not do

The model may rephrase, point at the call with an `action` part, or read with a safe tool. **A read by the model never changes
a write's outcome.** Only the contract's probe can. If the correction fails, the run safe-stops.

### 6.3 One more probe (D17)

Before the first correction call, each write of unknown outcome that no probe has **confirmed** and has a probe is probed once
more (a write
that arrived late may be seen now). The same function and the same checks as V2: probe tool read-only and needing no approval,
its precheck and validate, `max_probes`, `max_tool_calls`, clock and cancel. It can only raise "not known" to "confirmed";
"not there" stays "not known". Holds on resources are never released. The write's signature and arguments are passed in, so
the twin rule looks at the right call (F7). No write is ever repeated.

## 7. Numbers and values

`value_not_found` (the result does not hold the value) and `number_not_backed` (a number in the sentence is no value and not
in the task) are violations. **The server never replaces a number with the right one**: a correction asks the model again, and
the check is applied again to what it says.

Not checked, and so able to be wrong: numbers in `derived` and `unverified` parts (delivered labelled, D12), numbers written
as words, units and meaning. "1,000" against "1000" is a false alarm, which in `enforce` costs a correction or a stop.

In a planned run the final call sees step results, not tool results. If a step invented a value, the correction can not
recover the right one; it can only drop it or declare it unverified.

## 8. Lost writes and stale reads

* V2's holds apply unchanged: after an unconfirmed write, no second write that could be the same one.
* A read overtaken by a later effect of the run, or past `max_age_seconds`, is `stale`; freshness is taken again at each check.
* A plain agent may read again in a correction. The new sentence can be `reported`, delivered with `status` `unverified`,
  never `verified` (D11). A planned run can not read again.
* A change made outside the run is not seen. No design here claims otherwise.

## 9. Existing rules

| Rule | In a correction |
|---|---|
| approval | never asked; a tool that needs it is not run |
| permissions | the caller's, asked again by the runner for every call |
| `max_steps` | every correction model call and each retry of it counts |
| `max_tool_calls`, `max_probes`, `max_repeat`, `max_denials` | reads, refused calls and the extra probe count as now |
| `max_chars` | the replayed reply and the correction message are charged before the call |
| `max_seconds` | looked at before each call; a model or tool already running is not interrupted |
| `model_retries`, `tool_retries` | unchanged; a retry is not a further correction |
| user interrupt | `cancel` is looked at before the correction, the probe and each call; a failing check is a cancel |
| held writes, prechecks, safe stops of V1 and V2 | unchanged |

**Escalation.** `on_escalate(principal, escalation)` is called at most once, at the end, when a write is still unknown,
confirmed not done, in doubt or failed, or the run stopped `unverified`. It returns nothing, approves nothing and unblocks
nothing. If it raises, an internal-error event is logged and the result is the same. It runs in the run's thread.

## 10. Test harness and the 31 cases

### 10.1 No live model

The model contract is unchanged: `model(system, transcript, tools) -> Turn`. Everything uses `ScriptedModel`,
`RepeatingModel`, the in-memory store fake with its "lost" writes, `ScriptedApprover` and an injected clock. New helpers, in
tests only: a model that records what a correction sent it, a model that always asks for a write when corrected, and seeded
random reply shapes. No network, no key, no `.env`; fixed seeds.

### 10.2 V3a's cases in both modes

The V3a tests keep checking `report`. `enforce` expectations are new tests in `tests/test_verify_enforce.py`.

| VC | Case | `report` (today) | `enforce` |
|---|---|---|---|
| 01 | every part backed, every action confirmed | delivered; `verified` only if all sentences are the server's | the same, no extra call |
| 02 | evidence that does not exist | `contradicted` | correction, then stop |
| 03 | unusable call as evidence | `contradicted` | correction, then stop |
| 04 | value not in the result | `contradicted` | correction, then stop |
| 05 | stale | `unsupported` | correction (may re-read), then stop |
| 06 | cut or partial | `unsupported` | correction, then stop |
| 07 | no evidence or value | `unsupported` | correction, then stop |
| 08 | unbacked number | `unsupported` | correction, then stop |
| 09 | completion words | flagged or not | flagged: correction; not flagged: delivered |
| 10 | the four action sentences | exact sentences | the same; honest, so no correction |
| 11 | wrong `action` part | `contradicted` | correction, then stop |
| 12 | reply not the shape | `bad_reply`, delivered unless held back | never delivered; correction, then stop |
| 13 | planned: value only a step's words hold | `value_not_found` | correction without tools, then stop |
| 14 | a lost write left out | not verified, notice | delivered with the appended line |
| 15 | `describe` raises or overruns | tool name | the same |
| 16 | records, events, trace hold no content | holds | also rejections, escalation and new events |
| 17 | no policy, or no `require_claims` | as V2 | unchanged; `enforce` needs `require_claims` |
| 18 | bad reply, then a good one | advice `correct`, no call | one extra call; `verified` only if the good reply is server sentences, else `done` and `unverified` |
| 19 | bad again | advice only | stop `unverified`, `ok` `False`, every effect listed |
| 20 | no budget, or `max_corrections=0` | advice `safe_stop` | stop, no extra call |
| 21 | correction asks for a write or an approval tool | nothing runs | refused, recorded, nobody asked |
| 22 | read again after a stale read | | delivered, `done`, **`unverified`** (design said `verified`, F2) |
| 23 | only `unverified` parts | delivered | delivered labelled, `done` |
| 24 | failed action not named | notice | line in the answer |
| 25 | budget, error, withheld after a write | fallback, notices | fallback plus lines |
| 26 | escalation | no such field | called once; raising changes nothing (test changes, D16) |
| 27 | cancel or clock during a correction | cancelled | stops at once |
| 28 | refused settings | `enforce` refused | refused without `require_claims` (test changes, D16) |
| 29 | planned: step not approved | said in notices | line in the answer, no new request |
| 30 | lost write, then refused repeat | "Not known" | "Not known" |
| 31 | same write twice, one unknown | "Not known" | "Not known" |

C1 to C8 of the V3 design give its `enforce` column, with C6 ending in the server's sentence after correction or stop.

## 11. New tests, mutants, regression

| Id | New test |
|---|---|
| E01 | safe stop after a confirmed write lists it |
| E02 | an unnamed reported write is appended |
| E03 | empty `parts` is a violation |
| E04 | `review` or `check_run` raising gives a safe stop and none of the model's words |
| E05 | the extra probe confirms: "Done and confirmed" |
| E06 | the extra probe says "not there", is over budget, or sees a twin: stays "Not known" |
| E07 | two unknown writes: each probe is judged against its own call |
| E08 | the correction message holds part numbers and codes only (canaries in results, `describe`, wording) |
| E09 | narrowing still holds after several read turns in a correction |
| E10 | no rejected text in the result, events or trace |
| E11 | a model retry counts a step and not a correction |
| E12 | both adapters accept reply-then-correction, with and without stored state (adapter tests only) |
| E13 | the guard refusing the lines degrades as in 5.4 |
| E14 | the 20-line cap keeps unknowns |
| E15 | two concurrent runs of one agent keep their own counts |
| E16 | a `report` run makes no extra call and adds no label or line |
| E17 | a planned correction calls no tool and never the approver |
| E18 | seeded properties: no exception; no write or approval during a correction; `verified` only with a passed check and clean actions; every effect said or counted in every non-`done` text |

**Mutants** (each must be caught), numbered after M334: the mode and `require_claims` refusals; the `max_corrections` bounds;
each member of the violation set; each branch of the decision order; the read-only and needs-approval filters; the narrowing
lasting; a rejected reply delivered; a confirmed write missing from a stop; line order and cap; the extra probe's signature,
budget and direction; escalation once; charged characters; labels; the guard over the lines.

**Regression.** Every existing test passes unchanged except in the two places of D16 (one case of
`test_vc28_enforce_and_wrong_numbers_are_refused`, and the `on_escalate` refusal in the VC26 test). The V1 and V2 tests that
refuse `mode="enforce"` stay true, because they give no `require_claims`. Mutant M174 quotes the mode check and is repaired;
it must still be caught. The 165 parity tests are not touched.

## 12. Typed contracts (proposal, not code)

```python
class Stop:  UNVERIFIED = "unverified"                    # joins Stop.ALL

class PartState:                                          # derived from a part's codes
    VERIFIED, REPORTED, DECLARED, CONTRADICTED, STALE, INCOMPLETE, UNSUPPORTED

@dataclass(frozen=True)
class VerificationPolicy:                                 # two new fields
    max_corrections: int = 1
    on_escalate: Optional[Callable] = None

@dataclass(frozen=True)
class Wording:                                            # new, validated like the others
    label: str = "Not verified:"
    unverified: str = "I could not verify the answer to this."
    more: str = "And {n} more."

@dataclass(frozen=True)
class Rejection:                                          # one final reply that was not accepted
    attempt: int                                          # 1 is the first
    failures: tuple                                       # (part number, code, PartState)

@dataclass(frozen=True)
class Verification:                                       # two new fields, both with defaults
    rejections: tuple = ()
    corrections: int = 0                                  # further model calls made

@dataclass(frozen=True)
class Escalation:
    correlation_id: str
    stop: str
    writes: tuple                                         # (call number, tool, outcome)
    codes: tuple
```

No record holds text, a value, an argument or a result. `CorrectionState` (rejections, the narrowed tool list) lives in the
run's own `_State`, never on the agent.

Files V3b would change: `loop.py`, `planner.py`, `verify.py`, `claims.py`, `types.py`, `__init__.py`, `evals/metrics.py` (a
category for the new stop), `tools/mutation_check.py`, tests, README and docs. Not `secbase`, adapter sources,
`orchestrator.py`, `tasktree.py`, `app/` or `ui/`.

## 13. Delegated runs: **V4, out of scope**

`Orchestrator` takes no `VerificationPolicy` and builds its child agents without one. V3b changes neither. A child's words are
not checked, and a parent's claim backed only by them is backed by nothing checked. Judge models are V5.

## 14. Real models: what is not known, and how to find out

Offline tests say nothing about how often a real model keeps to the JSON shape, how often the word lists flag an honest
sentence, or whether a correction helps. The live smoke run of 2026-12-24 was made before V3a.

| Stage | What | Needs |
|---|---|---|
| L0 | build V3b with scripted models only | approval of this design |
| L1 | `report` mode, synthetic tasks, in-memory tools, about 20 tasks on each available provider; retry at most 1; stop on a loop, timeout or unexpected cost | separate approval; a small script (`chat_live` has no verification option) |
| L2 | `enforce` on the same tasks | separate approval |

Kept: counts only (replies in shape, codes, corrections that passed, stops, calls, tokens). Proposed gate before anyone is
advised to turn `enforce` on: at least 95% of replies in shape, at most 5% of honest replies flagged, no claim of an open
write delivered. About 20 runs give a rough sign, not a rate. No cost is estimated here.

## 15. Rollback, observability, failure report

**Rollback.** Per agent: `mode="report"`, or no `require_claims`; no code change. In the repository: revert the one squash
commit. There is no stored data or schema. Rolling back runs nothing again.

**Events** (fixed words and numbers only): new `VERIFICATION_CORRECTION` (attempt, failed parts, code counts). A safe stop is
already logged by `AGENT_STOPPED` with `stop=unverified`; `VERIFICATION_FAILED` and `VERIFICATION_ESCALATED` stay. The trace
gets a `verify` step per rejection with outcome `rejected`.

**Failure report**, what an application reads:

```
stop=unverified  detail=claims  ok=False
verification.status=failed  claims=contradicted  actions=failed  corrections=1
verification.rejections: (1, ((2, "value_not_found", "contradicted"),)), (2, ((2, "value_not_found", "contradicted"),))
verification.effects / notices: what was done, not done or not known
text: I could not verify the answer to this. Done and confirmed: <what>.
```

## 16. Acceptance checklist

- [ ] No `enforce` run delivers any text of a rejected reply.
- [ ] No write and no approval request after the first final reply (property test).
- [ ] No "Done" for an uncertain, partial, failed or unknown write.
- [ ] In every `enforce` run that does not end `done`, each effect is said in the text or counted in "and {n} more".
- [ ] No path to `verified` for a run holding a model sentence (D11).
- [ ] Every correction is within the step, call, character, time and cancel limits.
- [ ] Default behaviour unchanged: all existing tests pass, with only the two D16 places edited.
- [ ] VC01 to VC31 and E01 to E18 pass on Python 3.10 to 3.14.
- [ ] Every new rule has a mutant that a test catches; all old mutants are caught.
- [ ] Purity, hygiene, secret scan and `git diff --check` clean; no new dependency.
- [ ] No live call was needed.

## 17. Decisions to take

| Id | Question | Recommended | Other |
|---|---|---|---|
| D16 | edit the two places in V3a's tests that say V3b does not exist | yes, only those | another opt-in name that keeps them true (the tests would then mislead) |
| D17 | probe an unknown write once more inside a correction | yes | keep V2's single probe: smaller, but a correction can then never settle a lost write |
| D18 | empty `parts` is a violation | yes | deliver "There is no answer to show." |
| D19 | append every write no part names, reported and confirmed too | yes | only the open ones (the V3 design), with F1's risk |
| D20 | label a `reported` (`observed`) sentence as not verified | no, as approved: `status` says it | yes: honest to a reader of the text, but nearly every answer is labelled |
| D21 | `max_corrections` default | 1 | 0: no extra calls, more stops |
| D22 | `enforce` is not advised for use until L1 is done | yes | advise it on offline tests alone |

All seven were approved as recommended on 2026-12-25.

## 18. Risks

| Id | Risk | Limit |
|---|---|---|
| R1 | a real model often misses the shape, so `enforce` stops good runs | off by default; L1 before use; one setting back |
| R2 | ordinary words ("added", "changed", "complete", "worked") flag honest sentences, which now costs a call or a stop | measured in L1; lists can only be added to today |
| R3 | a `reported` sentence reads as fact | `status`; D20 |
| R4 | paraphrase or another language passes; the name "enforce" suggests more | the server's lines do not depend on words; stated in the docs |
| R5 | the extra probe confirms the wrong write | F7, E07, the twin rule |
| R6 | cost and delay of a correction | at most 2, within all budgets |
| R7 | a long rejected reply leaves no room for a correction | safe stop `no_budget`, never delivery |
| R8 | a safe stop reads as "nothing happened" and a person repeats a write | every effect listed |
| R9 | an application reads `ok` or `done` as verified | documented: only `verification.status` |
| R10 | a write asked for during a correction turns good actions into `failed` | refused and said; accepted to keep records complete |

## 19. As built

| Id | Subject | As built | Why |
|---|---|---|---|
| B1 | what a correction is offered (5.3) | the tool list sent to the model does not change; a call outside the safe tools is refused before the runner | a provider can tie replayed thinking to the tool list: removing a tool mid-conversation invalidates it (Anthropic's preserved thinking), and the Claude adapter's fake refuses it |
| B2 | the extra probe (6.3) | also made for a write an earlier probe saw as not there | it may have arrived since; the result can still only become "confirmed" |
| B3 | a plan step whose write the extra probe confirms | the step stays `call_failed`, so the text says both "Done and confirmed: …" and "Step 1 was not completed: call failed." | what depended on the step did not run; `report` mode records the same |
| B4 | a checker that breaks | caught after `check_run` and the notices too, and turned into `unverified` / `check_error` | E04 |

**Known limits.**

* Offline only: fake and scripted models. How often a real model misses the reply shape, or is flagged for an ordinary word,
  is not measured (section 14). Do not turn `enforce` on for use before L1 (D22).
* `enforce` checks evidence, not meaning. A sentence with no number, no flagged word and `kind` `unverified` is delivered with
  the label.
* The server's lines and the labels are English unless `Wording` is given.
* A model offered a tool may still ask for it in a correction. The request is refused, counts against `max_denials`, and the
  answer says "Not done: …".
* `Orchestrator` takes no verification policy, so child runs are not covered (V4).
