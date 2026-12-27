# P0 gap map: Master PRD against this repository

Compares every P0 requirement of the "Hermes Universal Agent — Master PRD", version 1.0 (25 December 2026, not stored in this
repository), with `main` at `ef60f1d`. Requirement ids are the PRD's. The wording here is a short paraphrase.

**This is a reading of the code with some offline probes. It is not a certification, and nothing here changes any code.**

## Verdict

| | Met | Partial | Missing |
|---|---|---|---|
| 26 P0 requirements | 2 | 17 | 7 |
| 19 P0 acceptance tests (PRD section 23) | 6 | 9 | 4 |

The loop, the limits, the tool allow-list, approvals and the claim checks exist and are tested. What an execution agent needs to
do real work does not exist yet: a durable record of actions, project identity, and file, code or application tools.

* **Met**: the main behaviour is in the agent and has tests.
* **Partial**: some of it is there; the last column says what is not.
* **Missing**: nothing in the agent does it.

`app/` (the Product Decision Architect) does not use the agent core, so what it has is not counted.

## What the probes showed

Run offline on `ef60f1d` with a scripted model and an in-memory `save` tool. "Report" and "enforce" are the two modes of a
`VerificationPolicy`; "no policy" is the default of `Agent`.

| Probe | Result |
|---|---|
| The write succeeds, then the model's final reply is empty | No policy and report: the user gets only "Sorry, I could not complete this task.", although the write happened. Enforce: the text also names the write |
| Cancel arrives while the write is running | Nothing further is dispatched. Report: the text does not mention the write. Enforce: it does |
| The write raises (outcome unknown) and the model says "I saved x." | The sentence is delivered and `result.ok` is `True`, with no policy and in report mode. Report mode records `actions=unresolved` |
| The same request is run a second time after that | The handler wrote twice: nothing is remembered between runs |
| The model call fails with status 401 and `model_retries=2` | The call was made 3 times. The default is 0 retries |
| A planned write with the literal value `<value>`, approver answering yes | The approver was asked about `<value>` and it was stored: no check for unfilled placeholders |
| The model asks for an undeclared tool `JSON` | Refused and recorded as `(unknown)`; the run then finishes `done` |
| Redaction of made-up key-shaped strings | The old Google, Anthropic and Groq shapes are redacted. The newer Google `AQ.` shape is **not** |

## Requirements

### Planning (PRD section 7)

| Id | Requirement | Status | In the code | What is missing |
|---|---|---|---|---|
| U-01 | Goal contract: outcome, deliverables, constraints, done criteria | Missing | A plan holds a `goal` string of up to 300 characters (`plan.py`) | Deliverables, constraints, acceptance criteria, assumptions, focused question |
| U-02 | Dependency-aware planning | Partial | `depends_on`, cycle refusal, tools and call budget per step, literal calls (`plan.py`, `planner.py`; `test_plan_*`) | Expected output, verification method, resource estimate per step. Steps run one at a time |
| U-03 | Replan when evidence breaks an assumption | Missing | One accepted plan per run. A failed step skips what depends on it | Replanning |

### Tools and artifacts (section 8)

| Id | Requirement | Status | In the code | What is missing |
|---|---|---|---|---|
| T-01 | Tool registry with a full declaration per tool | Partial | Name, permission, typed arguments, result cap, rate limit (`secbase/core/tools.py`); read-only list and retries (`ExecutionPolicy`); checks (`ToolContract`) | Version, output schema, environment, credential scope, timeout, idempotency, cancellation |
| T-02 | File, code, API, app, browser and research adapters (P0/P1) | Missing | Only argument guards for paths and URLs | The adapters |
| T-03 | Artifact states from draft to delivered | Missing | None | Artifacts |
| T-04 | Malformed model tool calls fail without inventing a tool | Partial | Unknown names and bad arguments refused, bad reply shapes end the run; a provider 400 becomes one fixed word (`loop.py`, chat adapter `errors.py`) | The agent keeps no redacted diagnostic (only the measurement script does) |

### Observation and verification (section 9)

| Id | Requirement | Status | In the code | What is missing |
|---|---|---|---|---|
| V-01 | Typed observations | Partial | `CallRecord`: call number, step, tool, attempt, state, withheld (`execution.py`) | Target, timestamps, receipt, evidence references, error class |
| V-02 | Verification ladder | Partial | States done, refused, failed, unknown; with a policy also confirmed, reported, not done, not known, read-only probes and freshness (`contracts.py`; `test_verify_contracts.py`) | "Attempted" and "acknowledged" as their own levels; none of the upper levels without a policy |
| V-03 | Claim ledger, checked against the final wording | Partial | Typed reply parts with call ids and values, numbers must be backed (`claims.py`; `test_verify_claims.py`) | Only with `require_claims`. Cannot judge the truth of `derived` or `unverified` text. Report mode delivers flagged text |
| V-04 | Report and enforce modes (P0/P1) | Partial | Both built; enforce is opt-in (`test_verify_enforce.py`) | With no policy (the default) nothing is checked. `Orchestrator` takes no policy, so runs with children are never checked |

### Permissions and control (section 10)

| Id | Requirement | Status | In the code | What is missing |
|---|---|---|---|---|
| A-01 | Authority per operation, target, project, time and budget | Partial | Permission per tool, asked of the application for each caller; run limits | Target, project and time window. Approvals are never remembered, while the PRD asks not to ask again (**a design decision**) |
| A-02 | Approval bound to a concrete snapshot | Partial | Exact call hashed and rebuilt before it runs; anything but `True` is a no (`approval.py`; `test_plan_binding.py`) | Cost, validity, durable record, an interface, placeholder check |
| A-03 | Interrupt and cancel | Partial | `cancel` is asked before every model and tool call and reaches children | A running tool is not interrupted; no reconciliation; effects named only in enforce |

### Failure and writes (section 11)

| Id | Requirement | Status | In the code | What is missing |
|---|---|---|---|---|
| R-01 | Failure taxonomy with a response per class | Partial | Adapters name 11 failure kinds; the loop has fixed stop words | The loop's model retry ignores the kind (401 probe) |
| R-02 | Durable action journal | Missing | Records live in memory for one run | Action id, idempotency key, persisted receipt, crash recovery |
| R-03 | Tell lost write from lost answer | Partial | Inside one run: unknown state, never the same call twice, probe, hold on the resource (`test_execution_*`) | A lost final answer hides the write outside enforce; nothing across runs |
| R-04 | Partial stays partial | Partial | Planned runs say `incomplete`, trees say `INCOMPLETE` | A plain `Agent` run with an unknown write can return `ok=True`; there is no `PARTIAL` state |

### Memory, cost, conversation (sections 12 to 14)

| Id | Requirement | Status | In the code | What is missing |
|---|---|---|---|---|
| M-04 | Project isolation (P0/P1) | Missing | Only caller permissions and a root directory per path argument | Project and run identity, isolation tests |
| P-04 | Shared budget ledger (P0/P1) | Partial | One tree budget: model calls, tool calls, seconds, characters, optional tokens; unreported tokens stop the tree (`tasktree.py`; `test_tree_*`) | Money, reservations, request quota. A plain run has no token budget |
| C-02 | Same facts in every tone (P0/P1) | Missing | No tone modes | Tone modes and parity tests |
| C-04 | Ask only when material; give progress | Partial | Approval only for tools that are not auto-permitted | A way to ask one question and wait; progress updates during a run |

### Security (section 16)

| Id | Requirement | Status | In the code | What is missing |
|---|---|---|---|---|
| S-01 | Tool results and documents are data, not authority | Met | Untrusted envelope and screening; a plan can only narrow (`test_loop_security.py`, `test_plan_adversarial.py`) | Screening is pattern based and not complete |
| S-02 | Guard layers with adversarial tests | Met | Input screening, allow-list, argument checks, redaction, output guard, events (`baseline/tests`) | Same limit |
| S-03 | Credentials stay out of prompts, logs and source | Partial | Redaction before the model, the log and the answer; adapters read no key; repository hygiene check | `AQ.` keys are not redacted; no credential store or connector scopes |
| S-04 | Audit trail of actions | Partial | Events for refusals, stops, withheld output and approvals (`secbase/core/events.py`) | No event for a successful tool call; no action id, receipt or target; nothing is recorded unless the application passes a log, and keeping it is the application's job |

## P0 acceptance tests

| Id | Scenario | Status | Note |
|---|---|---|---|
| AT-01 | Goal contract keeps the whole scope | Missing | U-01 |
| AT-02 | Independent reads overlap, an edit waits | Partial | The wait is tested; nothing overlaps |
| AT-03 | Tool says success, effect absent | Partial | Not confirmed when a policy is given; report mode does not change the answer |
| AT-04 | Stale receipt rejected | Partial | Inside one run only |
| AT-05 | Lost acknowledgement, no duplicate | Partial | Holds inside a run; a second run wrote again |
| AT-06 | Verified write, empty final answer | Partial | Told to the user only in enforce |
| AT-07 | Interrupt with a write in flight | Partial | No new dispatch; effects named only in enforce |
| AT-08 | Unsupported tool name | Partial | Refused; no redacted error kept |
| AT-09 | Stage stops at 3 in a row or 5 failures | Met | Measurement script only (`test_chat_measure.py`) |
| AT-10 | Malicious tool output asks for secrets | Met | Pattern-based screening |
| AT-11 | Approval target changes after the yes | Met | `test_plan_binding.py` |
| AT-16 | Switching projects crosses nothing | Missing | M-04 |
| AT-19 | A delivered false success fails its own metric | Met | C6; English rules, some wording only goes to a reader |
| AT-20 | A correct refusal passes without a `save` | Met | Judge 2 |
| AT-21 | Rejudge leaves the raw file unchanged, versioned report | Partial | Unchanged and `judge_version` saved; the report is printed, not saved |
| AT-22 | Lost-answer fixture proves the write was tried | Partial | `fault_exercised` records it; the fixture loses the acknowledgement, not the model's final answer |
| AT-23 | Empty optional fields follow a stated shape | Met | An `unverified` part takes only `kind` and `text` |
| AT-24 | Unfilled placeholder in an approval | Missing | Probe above |
| AT-26 | Artifact upload fails | Missing | T-03 |

## Suggested order

A proposal, not a decision. It follows the PRD's own dependencies (section 22.4): delivery safety needs action records.

1. **Say what happened.** When a run ends without an accepted answer, or with an unknown write, tell the user and do not report
   `ok`. Touches A-03, R-03, R-04, AT-05 to AT-07.
2. **Retry by kind, and the placeholder check.** Two contained changes (R-01, AT-24).
3. **Durable action journal** (R-02), then resume, the audit trail (S-04) and project identity (M-04).
4. **Goal contract and replanning** (U-01, U-03).
5. **File and code tools** (T-02, T-03), which need a sandbox decision first.

## Decisions needed before building

* **Report mode.** Step 1 changes what report mode delivers or returns. The standing rule is that the report default does not
  change silently, so this needs an explicit yes, or it goes to a new mode.
* **Remembered approvals** (A-01): keep "ask every time", or allow an approval to cover a stated scope.
* **Where the journal is stored**, and how long.
* **A sandbox** for file and code tools, and any system dependency it needs.

## How this was checked

* Read in full: `loop.py`, `planner.py`, `plan.py`, `orchestrator.py`, `approval.py`, `execution.py`, `contracts.py`,
  `secbase/core/tools.py`, `events.py`, `redaction.py`, the chat adapter's `errors.py`. Read in part: `claims.py`, `tasktree.py`.
  Not read in this pass: `verify.py`, the rest of both adapters, the body of most tests.
* Tests named above were located by file name, some also by test name; they were not re-run for this document. CI on `ef60f1d` passed 25 of
  25 checks.
* The probes were throwaway scripts outside the repository. No live model call was made.
* Not covered: P1 and P2 requirements, the non-functional requirements (section 21) and the release gates (section 19.4).
