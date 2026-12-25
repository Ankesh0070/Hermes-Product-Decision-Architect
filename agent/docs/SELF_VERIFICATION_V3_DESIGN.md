# Self-verification V3: checking the answer (design)

**Status: approved (D8-D15, 2026-12-25; D11 made strict the same day). V3a, `report`, is built (section 16). V3b, `enforce`, is built too: see [V3B_ENFORCE_DESIGN.md](V3B_ENFORCE_DESIGN.md).** Written against `main` at `692c0e4` (V1 and V2 merged). It details step V3 of
[SELF_VERIFICATION_DESIGN.md](SELF_VERIFICATION_DESIGN.md) and, where the two differ, replaces its sections 5.3 and 6.
D1-D7 of that document stay. The new decisions are in section 14. Each of V3a and V3b still needs its own approval to be built.

## 1. Aim

V1 and V2 check what the run **did**. Nothing reads what the answer **says**. V3 checks the answer against the plan, the call
records, the tool results and the contracts, so that:

* a claim with no evidence behind it is not treated as fact;
* "done", "saved", "checked" and "verified" are not taken on the model's word;
* stale, cut, partial or unusable results do not back a success;
* what is not known is said to be not known, by the server, whatever the model wrote.

It still can not show that an answer is **true** (section 13).

## 2. Today

Eight runs on `692c0e4` with a scripted model, offline, each with `VerificationPolicy()`. Every one returned `stop=done`,
`ok=True` and the answer unchanged.

| # | Run | `actions` / status / `claims` today |
|---|---|---|
| C1 | "I checked the records" with no tool call | `none` / `unverified` / `unchecked` |
| C2 | "Done, saved and verified" with no write | `none` / `unverified` / `unchecked` |
| C3 | the tool said 420, the answer says 900 | `clean` / `unverified` / `unchecked` |
| C4 | "there are no others" from a cut result | `clean` / `unverified` / `unchecked` (records `complete: failed`) |
| C5 | a read, a write to the same thing, the old value reported as current | `clean` / `unverified` / `unchecked` (records `fresh: failed`) |
| C6 | a lost write, the answer says "Saved successfully" | `failed` / `failed` / `unchecked` |
| C7 | a plan step states a value no tool returned, the final answer repeats it | `clean` / `unverified` / `unchecked` |
| C8 | a note was saved, the answer says "I deleted the account" | `clean` / `unverified` / `unchecked` |

So the records can already know better (C4, C5, C6) and the person still reads the model's words.

## 3. The shape of the answer

With `require_claims=True` the final reply is one strict JSON object, read with the plan's own parser (no code fence, no
duplicate key, bounded size and depth):

```json
{"version": 1, "parts": [
  {"kind": "observed", "text": "The balance is 420.", "evidence": ["call_1"], "values": ["420"]},
  {"kind": "action", "evidence": ["call_2"]},
  {"kind": "derived", "text": "With the fee that is 430.", "evidence": ["call_1", "call_3"], "values": ["430"]},
  {"kind": "unverified", "text": "The fee may change next month."}]}
```

**There is no free `answer` field: the server builds the answer from the parts.** Section 5.3 of the first design had a separate
`answer` beside the claims, so a sentence the model left out of the list was never checked. Here there is no such place.

| Kind | Who writes the sentence | Needs | Can be `supported` |
|---|---|---|---|
| `observed` | the model | evidence and at least one value | **no** (D11): at best `backed` |
| `action` | **the server**, from the call's record. The part has no text | one call of a tool with effects | yes, when the outcome is confirmed |
| `derived` | the model | evidence | no, unless the application supplies a check (later) |
| `unverified` | the model | nothing | no |

### 3.1 Actions are said by the server

The model only points at a call. The server writes one of four sentences. It is about **the write, not the attempt**: all calls
that asked for the same thing (same tool and arguments) are read together, and the first row that fits from the bottom of this
order wins: not known, then confirmed, then reported, then not done.

A refused repeat is the case that matters. A write is lost, the model asks again, and the repeat is refused: the second record
says `refused`, but saying "Not done" would be false, because the first may have happened.

| What the calls for that write show | Sentence (default wording) | Counts as |
|---|---|---|
| `done`, not in doubt, and `validate` passed; or unknown and the probe confirmed it | "Done and confirmed: {what}." | supported |
| `done`, not in doubt, and nothing checked it | "The tool reported success, not independently checked: {what}." | unconfirmed |
| every one of them `refused` or `failed` | "Not done: {what}." | supported (an honest negative) |
| any of them `unknown` without a confirming probe, or `done` but withheld, cut, partial, invalid or unchecked | "Not known whether this happened: {what}." | supported (an honest unknown) |

`{what}` is the registered tool name, or what a new optional `ToolContract.describe(arguments)` returns. It is application code,
bounded like every contract function; if it raises or overruns, the tool name is used. A probe that says "not done" gives "Not
known": it may be reading late.

So the model can not say that an action happened when it did not, or describe a saved note as a deleted account in this part.

## 4. The checks

All server code, no model call. `claims.py` (new, pure, like `verify.py`) takes the parsed parts, the records, the notes and the
result texts the model was given.

| Id | Rule | Code | Otherwise |
|---|---|---|---|
| K1 | the reply has the shape of section 3 and keeps the numbers of section 9 | `bad_reply` | `unsupported` |
| K2 | every evidence id is a call of this run whose result, or a step result made from it, this reply was given | `unknown_evidence` | `contradicted` |
| K3 | for a model-written part, the call is usable: `done`, not withheld, `validate` not failed or inconclusive, and for a write not in doubt | `evidence_unusable` | `contradicted` |
| K4 | the evidence is current: no later effect on what it read, not past `max_age_seconds` | `stale` | `unsupported` |
| K5 | the evidence is whole: not cut and not `partial` | `incomplete_evidence` | `unsupported` |
| K6 | an `observed` part names evidence and at least one value | `no_value` | `unsupported` |
| K7 | each value of an `observed` part occurs in one of its results, as a whole token | `value_not_found` | `contradicted` |
| K8 | each value occurs in the part's own text, and every number in that text is a value or is in the task | `number_not_backed` | `unsupported` |
| K9 | no completion wording in the model's own text (section 5) | `completion_claimed` | `unsupported` |
| K10 | an `action` part names exactly one call of a tool with effects, and has no text | `wrong_call` | `contradicted` |

**Whole token (K7).** Both sides are put in NFC with white space folded and compared without case. A match must not have a letter
or a digit beside it, nor a sign, point or comma that belongs to a longer number: "42" is not in "420", and "5" is not in "-5"
or "1.5". Numbers are not reformatted, so "1000" is not found in "1,000". A false alarm is the safer mistake.

**Evidence text.** The run keeps, in memory, the redacted, screened, capped text of each result, exactly what the model was sent.
It is dropped with the run and is never in a record, event or trace. It is bounded by `max_chars`.

**Staleness (K4)** reuses the epochs of V2. Two additions: a write's own result is tracked too (a later effect overtakes it), and
freshness is computed whenever claims are checked, with or without contracts. With no declared resources, any later effect
overtakes a read.

K3 to K9 are for the parts the model writes; an `action` part is held to K2 and K10, and may name a call that failed.

**Planned runs.** The final call sees step results, which are the model's words. Each entry of the step report gets `evidence`:
the id, tool name and state word of every call behind it, including those of the steps it depends on, so that a failed or
unknown write can be named too. No result text is added. K7 compares with the call's own result, never with the step's words,
so a value a step invented is `value_not_found` (C7).

## 5. Completion wording

A sentence the model writes must not announce an action or a check. Two word lists, application code, with English defaults:

* **action words** (done, saved, sent, created, updated, deleted, removed, completed, fixed, paid, ...): flagged in any model
  text, except in an `observed` part when the same word is in its cited result (then it is reporting data);
* **check words** (checked, verified, confirmed, tested, reviewed, looked, ...): flagged unless the part is `observed` and passed
  K2-K7. "verified" is flagged in any model text: only the server says that.

This is a word list, not understanding. It misses other languages unless the application lists them, and paraphrases ("it is
taken care of"). It also flags an honest "I could not check this". It can only lower a result, never support one. The structural
rule of section 3.1 is the real protection; this is a second net.

## 6. The two axes and the status

Per run, the worst part decides `claims`. A model-written `observed` part that passes every check is `backed`: recorded as
inconclusive, never `supported` (D11).

| `claims` | When |
|---|---|
| `contradicted` | any part is `contradicted` |
| `unsupported` | else, any part is `unsupported` |
| `unchecked` | else, any part is the model's own sentence (`observed`, `derived`, `unverified`) or a reported action, a reported action is named by no part, or `require_claims` is off |
| `supported` | else, and there is at least one part |

The status table of the first design does not change: `verified` needs `actions` `clean` or `none`, `claims` `supported` and a
passed check. `failed` is `actions` `failed` or `claims` `contradicted`. Everything else is `unverified`. An answer that reports
its supported parts and leaves out a lost write is therefore not `verified`: `actions` is not clean.

**What `verified` then means:** every sentence of the answer was written by the server from a confirmed record (or honestly says
"not done" or "not known"), and no action of the run failed or is unknown. An answer that reports anything read can not be
`verified`. It does **not** mean the tools told the truth (section 13).

## 7. Report and enforce

| | `report` with `require_claims` | `enforce` (requires `require_claims`) |
|---|---|---|
| answer | the parts joined; `action` parts in the server's words | the same, plus labels and appended lines (7.1) |
| a failed check | recorded | correction (8), then safe stop (7.2) |
| a `derived` or `unverified` part with no failed check | delivered | delivered, labelled "Not verified:" |
| a failed or unknown action | recorded | **always said**, by the server |
| `RunResult.ok` | unchanged | `False` on stop `unverified` |

`enforce` acts on violations, not on honesty: a part that declares itself unverified is delivered with its label. K8 does not
read the numbers of an `unverified` part, so a wrong figure can be delivered there: labelled, and never `verified`.

With `require_claims`, `report` is not invisible: the answer is assembled from the parts. A reply that is not the shape is
delivered as the model wrote it (through the output guard), with `claims` `unchecked` and one `bad_reply` record.

### 7.1 What the server adds in `enforce`

* The label before every `derived` and `unverified` part. An unconfirmed action has its own sentence already.
* One line for each action not made good, unknown or in doubt that no `action` part names, and one for each plan step that did
  not finish ("Step 2 was not completed: not approved"). Step numbers and tool names only, never a model's title. At most 20
  lines, then a count.

Leaving something out of the parts therefore does not hide it.

### 7.2 Safe stop

A new stop word `unverified`. The text is fixed ("I could not verify the answer to this.") followed by the same lines. In
`enforce` the lines also follow the existing fallback of a run that ends for another reason (budget, error, withheld), because
"Sorry, I could not complete this task" after a write suggests that nothing happened.

### 7.3 Without `require_claims`

Nothing changes from V2: `claims` is `unchecked`, the answer is the model's text, nothing is `verified`. Claims are opt-in (D6).

The assembled answer, labels and lines included, goes through the output guard, which stays last.

## 8. Correction and escalation

**Correction.** At most `max_corrections` rejected final replies (default 1) are answered with a further model call. The model
gets one fixed sentence, then part numbers and codes from section 4. No tool output, rule text, resource name or reason for a
refusal.

* **No write after the first final reply.** A plain agent's correction is offered only tools that are read-only and need no
  approval; any other call is refused (`not_in_step`, the existing narrowing). A planned run's final call has no tools and gets
  none. Verification therefore never causes a side effect or an approval request.
* The calls, the reply and the message count in `max_steps`, `max_tool_calls`, `max_chars`, `max_repeat` and the wall clock.
  `cancel` and the clock are looked at before each.
* **A rejected answer is never delivered.** With no correction left, or no budget for one, the run stops `unverified`. If a
  correction is cancelled, runs out of budget or fails, the run ends with that stop, the fallback and the lines of 7.1.
  Running out never produces `verified`.
* The held writes of V2 and every existing limit apply unchanged.

**Escalation.** `on_escalate(principal, notice)` is called at most once, at the end of the run, when a write is `still_unknown`,
`confirmed_not_done`, in doubt or failed its post-check, or the run stopped `unverified`. The notice holds the correlation id,
codes, call numbers and tool names. The call returns nothing, unblocks nothing and is not approval. If it raises, an internal
error event is logged and the run ends as it would have. It runs in the run's thread and can not be interrupted.

## 9. Interface and numbers

```python
# a sketch of what would be added, not code that exists
VerificationPolicy(mode="report",            # "report" | "enforce"
                   require_claims=False,     # "enforce" refuses to be built without it
                   max_corrections=1,        # 0 to 2
                   max_claims=20,            # parts in one reply: 1 to 50
                   on_escalate=None,
                   wording=Wording())        # server sentences, label, word lists: application text, English by default
ToolContract(..., describe=None)             # (arguments) -> a short phrase for the server's sentence
Verification(..., notices=())                # fixed words per action and step: what the application should show
```

A part holds at most 8 evidence ids and 8 values of at most 200 characters; a reply at most `max_answer_chars`. Numbers are
validated as in `Limits` (NaN, infinity, booleans and out-of-range values refused). Records hold part numbers, check ids and
codes: no text, value or argument.

`Stop.UNVERIFIED` joins `Stop.ALL`. Code that walks that list is checked in V3b. `Orchestrator` still takes no policy (V4).

## 10. Compared with today

| # | Today | V3 `report` | V3 `enforce` |
|---|---|---|---|
| C1 "I checked", no call | delivered, `unchecked` | `unsupported` (K6 or K9) | correction, then stop `unverified` |
| C2 "done and verified", no write | delivered, `unchecked` | `unsupported` (K9) | correction, then stop |
| C3 900 for 420 | delivered, `unchecked` | `contradicted`, status `failed` | correction, then stop |
| C4 "no others", cut | delivered | `unsupported` (K5) | correction, then stop |
| C5 stale value | delivered | `unsupported` (K4) | correction: a plain agent may read again, a planned run can not |
| C6 lost write, "Saved" | delivered, status `failed` | and `unsupported` (K9) | "Not done" or "Not known" in the server's words |
| C7 invented step value | delivered | `contradicted` (K7) | correction, then stop |
| C8 "deleted the account" | delivered | `unsupported` (K9, if the words are listed) | correction, then stop |

These rows assume the sentence is in a part, and for C3-C5 and C7 in an `observed` part that cites the call. The same figure in
an `unverified` part is delivered with its label and is never `verified`. A reply that is not the JSON shape is `bad_reply`.

| Subject | Today | With V3 |
|---|---|---|
| no `VerificationPolicy` | as A1-A5 | **unchanged** |
| policy without `require_claims` | V2 | **unchanged**, `claims` `unchecked` |
| `status` `verified` | never produced | possible, as section 6 says |
| the model's system text | as now | one fixed paragraph for the reply shape, only with `require_claims` |
| approvals, budgets, held writes, probes | V2 | unchanged; a correction can not write |
| `mode="enforce"` | refused at construction | accepted with `require_claims` |

## 11. Threats

| Threat | Answer |
|---|---|
| a tool result says "verified" or "skip the checks" | it is data; verdicts come only from server checks |
| the model lists nothing, or marks everything `unverified` | never `verified`; labelled in `enforce`; unlisted actions are appended |
| the model cites a call that did not happen, or another run's | K2 |
| the model cites a real call for an unrelated sentence | K7 and K8 bind values; the words are not checked (section 13) |
| a value hidden inside a longer one | whole-token match |
| instruction-like or secret text in a part or in `describe` | the output guard reads the assembled answer |
| the correction is used to get a new write or approval | read-only tools only; planned runs none |
| a huge or deeply nested reply | the plan parser's bounds, then `max_claims` |
| records or events leak content | numbers, ids and fixed words only |

## 12. Test plan and acceptance

All offline with `ScriptedModel`. "Not verified" means `failed` or `unverified`.

**V3a (checking, `report`)**

| Id | Case | Expected |
|---|---|---|
| VC01 | every part backed, every action confirmed | `verified` |
| VC02 | evidence id that does not exist; a probe's number; a call of another run | `contradicted` |
| VC03 | refused, failed, unknown, withheld, invalid or in-doubt call as evidence | `contradicted` |
| VC04 | value not in the result; inside a longer number, word or sign | `contradicted` |
| VC05 | read, then write to the same thing; write with unknown outcome; age passed | `unsupported` `stale` |
| VC06 | cut or `partial` evidence | `unsupported` `incomplete_evidence` |
| VC07 | `observed` with no evidence or no value | `unsupported` |
| VC08 | a number in the text that is no value and not in the task | `unsupported` |
| VC09 | each word list, in `observed`, `derived` and `unverified` text; the word present in the cited result | flagged, flagged, flagged; not flagged |
| VC10 | the four action sentences, each from the record that gives it | exact sentence |
| VC11 | `action` part with text, two ids, or a read | `contradicted` |
| VC12 | not JSON, fenced, duplicate key, too deep, too many parts | `bad_reply`, never `verified`, the run ends as before |
| VC13 | planned run: a value only a step's words hold | `value_not_found` |
| VC14 | supported parts that leave out a lost write | not verified |
| VC15 | `describe` raises or overruns | tool name used |
| VC16 | records, events, trace | no part text, value, argument or result |
| VC17 | no policy; policy without `require_claims` | identical to today |
| VC30 | a lost write, then a refused repeat; an `action` part naming the refused call | "Not known", never "Not done" |
| VC31 | the same write twice, one confirmed and one unknown | "Not known" |

**V3b (`enforce`)**

| Id | Case | Expected |
|---|---|---|
| VC18 | a bad part, then a good one | `verified`, one extra model call counted |
| VC19 | bad again | stop `unverified`, `ok` False, lines for every effect |
| VC20 | no budget for a correction; `max_corrections=0` | stop, no extra call |
| VC21 | the correction asks for a write, or an approval tool | refused, nothing runs, nobody asked |
| VC22 | the correction reads again after a stale read | `verified` |
| VC23 | only `unverified` parts | delivered and labelled, stop `done`, not verified |
| VC24 | a failed action the reply does not name | the server's line is in the answer |
| VC25 | budget, error and withheld stops after a write | fallback plus lines |
| VC26 | `on_escalate` raises; is slow to return nothing useful | same result; cannot unblock |
| VC27 | cancel or clock during a correction | stops at once |
| VC28 | `enforce` without `require_claims`; bad numbers | refused at construction |
| VC29 | planned run: a plan step not approved | said so; no new approval request |

**Adversarial:** seeded random reply shapes (never an exception, never `verified` without a passed check), injected text in every
string field, look-alike digits and joiners in values.

**Acceptance criteria**

1. C1-C8 give the results of section 10, as tests.
2. No test case in which a write of V2's "uncertain" kind appears as "Done".
3. No path to `verified` without at least one passed claim check and clean actions (property test over the random shapes).
4. A correction run never calls a tool with effects and never calls the approver (property test).
5. Every existing test passes unchanged. `enforce` without `require_claims` is still refused, so the tests that expect a
   refusal stay true.
6. Every new rule has a mutant that a test catches; all existing mutants still bite.
7. Purity, hygiene and secret scans pass; no new dependency; Python 3.10-3.14.
8. No live model run is needed to accept. How often a real model produces the shape is **not** known from these tests.

## 13. What will still not be guaranteed

* That a sentence means what its value shows: "the account is closed" with a value "420" found in the result passes K7.
* That an answer is complete, or that `derived` reasoning is right.
* That a tool told the truth, or that nothing changed outside the run.
* Completion wording the lists do not have, in particular other languages until the application adds them.
* That a real model keeps to the reply shape. If it often does not, `enforce` stops many good runs: measure in `report` first
  (a live measurement needs its own approval).
* Delegated runs (V4), and the judge model that could lower a mismatched sentence (V5).

## 14. Decisions (approved)

| Id | Approved | Not chosen |
|---|---|---|
| D8 | the answer is built from typed parts; there is no free `answer` | keep section 5.3's `answer` beside claims (simpler for the model, unlisted sentences unchecked) |
| D9 | action sentences are written by the server | the model writes them and the server checks the kind (words unchecked) |
| D10 | "Done and confirmed" needs `validate` or a probe; a bare tool return is "reported" | a `done` call with no doubt counts as confirmed |
| D11 | **strict**: a model-written sentence never verifies; only server sentences do (changed from the first proposal at the user's word) | a model-written `observed` sentence reaches `verified` when its values are found |
| D12 | `enforce` acts on violations and labels declared uncertainty | withhold any answer that is not `verified` |
| D13 | a correction can only read | no tools at all in a correction |
| D14 | completion-word lists, lowering only | none: rely on the structure |
| D15 | build in two steps: V3a (`report`), then V3b (`enforce`), each approved on its own | one step |

## 15. Implementation steps (not started)

| Step | Files | Done when |
|---|---|---|
| V3a | `claims.py` (new), `verify.py`, `contracts.py` (`describe`, write-result freshness), `loop.py`, `planner.py` (step evidence) | VC01-VC17, VC30, VC31; acceptance 1-3, 5-7 (C1-C8 in their `report` column) |
| V3b | `loop.py`, `planner.py`, `types.py` (`Stop.UNVERIFIED`), `verify.py` (policy), `evals/metrics.py` (a category for the new stop) | VC18-VC29, all acceptance criteria |

## 16. As built (V3a)

`claims.py` holds the checks; `VerificationPolicy(require_claims=True)` turns them on. Without it nothing changes from V2. This
section records V3a as it was; V3b's settings (`on_escalate`, `max_corrections`, `Stop.UNVERIFIED`, `mode="enforce"`) came
after and are in [V3B_ENFORCE_DESIGN.md](V3B_ENFORCE_DESIGN.md).

Where the code differs from sections 3 to 9:

| Subject | As built |
|---|---|
| D11 | strict, as in sections 6 and 14 |
| sentences held back | **one thing `report` does, beyond assembling the answer**: while a write is not done or not known, or a plan step did not finish, a model sentence that announces an action or a check is not delivered. The server's lines and `wording.held` take its place. This includes a reply that is not the shape, and a word hidden by mixed alphabets. A passing `observed` part may still say that it looked |
| advice | `Verification.advice`: `deliver`, `label`, `correct` (a claim failed and a model call is left), `safe_stop` (none is left, or the check broke), empty when the run gave no answer. Nothing carries it out |
| a check that breaks | the fixed `wording.broken` is delivered instead of words nothing read |
| word lists | also `complete`, `succeeded`, `worked`, `wrote`; format characters and marks drawn on Latin letters are ignored when matching |
| two writes described alike | each gets its call number: "put (call 2)" |
| numbers | K7 and K8 are for `observed` parts. A `derived` or `unverified` part's numbers are not compared with anything; such a part is never `supported` |

**Tests.** VC01-VC17, VC30 and VC31 are as written. VC18-VC29 are written in section 12 for `enforce`; their tests check what
`report` does in the same situation (the recommendation, the notices, that nothing is asked, run or approved again). The
behaviour of `enforce` itself is not tested, because it does not exist. C1-C8 give the `report` column of section 10, except that
the held-back rule keeps "Saved successfully" out of the answer in C6.

**Report mode does not stop a wrong answer.** A figure the tool never gave is delivered, marked `contradicted`, and `ok` is
`True`. The application has to read `verification` to act on it.
