# Hermes agent: architecture

The target architecture of the universal agent, following the "Hermes Universal Agent — Master PRD", version 1.0 (25 December
2026, not stored in this repository), laid over the code on `main` at `ef60f1d`.

**Status: proposed. Nothing is built or approved by this document.** Every part is marked **Built**, **Partial** or
**Planned**. Where this text and the design of a built slice disagree about built behaviour, the slice design and the code win.

This is about the agent (`agent/`, `adapters/`, `baseline/`). The Product Decision Architect application has its own document,
[docs/ARCHITECTURE.md](../../docs/ARCHITECTURE.md). Requirement ids (U-01, R-02, ...) are the PRD's; how far each one is met is
in [PRD_P0_GAP_MAP.md](PRD_P0_GAP_MAP.md).

## 1. What the architecture has to guarantee

1. **The model asks, the server decides.** A model never runs a tool, widens a permission or declares its own work verified.
2. **Unknown is not success.** A partial, stale, inconclusive or unknown write never becomes a pass.
3. **What is approved is what runs.** An approval is bound to one concrete action; the payload is not changed silently.
4. **Every run is bounded**, and children share the bound.
5. **One core for every domain.** No project, product or provider is built into it.
6. **Existing behaviour does not change silently.** A new capability is off until the application turns it on.

## 2. System view

```mermaid
flowchart TB
    U["User"] --> IF["Interface adapter (planned)"]
    IF --> RC["Run controller: Agent, PlannedAgent, Orchestrator"]
    RC --> MA["Model adapters: Claude, Groq, Gemini"]
    RC --> TR["ToolRunner: allow-list, permission, arguments"]
    TR --> T["Tools: files, code, APIs, apps (planned)"]
    RC --> VF["Verifier and delivery policy"]
    RC -.-> ST["Stores: journal, project records, artifacts (planned)"]
    VF -.-> ST
```

### Packages and the dependency rule

| Package | Holds | May depend on | Status |
|---|---|---|---|
| `baseline/` (`secbase`) | Screening, redaction, tool allow-list, output guard, security events | Standard library | Built |
| `agent/` (`hermes_agent`) | The kernel: loop, plan, approval, budgets, verification, delegation, and the **ports** below | Standard library, `secbase` | Built, ports planned |
| `adapters/claude`, `adapters/chat` | A model provider behind the model contract | The kernel | Built |
| `agent/` (`hermes_store`) | Durable implementations of the ports; today the action journal in one file | The kernel | Started |
| Tool packages | File, code and application tools | The kernel | Planned |
| An interface package | Intake, progress, approval, delivery | The kernel | Planned |
| Domain modules | Workflows such as product decisions | The kernel | Planned (`app/` does not use the kernel today) |
| Evaluation (`agent/evals`, `chat_live`) | Measurement; decides nothing in production | All of the above | Built |

**The kernel can not reach the outside world.** A test (`test_purity.py`) refuses imports of files, processes, network and
`sqlite3` in it, `open` and `eval` calls, and provider or project names. That stays. Anything that stores or acts is therefore
a **port**: an interface the kernel defines, another package implements, and the application hands in. A port that is not handed
in leaves today's behaviour as it is.

## 3. Components

| Component (PRD 17.1) | Responsibility | Today | Status |
|---|---|---|---|
| Interface adapter | Intake, progress, approval screen, delivery. Authorises nothing by itself | A Python call; the approver is a callback | Planned |
| Run controller | Owns the lifecycle, limits, cancel | `loop.py`, `planner.py`, `orchestrator.py` | Partial: no checkpoint or resume |
| Planner | Goal contract and dependency graph; only proposes | `plan.py` | Partial: no goal contract, no replanning |
| Policy and budget engine | Authority and limits, before every dispatch | `ToolRunner`, `Limits`, `TreeBudget` | Partial: no project, target or money |
| Model adapters | Translate, classify errors, never retry | `adapters/*` | Built; routing planned |
| Tool adapters | Typed execution | None | Planned |
| Evidence store | Actions, receipts, references | Records in memory for one run | Planned |
| Verifier and delivery policy | Postconditions and final wording | `verify.py`, `claims.py`, `contracts.py` | Partial |
| Memory manager | Scoped, versioned project context | None | Planned |
| Delegation scheduler | Child tree on shared limits | `orchestrator.py`, `tasktree.py` | Built, without child verification |
| Evaluation harness | Offline, scripted and live measurement | `agent/evals`, `chat_live` | Built |

## 4. A run

### Today

```
task -> screen -> envelope -> model -> (tool call -> ToolRunner -> envelope -> model)* -> output guard -> answer
planned:  screen -> plan call -> validate -> steps in dependency order, approval where needed -> final call -> guard
```

The model is any callable `model(system, transcript, tools) -> Turn`. Tool results reach it only as untrusted data.

### Target states

`Stop` says why a run ended and stays as it is. A **run state** is added beside it, so that a run can be saved, shown and
resumed.

| State | Meaning | Today |
|---|---|---|
| `created`, `understanding` | Goal contract being filled | Task screening only |
| `planning` | Steps, budgets, acceptance criteria | `PlannedAgent` |
| `awaiting_approval` | One concrete action waits for a person | A blocking callback |
| `running` | Tools or children dispatched | Inside `run` |
| `verifying`, `recovering` | Postconditions, one bounded correction | Probes and, in `enforce`, correction |
| `paused`, `cancelling` | No new dispatch; a stable checkpoint | `cancel` only |
| `completed` | Every required criterion is verified | `done` does not promise this |
| `partial` | Something valid was done, a required part was not | `incomplete` for plans and trees only |
| `blocked`, `failed`, `cancelled` | Ended, with the reason and every effect | The other `Stop` words |

A terminal state is never rewritten. A resumed run is a new run that links to the checkpoint it came from.

## 5. One action with an effect

This path is the centre of the design. Steps marked (new) were added by Step 1A, and happen only when the application gives the
agent an action journal ([STEP1_WRITE_TRUTH_DESIGN.md](STEP1_WRITE_TRUTH_DESIGN.md) section 0A). Project identity is not built.

```mermaid
sequenceDiagram
    participant R as Run controller
    participant P as Policy and budget
    participant H as Approver
    participant J as Action journal
    participant T as Tool
    participant V as Verifier
    R->>P: permission, project (new), limits
    R->>V: precheck
    R->>H: the exact action, when approval is needed
    R->>J: intent, before the call (new)
    R->>T: dispatch
    T-->>R: result, refusal or silence
    R->>J: outcome or unknown (new)
    R->>V: validate, or probe an unknown outcome
    V-->>R: confirmed, reported, not done or not known
    R->>J: verification record (new)
```

Rules:

* **No intent record, no dispatch.** If the journal can not be written, the action is not made.
* **An intent without an outcome is unknown.** After a crash it is probed before anything like it is made again; without a
  probe the run stops and says so.
* **Repeats across runs.** An open action blocks the same action (caller, tool, canonical arguments; later also project) until
  it is read back or a person records what happened. A new approval does not skip this. A confirmed action does not block a run that starts after it: doing
  something twice on purpose is a new intent. Runs that overlap send it once.
* **Idempotency key** is passed on where the tool supports one. Exactly-once is not assumed anywhere.
* **The final text is built from the records** for every effect. What the model says about an action is not evidence.

## 6. Ports

Proposed shapes; names and fields are settled by the design of the increment that builds them.

`ActionJournal` is built (`journal.py`, with a `MemoryJournal`, and `hermes_store.FileJournal` on disk); the others are
proposals.

```python
class ActionJournal(Protocol):
    def open_run(self, run_id, *, kind="run", parent_run_id="", principal_id="") -> RunRecord: ...
    def close_run(self, run_id, *, stop, steps_ok=True, unrecorded=False) -> RunRecord: ...   # completion is derived
    def request(self, *, intent_key, run_id, principal_id, tool_name, operation, target, call_n=0) -> ActionRecord: ...
    def dispatch(self, action_id, *, approval_state="not_required") -> ActionRecord: ...   # raising stops the call
    def settle(self, action_id, state, *, error_class="", receipt="", readback="", evidence=(), approval_state="") -> ActionRecord: ...
    def claim(self, action_id, sentence) -> None: ...
    def open_actions(self, intent_key) -> tuple: ...                      # sent and not settled
    def entries(self, run_id) -> tuple: ...

class RecordStore(Protocol):
    def save(self, project_id: str, record: Record) -> int: ...           # returns the new version; history is kept
    def load(self, project_id: str, kind: str, key: str) -> Optional[Record]: ...

class ArtifactStore(Protocol):
    def put(self, project_id: str, name: str, data: bytes) -> ArtifactRef: ...
    def read_back(self, ref: ArtifactRef) -> bytes: ...                   # "persisted" is shown only after this

class ProgressSink(Protocol):
    def emit(self, event: ProgressEvent) -> None: ...                     # kinds, counts and server wording only
```

## 7. Records

| Record (PRD 17.2) | Today | To add |
|---|---|---|
| GoalContract | `Plan.goal` | Deliverables, constraints, acceptance criteria, assumptions, authority |
| Run | `RunResult`, `TreeResult` | Run id, project, state, plan version, provider, checkpoint |
| PlanStep | `plan.PlanStep` | Expected output, verification rule, side-effect class, estimate |
| Action | `CallRecord`, and `ActionRecord` when there is a journal | Approval reference, project |
| Observation | `CallRecord`, `TraceStep` | Timestamps, error class, evidence references |
| Verification | `verify.CheckRecord` | Verifier version, kept beyond the run |
| Approval | `ApprovalRequest` and its hash | Scope, validity, limits, the decision, kept |
| Artifact | None | All of it |
| Budget | `Limits`, `TreeBudget` | Money, reservations, unknown usage |
| MemoryItem | None | All of it |
| EvalRecord | Saved measurement runs | Fixture version |

Arguments, results and model text stay out of events and traces, as today. A store that keeps them needs a retention decision.

## 8. Verification and delivery

| Level (V-02) | How it is shown |
|---|---|
| Planned, attempted, acknowledged | States of an action record (`effects.WriteState`) |
| Observed | A read in this run that is still current |
| Verified | A write its contract or probe confirms: "Done and confirmed" |
| Unresolved | "Not known whether this happened", never upgraded by inference |

* **Report** (the default when a policy is given) records findings and delivers the reply as before. **Enforce** is opt-in and
  never delivers a reply that fails a check. With no policy nothing is checked.
* **With an action journal**, `enforce` composes the answer from the journal and sends none of the model's words, and `ok` is
  false unless every write is verified.
* **Open problem.** Without a journal, and in report mode, a false or missing statement about a write still reaches the user.
  The proposal is an explicit delivery option that puts the server's lines first; it is not built.

## 9. Models and providers

* **Built:** adapters for Claude, Groq and Gemini behind one `Turn` contract. They hold no key of their own, do not retry, and
  report a failure as a fixed kind.
* **Planned, retry by kind:** bounded retry for `timeout`, `connection`, `rate_limited`, `overloaded`, `server`; none for
  `auth`, `billing`, `invalid_request`, `bad_response`. The kernel reads the kind from the error and imports no adapter. Until an
  application opts in, retries behave as today.
* **Planned, routing:** a router that is itself a model callable. It switches only between model calls, never replays an effect,
  and sends a project's data only to providers the application allowed for that project. A provider's own reply state is not
  portable; the transcript without it is. Switching inside a run is untested.

## 10. Delegation

* **Built:** a child is the same loop with fewer, read-only tools. Defaults: depth 1, 6 runs, 3 children per run, one shared
  budget, children one after another. A tool that needs approval is refused at construction.
* **Planned (V4):** as designed in [SELF_VERIFICATION_DESIGN.md](SELF_VERIFICATION_DESIGN.md), section 7: a child runs under the
  same policy, its text is evidence that is only reported, and a tree is verified only when every started task is.
* **Later:** deeper recursion, parallel children and children with effects each need their own design.

## 11. Tools, files and code

* The `secbase` `Tool` stays as it is. A declaration beside it, like `ToolContract`, adds version, side-effect class, timeout,
  idempotency, cancellation and how the effect is verified (T-01).
* File tools come before code execution. A path argument is confined to a root, and the tool checks again when it acts.
* **No code or command execution without an approved sandbox design.** The kernel can not interrupt a running tool, so the
  executor must be able to kill it. Checks for files and code follow section 8 of the verification design.
* A test that the model wrote and passed is not verification.

## 12. Memory and projects

* Layers: working context (one run), project record, user preferences, execution journal, domain records.
* `project_id` is on every run, record, action and artifact, and every store call takes it. Reading another project needs an
  explicit grant (M-04).
* Every memory item has a source, time, version and status. A model's guess is never stored as the user's fact.
* The user can read, correct, delete and export. No embeddings and no vector store: retrieval-augmented generation is paused.

## 13. Security

| Boundary | Guard | Status |
|---|---|---|
| Task and tool results to the model | Screening, untrusted envelope, redaction | Built (pattern based) |
| Model to tools | Allow-list, server-side permission, strict arguments | Built |
| Person to action | Approval bound to one document | Built; placeholder check planned |
| Model to user | Output guard, claim checks | Built / Partial |
| Secrets | Redaction rules as data; keys never in prompts or logs | Partial: the newer Google key shape is not covered |
| Audit | Security events | Partial: successful calls are not recorded |
| Children | Can only narrow what the parent has | Built |

## 14. Budgets, failure and recovery

* Limits are checked before a model or tool call. Today: model calls, tool calls, seconds, characters, and tokens for a tree.
* Planned: reserve before dispatch and settle after; money with a dated price list; unreported usage counts as used.
* On cancel or an exhausted limit: nothing new is dispatched, what is in flight is recorded as unknown until it answers, and the
  user is told what was done, what was not and what is not known.

## 15. How each part is tested

* Every port gets an in-memory fake in `hermes_agent.testing` and a contract test that any implementation must pass.
* The journal gets crash tests between intent, dispatch and outcome.
* New guards and judge rules get negative tests. Live runs need their own approval, and offline results never stand in for them.

## 16. Build order

Each increment needs its own design and approval, and keeps the invariants of section 1.

| Step | Content | Requirements |
|---|---|---|
| 1 | Say what happened: effects and unknown writes told to the user | A-03, R-03, R-04 |
| 2 | Retry by kind; placeholder check in approval | R-01, A-02 |
| 3 | Resume and audit of effects (the journal port and a one-file disk store came with step 1A) | R-02, A-04, S-04 |
| 4 | Project identity and memory | M-01 to M-05 |
| 5 | Goal contract and replanning | U-01, U-03 |
| 6 | File tools and artifacts; then a sandbox and code execution | T-02, T-03 |
| 7 | Child verification (V4) | D-01, D-03 |
| 8 | Routing, money budgets, interface and tone | P-01 to P-05, C-01 to C-04 |

## 17. Open decisions

| Decision | Proposal | Needed before |
|---|---|---|
| Delivery option of section 8 for report mode | A new option, off by default | The next part of step 1 |
| Where records live (the journal is one JSON file in `hermes_store` today) | SQLite from the standard library, in the store package; no new dependency | Step 3 |
| What is kept, and for how long | No raw arguments or results until decided | Step 3 |
| Remembered approvals (A-01) | Keep "ask every time" until a scope format is designed | Step 3 |
| First interface | A command line | Before interface work |
| Sandbox for code | A separate design; may need system software, so needs approval | Step 6 |
