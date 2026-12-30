# Step 1: tell the user the truth about writes (design, revision 2)

**Status: Step 1A is built** (approved on 2026-12-25 with three decisions, section 0A). Sections 0 to 0.4 describe `main` at
`ef60f1d`, before it. Step 1 of [ARCHITECTURE.md](ARCHITECTURE.md) section 16 (requirements A-03, R-03, R-04, with the parts of
R-02, V-02 and P-04 they need). Where a later section differs from 0A, 0A is what the code does.

**Rule the step must guarantee, in `enforce`:** what the user is told about a write comes from the state in the action journal,
never from the model's text.

## 0A. Step 1A as built

Turned on by `VerificationPolicy(journal=...)`. **Without a journal nothing changes**, so `enforce` without one can still
deliver a false claim.

| Decision | Answer |
|---|---|
| A. When is the new behaviour on | Only when the application gives a journal; existing tests and adapters are untouched |
| B. A receipt with no read-back | `acknowledged_unverified`. A receipt is stored as evidence and verifies nothing |
| C. `target` and `user_visible_claim` in the journal | Kept: cleaned, redacted, at most 120 characters for the phrase |

| Topic | As built |
|---|---|
| Files | New: `journal.py`, `effects.py`, `composer.py`, `claim_words.py`, and the package `hermes_store` (`FileJournal`). Changed: `contracts.py` (`WritePolicy`, `ReplyClass`), `loop.py`, `plan.py`, `planner.py`, `orchestrator.py`, `tasktree.py`, `verify.py`, `types.py`, `__init__.py` |
| `verified` | Only after the contract's `probe` passed, or `MemoryJournal.reconcile` by a person. The journal refuses it without a passed read-back **and** the record of it in `evidence`, or a person's finding. Application code that holds the journal is trusted: it can write that record itself |
| A read-back that does not find the effect | `failed` with `absence_is_final`, else `reconciliation_required` |
| Repeat of an open intent | The old entry goes to `reconciliation_required` and is read back once; nothing is sent. No approval skips this |
| A call still `dispatched` elsewhere | Left alone; the new request is blocked |
| Two runs that want the same thing at once | It is sent once. `dispatch` refuses while the other is open, and, when the other was confirmed after this run started (a task counts from its parent run), nothing is sent: the write is read back and the entry is `refused` as `in_place` or `not_repeated`. A run that starts after the confirmation means it anew. Two runs with two different request ids are two requests: a confirmation under one does not stop the other, except where the other met it open (below) |
| Holds in the same run | For unknown, partial and to-be-reconciled writes. An accepted write holds nothing but its own intent |
| `ok` | False unless every write is verified, or there is none, in both modes |
| Asked again for a verified write | Not sent again **within one run**, when another run confirmed it while this one was going on, or **under the same request id**. A later run without that id sends it again. Where it is not sent, it is read back first. Found, and this run sent it: `already_done` (counts as verified). Found, and this run did not send it: `in_place` (`unconfirmed`). Not found, or it can not be read (no probe, no budget): `not_repeated` (`failed`). So after A, B, A again, the third is `not_repeated`. A write a run saw in place, and did not send, is not sent under that run or request id afterwards either |
| A plan step that can only write | Ends `not_written` when no write was asked for, and the run is `failed`, also when the step was skipped or never reached. A step that may also read, and a run without a plan, say nothing about what had to be written |
| `report` with a journal | A run that asked or needed to write gets the composed answer, the same as `enforce`. A run with no write gets the model's reply without the sentences `claim_words` reads as "done", followed by "Nothing was changed, saved or sent in this run."; a reply that claims nothing is delivered as it is |
| `enforce` with a journal | The answer is composed; no correction call is made; the reply only chooses which reads to quote |
| A refusal later followed by a verified write of the same intent | Left out of the answer and of completion (a check that asks for a read first is no failure). A refusal **after** the verified write stays and counts |
| Restart | `hermes_store.FileJournal(path)` keeps the journal on disk (below); loading turns `dispatched` into `unknown_write` and a run still `running` into `interrupted` |
| Entry field `retry_count` | Earlier entries of the same intent. The loop never repeats a write |
| Plan steps | A step with a write that is not verified is `not_confirmed` or `call_failed`, so nothing that depends on it runs |

### The journal on disk

One JSON file holds the whole journal, with a checksum. Every change is written to a temporary file in the same folder, flushed,
fsynced and renamed over the old one **before the change counts**; a change that can not be stored does not happen, so the write is
not sent. The file is version 3, version 4 from the first release on (below), and version 5 once it holds a request's write
list ("What the journal holds"). Versions 1 and 2, written when a request id was held under a user, are refused. One process
holds a journal at a time, by an operating system lock that ends with the process. It is in its own package because the kernel
may not touch files.

**A damaged file** (cut, edited, not a journal, an entry `verified` with nothing that verifies it) raises `JournalCorrupt`, is
left byte for byte as it was, and the journal does not open. Nothing recovers it on its own: an empty journal would forget which
writes are open and let them be sent again. A person inspects it, restores it, or moves it away knowing that.

### What the journal holds

**An entry keeps no argument, result or model text as such.** It holds hashes, states, reasons and ids. Its `target` is what the
application's `describe` says of the call, or else the tool's name, cleaned and redacted, and `user_visible_claim` is the
server's sentence about the entry (decision C). A `describe` that names an argument puts it there.

**A request's write list does hold the arguments.** A planned run with `VerificationPolicy(requests=RequestPolicy(...))` puts
the whole list on record before anyone is asked and before anything is sent, so that `PlannedAgent.resume` needs only the
journal. Of each write it keeps the `child_write_key` (the plan step's id), the tool, its action word, permission and mode, the
names its `resources` gives, its arguments as canonical JSON, what it waits for, and its fingerprint.

- The arguments are plain text, as first asked: not normalised and not redacted. Neither are the `resources` names. Nothing is
  encrypted, so whoever can read the file can read them.
- A plan in which secbase's rules find a secret is refused (`secret_in_plan`) before anything is on record. What the rules do not
  recognise is written as it is.
- A write that is later denied, refused or never sent is on the list all the same.
- No call removes a list, and a release does not either. How long it is kept is not decided, and
  [ARCHITECTURE.md](ARCHITECTURE.md) asks for a retention decision of a store that keeps arguments.
- Without `RequestPolicy` no list is written.

### Runs

A `RunRecord` is a run, apart from the actions: `run_id`, `parent_run_id`, kind (`run`, `orchestration`, `task`), `status`
(`running`, `ended`, `interrupted`), why it stopped, and `completion`. A run has no write state, and `close_run` takes no
completion: the journal works it out from the actions of the run and of the runs under it. A run that can not be recorded sends no
write.

`Orchestrator(..., verification=...)` needs a journal. The orchestrated run is the parent record, each task a run under its
parent. Only the root can write (child tools only read), so actions hang under the root's run; reads and `delegate_task` are not
actions. The root's answer is composed as for any run and a child's words are never part of it. `TreeResult.completion` is the
worse of the journal's and the root's, and `ok` is false unless it is `completed` or `no_write`. The orchestrator opens and closes
runs; it settles no action.

### Intent identity and the request id

**Intent key** = hash of: the key version (`intent/2`), the caller, the tool, its action word, the target (what the contract's
`resources` names), the canonical arguments with the kind of each, and the directories the tool's `path` arguments are under. It
is application-level duplicate detection and nothing more.

The **caller** is the principal's `id` and the tenant it names, and nothing else about it: another session, role or order of
fields is the same caller. A principal is an object or a mapping; a string or a number is its own id. The tenant is `tenant_id`,
`org_id`, and the field secbase's `auth.tenant_key` names, read from the `Guard` that made the runner. An application that builds
its runner another way names that field in `VerificationPolicy(tenant_key=...)`; a policy and a guard that differ are refused.
The same user id in two tenants is two callers, for the intent key. Who a request id belongs to is told another way (the
section of that name, below). An entry stores the id alone, cut at 64 characters, and a hash of the whole of it.

**A caller who can not be told apart writes nothing.** That is a principal with no readable `id` (none, blank, a truth value, a
container, a thing with no text of its own), or with a tenant named and not readable. With a `request_id` the run is refused
before it starts (`ValueError`). Without one it reads and sends no write, and `INTERNAL_ERROR` with `stage="agent_identity"`
is logged. A `Guard`'s own `principal_id` function is not used for this: the principal needs an `id`.

| Canonical argument | Rule |
|---|---|
| `path` | Its name under the tool's root, so `a.txt` and `./a.txt` are one |
| `float` | `5` and `5.0` are one; a whole number too large to be the same as a float stays as it is |
| An optional argument left out | Filled with the handler's own default, so leaving it out and writing that value are one, and a changed default is another write. A `path` or `url` default is kept apart from a written one |
| Everything else | As it is. A space, a capital or another Unicode form is another write |
| Arguments that do not fit the tool | No canonical form: journaled as asked, and refused |

The handler and the approver are given the same arguments as before; only the key is normalised. `resources` must be a pure
function of the arguments: where it is declared and can not tell, nothing is sent, with or without a request id. A write whose
`resources` raised used to be sent.

**`request_id`** (`run(..., request_id=...)` of `Agent`, `PlannedAgent` and `Orchestrator`) names one thing the user asked
for. The application gives the same id to every retry of it, and another id to do it again on purpose. It needs a journal
(`ValueError` without one), is 1 to 128 of `A-Z a-z 0-9 . _ : -`, is never shown to the model, and is stored only as two
hashes, of the id and of the tenant.

The table is about the holder of the id, the user who asked first. What another user of the same tenant is told is under
"Who a request id belongs to", below.

| The same request id asks again, and the earlier send is | What happens |
|---|---|
| `verified` | Not sent. Read back first: found, `already_done` (the run can be `completed`); not found, `not_repeated` (`failed`). Where the tool has no read-back, a person's finding is reused |
| `unknown_write`, `acknowledged_unverified`, `partially_completed`, `reconciliation_required`, `dispatched` (a crash after the send) | Not sent, and the retry settles nothing: `reconciliation_required`. A person settles it (`reconcile`) |
| `failed` | Not sent: `not_repeated`. To try again, use a new request id |
| None under this id: it was refused `reconciliation_required` because the same write was open under another | While that one is open, `reconciliation_required`. Confirmed made, by a read-back or a person: not sent by this id, ever; read back, it is `in_place` (`unconfirmed`), else `not_repeated` (`failed`). Confirmed not made: sent, once it is approved where it needs approval, unless another request has sent the same write and had it confirmed by then (then not sent by this id). A new request id asks for it anew |
| Not sent, because a read-back showed it made (`in_place`) or it was not to be made again (`not_repeated`) | Not sent, now or later under this id. Read back again: found, `in_place` (`unconfirmed`); else `not_repeated` (`failed`). A new request id sends it |
| Never sent (refused, cancelled), one of the first run's writes, and no run is on it | Sent, once it is approved where it needs approval. Not while another write of the request, sent by another run, has not said how it ended (`dispatched`, `unknown_write`, `partially_completed`, `reconciliation_required`): then nobody is asked, and the word is `request_unsettled` |
| Anything, but the retry asks for another tool, action, target or arguments | `request_conflict`: no person is asked, nothing is sent, and the run is `failed`; `unknown` beside a write that was sent and is not settled, which the answer then calls `reconciliation_required`. That is the reason on record whatever else would also have turned it down. A request id is what the **first run that asked for a write** under it asked for, so one run may ask for several writes, and a later run can not add to them |
| Sent and not verified, and no entry of the retry speaks of it | The run takes it into its completion and its answer; it is not `completed` or `no_write`. It reads as the write stands: `unknown`, `unconfirmed` for `acknowledged_unverified`, `partial` for `partially_completed` |
| Never sent, and the retry does not ask for it: **any write under the id, whichever run asked**, a conflict included | The run takes it in as not carried out; it is not `completed` or `no_write`. While the run that asked for it is still going and may yet send it: `unknown`, except that a run refused as a conflict says nothing of a write another run is still awaiting approval for |

**The first run answers for what it asked for itself.** A write that only another run asked for is not taken into its own
completion: otherwise its result would depend on whether the other run came before or after it ended. Every run after that
takes the write in.

**`no_write`** is a run in which no write was asked for and none is left over from the request: nothing turned down, not
carried out, unsettled or still being sent. It is not success by itself: `ok` also needs a run that finished.

The idempotency key a handler is given (`current_action()`) is the same for every entry of one request and intent.

**Reserved before a person is asked.** Under a request id, a planned write that needs approval is put on record before the
approver is called (`journal.reserve`): state `requested`, `approval_state` `pending_approval`. From then on the id is held for
it, however that run ends. The journal decides whether the id is free, under its lock, in the same step as the record.

**Who is asked.** `reserve` answers `pending_approval` only to the holder of the id, for a write that was never sent, that
no other run is on, and beside which no other run's write of the request is unsettled. Every other answer is `not_asked`, with the word the write is refused with in `error_class`. So nobody
is asked about a write the request has sent, or one another run of it is having approved or is about to send; a write that
was never sent can be asked about again. A `not_asked` entry is never sent: `dispatch` refuses it, and the loop would not
call the tool if a journal of the application's let it by. `dispatch` also refuses a user who does not hold the id, so a
write that needs no approval is held to the same rule. And while one run has a write put to a person, or approved and not yet
sent, `dispatch` refuses that write to every other run of the request, the holder's own run that needs no approval included:
the answer may yet be no.

| The same write A, which is | The holder asks again | Another user of the tenant asks |
|---|---|---|
| Awaiting approval, or about to be sent, its run going | Not asked, not sent: `unknown` | The same |
| Sent | Not asked, not sent: as in the retry table | The same |
| Never sent (denied, stale, no approver, cancelled, out of time, refused, crashed), no run on it | Asked; sent on a yes, unless another write of the request is unsettled (`request_unsettled`) | Not asked: `request_conflict`, `failed` |

The entry a turned-away run leaves beside a write that is on its way (`not_asked`, never sent) is no write of its own: it
keeps no id from being released, and is left out of later runs where the write it stood beside is on record.

Below, A is the first run's write and B is another intent under the same request id.

| A is | B: approver asked | B: sent | B's run |
|---|---|---|---|
| Killed while its reservation was being written: A was asked nothing and sent nothing | Yes | Yes, if approved | As the first run of the id |
| Awaiting approval | No | No | `failed`, and its answer says nothing of A |
| Approved and not yet sent, while its run is going | No | No | `unknown`: A is about to be sent |
| Denied, stale, without an approver, cancelled, out of time, or cut off by a crash | No | No | `failed` |
| `verified` or `failed` | No | No | `failed` |
| Sent and not settled: `dispatched`, `unknown_write`, `acknowledged_unverified`, `partially_completed`, `reconciliation_required` | No | No | `unknown`. A is shown as `reconciliation_required`; its saved state is unchanged |

**Nothing releases a reservation by itself**: not a denial, a cancel, a timeout, a restart, or `reconcile`, which is only for a
write that was sent. The application releases one, as below.

**Releasing a request id.** Only the application can, through the agent; no tool and no model reply reaches it. It is off until
`VerificationPolicy` names a permission.

    agent.reservation(actor, principal, request_id)                       generation, entries, releasable, why
    agent.release_request(actor, principal, request_id, generation=, reason=)
    agent.confirm_not_sent(actor, principal, request_id, action_id)       after a crash

The order is: the application cancels or stops the run, the run ends and is closed, then the id is released. A release cancels
nothing, and is refused while any run of the request is open, an orchestrated one until its whole tree is closed.

| Refused with | When | The way on |
|---|---|---|
| `dispatched` | a write under the id was ever marked as sent: in flight, unknown, partial, `verified`, `failed`, reconciled to `failed`, or turned down by the runner after the mark | a new request id |
| `effect_may_exist` | never sent, and it may be there all the same: `reconciliation_required`, `in_place`, `already_done`, `not_repeated`, `unknown_outcome`; or noted against another request's open write (below the table) | a new request id |
| `run_still_running` | a run of the request is open | stop it and let it end |
| `reconciliation_required_first` | a run was cut off by a crash, or left a write `requested` | an operator looks, then `confirm_not_sent` (not for a noted write, below the table) |
| `other_write_open` | a write under the id was in hand when another request sent it, and nothing says yet what came of that send (below the table) | have the other send settled, by a read-back or `reconcile`, then look again. A new request id is no way round it: first asked for after the other is confirmed made, it sends the write again |
| `nothing_held` | nothing holds the id | none needed |
| `unknown_generation` | the number is ahead of the releases on record | look again |
| `bad_request` | no usable id, reason or number | correct the call |
| `not_authorized` | the actor has no permission, the two are not of one same tenant, one of them can not be told apart, or a user's own permission is used on a request another user was first to write under | |

**A write that met another request's open send** is noted on its entry. Noted `beside` (asked for while the other was open), or
noted `in_hand` and still `requested` (a run had it when the other was sent and never said what came of it), it keeps the id:
release and `confirm_not_sent` are refused `effect_may_exist`, **also after the other write is confirmed not made**. The work
is not stuck: in the cases probed (request mode), a `resume` or a retry under the same id then sent the write once, after approval.

Noted `in_hand` and given up (turned down, cancelled, or refused for a reason of its own), **the id is not released while the
other send is open**: `other_write_open`. A released id asks anew, and would send the write again should the other turn out
made. Once that is known: confirmed made, `effect_may_exist`; confirmed not made, or read back by the run that sent it, the id
can be released. `release` alone asks this: a release already on record is read back as it was written.

One write under the id that is refused refuses the whole release. `release_permission` lets a caller release a request they
were the first to write under. `operator_permission` lets an operator record a finding, and release a request of anyone in the
operator's own tenant.

**Both are of one tenant**, told as for a run (below), for the caller's own request too. A missing tenant matches nobody, two
missing ones included, and every tenant either names is the same one. **An application without tenants releases only once it
declares its one tenant** (`single_tenant`).

**Every refusal is on the security log**, the agent's `log` or else the runner's. Who may not is `AUTHZ_DENIED`; a release the
journal does not do is `RELEASE_REFUSED`. Each carries the actor's id, the call (`op`), the owner's id and `why`: `permission`,
`tenant_missing`, `tenant_mismatch`, `identity`, `not_the_holder`, or the word in the table above. The actor is told only the
table's word. A release that is done is on the journal's record, not on the log.
`confirm_not_sent` records that a person says a write was not sent, turns a `requested` one into `cancelled`, and releases
nothing.

**What a release does.** In one write it adds a `ReleaseRecord`: `reservation_released`, the request id and key, the
generation, the old intent hashes, each entry's action id, state and approval state, the reason, who and when. No entry and no
run is changed. The named entries no longer hold the id: the conflict check and later runs' completion pass over them. Records
are only added; no call changes or removes one. A named entry keeps its state and approval state afterwards: `settle` refuses
it. Its sentence to the person can still be rewritten (`claim`). One that a turned-away second run left stays
`reconciliation_required`, so read it together with `releases()`. The reason is one of `user_cancelled`, `approval_denied`,
`approval_expired`, `not_sent_confirmed`; it is the caller's account, and the states in the record are the journal's.

**Asked twice, and races.** `generation` is how often the id had been released when the caller looked. Asked again with the
same number, the first record is given back and whatever was reserved since is left alone. Reserving, dispatching and releasing
take the journal's one lock. A dispatch can only come from an open run, so a release never overlaps one: the dispatch is first
and the release is refused, or the run has ended and there is none to come.

**Limits of a release.**

- A run that waits for its approver is open until the approver returns: cancelling it takes effect then, not before.
- A run ended by an exception the loop does not catch is never closed. Release is refused until a restart, and then needs a
  finding.
- Without `RequestPolicy`, a run whose end can not be saved stays `running` in this process: release is refused
  `run_still_running` until a restart. Request mode does not have this.
- Afterwards a released write is on record only: a run that writes nothing under the id can be `no_write`.
- There is no approval expiry. `approval_expired` is the caller's word for a run that ran out of time or was given up.
- "Never changed" is what the journal's calls guarantee. Whoever can write the file can rewrite it: the checksum is no
  signature.
- `on_write` is told of entries, not of releases.
- **A file with a release is version 4 (5 where it also holds a write list), and a build without releases does not open it.**
  Going back to one after the first release takes a person deciding what to do with the file.

The path of a planned write:

    PlannedAgent._run_fixed
      checks, bound paths
      _reserve -> journal.reserve          pending_approval, or not_asked
        not_asked:         the approver is not called
        pending_approval:  _approved -> journal.answered     approved | denied | stale | no_approver
      _call_tool -> _before_write -> journal.dispatch (the id and its holder are checked again) -> the handler
    end of run
      _journal_unsent (settles what was reserved and not sent) -> journal.carried -> journal.close_run

**What this does not do.**

- **Provider-level deduplication is not solved.** A service may act twice on one delivery, ignore the key, or forget it. Whether
  the handler passes the key on is the handler's.
- **Across two request ids a second send is held back only where one met the other's open write and that meeting was saved.**
  This is not an exactly-once promise. The one that met it
  never sends the write once the open one is confirmed made, however its own run ended: refused `reconciliation_required`,
  turned down, halted, cancelled, a save that failed, or a dead process. Nor is its id released to send it (above). Met it
  means asked for while it was open (noted on the entry, `beside`, by the save that first records it), or refused because it
  was open. An entry a running run already had when the other was sent is noted `in_hand`, by the save that records the send.
  That one is held, except where the run that
  sent got an answer and read it back itself; even then it is held where nothing says why the entry was not sent.
  The mark is written in the same save as the confirmation, so no later save has to succeed. A request noted `beside` is not
  released, also where the other write is confirmed not made. Confirmed not made, the write may be sent. Not held, each being
  another request: a write asked for without a request id, one first asked for after the confirmation, and one waiting while
  the other was sent and read back in one go.
- **Where the meeting is not on record, the write can be sent twice.**
  - No ask made while the other write was open could be saved, also where an older entry of the request is on record from
    before the other was sent. Nothing says it was asked for then, so its later retry sends again.
  - The id was released before `other_write_open` existed, while the other send was open. That release stays on record, and a
    later run under the id asks anew.
  - The journal was written by the earlier build (`13bea95`), which made no `beside` or `in_hand` notes: a write turned down
    beside an open one is sent again (one refused `reconciliation_required` is still held). Going back to that build loses
    the hold in the same way.
- **Nothing is exactly-once, and without a request id a retry is not safe.** What is still held back: a write of the same tool,
  target and arguments while the earlier one is not settled. It is not sent, and reads `reconciliation_required`, or `in_place`
  (`unconfirmed`) when the read-back finds it, never `verified`. What is not held back: a retry worded differently, which is
  another write; the same write once the earlier one is `verified` or `failed`; and an unsettled one that the read-back does
  not find, where the tool declares that absence final: it counts as `failed` and is sent again. An application that retries
  passes a `request_id`.
- **The application names the same user and tenant on every run.** With a request id, a principal that leaves its tenant out
  is turned down. Without one, it is another caller, and the second sends again.
- The handler's own result is not kept. A retry is told only that the write is already done, so a later step that needed
  something the handler returned (a new id) does not get it.
- A retry whose model words the arguments differently is stopped as a conflict, not recognised as the same write.
- **A conflict stays with the id until a release, and for good once anything under the id was sent.** Until then every later
  run under it is `failed` or worse, one that asks only for what is already done included. A new id is the way on, and it has
  to carry only what is still to be done: it knows nothing of what the old one sent.
- A malformed attempt counts as one of the request's writes, and holds the id. If the model sent arguments that did not fit and
  then corrected them, that run is `failed` and so is every later one under that id, although the corrected write is done. The
  runner turns such a call down after the journal has marked it dispatched, so no release frees the id.
- The journal knows only what a run asked for. A first run that stopped before asking for a write, or that only read, left no
  trace and holds nothing: a retry that does not ask for a write can be `completed` or `no_write`, and one that asks for a write
  is treated as the first to ask, so it is sent.
- Without a request id, a tenant under a name that is neither `tenant_id` nor `org_id`, that the runner's guard does not name
  and the policy does not either, is not read: two such tenants with one user id are one caller. With a request id the tenant
  field is named or the one tenant declared.
- Only the roots of `path` arguments are known. A tool that picks its workspace in its own code, or through a `str` argument,
  has to name it in `resources`. A root reached through a link is the directory it resolves to, so moving the link is another
  root, and an open write under the old one does not stop it.
- A default is seen when it is a `str`, `int`, `float` or `bool` in the handler's signature. One set inside the body is not.
- The reservation is made when a run reaches its write, not when it starts. A run that is still planning, or at an earlier step,
  has nothing on record: a retry that asks for another write then is the first to ask, and is sent. The earlier run's write is
  then the conflict.
- A reservation lasts as long as the journal does: `MemoryJournal` loses it with the process. `FileJournal` stores it before the
  approver is called. If it can not be written, nobody is asked and nothing is sent; a journal that can not be written at
  all remembers nothing of it either. A process killed while the reservation is being written leaves none, and the next run
  under the id is the first to ask.
- A person who turned a write down and then wants a different one needs the application to release the id, or a new one.
- It holds for one journal. Another journal, a lost file or a second host knows nothing of it. A journal file written before
  `request_key` existed is refused.
- A run without the id still reads back an open write and, where `absence_is_final` shows it did not happen, sends it.
- A retry reads back at most `max_probes` writes (4 when not set); one that can not be read is `not_repeated`.
- What another request, or a run without a request id, sent or left open is looked at after the approver's answer: a person
  may be asked about a write that is then not sent.
- While an approver does not return, every other run of that write is `unknown`. So is it after a run that ended on an
  exception the loop does not catch, until the journal is opened again.

### Who a request id belongs to

A request id is held under a **tenant**, not under a user: the journal's key is a hash of the id and a hash of the tenant. No
user, session, role or order of fields is in it. What is asked for is compared apart from it: the tool, its action, the
target and the canonical arguments, without the caller.

| The application | The caller names | The tenant of the request id |
|---|---|---|
| Names a tenant field (`VerificationPolicy(tenant_key=...)`, or the guard's `auth.tenant_key`) | that field | its value |
| Names a tenant field | no value for it, whatever else it names | none: `tenant_identity_required` |
| Declares one tenant (`single_tenant="..."`) | no tenant, or the declared value | the declared one |
| Declares one tenant | any other value, under any tenant field | none: `tenant_identity_conflict` |
| Neither | anything | the run raises `ValueError` |

Where a field is named and no single tenant is declared, only that field is the tenant: not `tenant_id` or `org_id` in its
place, and never the user's id.

An id is held from the first write asked for under it until a release. A run that asks for no write leaves it free.

| A held id is asked for again by | What happens |
|---|---|
| the holder, the same write | As in the retry table above: `already_done`, `reconciliation_required`, `not_repeated`, or, for a write never sent, sent once it is approved. A new session, role or order of fields changes nothing |
| another user of the tenant, the same write | What became of it: `already_done`, `reconciliation_required`, `not_repeated`; `request_conflict` for a write never sent. No person is asked and nothing is sent |
| anyone of the tenant, another write | `request_conflict` |
| another tenant | `tenant_identity_conflict`. No model, person or tool is asked, nothing is sent, and nothing of the other tenant's request is shown |
| a caller whose tenant can not be told | `tenant_identity_required`, the same way |

A run turned down before it starts ends `input_refused` with the word as its detail, is not `ok`, and `AUTHZ_DENIED` is
logged with `reason="request"`. Two tenants that start on one free id at once both begin: the id goes to the one that asks
for a write first. The other's write is turned down before anyone is asked to approve it, logged the same way, and its run is
not `ok`.

**Users of one tenant share its ids, and the first user to write under one holds it.** The reservation stays the tenant's and
the id's; the holder is that entry's `owner_key`, a hash of the whole user id. Only the holder is asked to approve a write
under the id, sends one, or releases it with `release_permission`; an operator of the tenant releases any. After a release
whoever writes next is the holder.

Another user with the same id and the same write is told what became of it, also when the two runs overlap: it is sent once,
and while the send is going or unsettled the other reads `reconciliation_required`. Of a write of the holder's that they did
not ask for, they are told one of two lines and nothing else, no tool, target, receipt or entry:

| The holder's writes under the id | What another user's run is told of them | Its completion |
|---|---|---|
| Something is sent and not settled, or on its way | "an earlier action under this request id is not settled" | `unknown` |
| Something failed or was never sent | "this request id can not be used by this caller" | `failed` |
| All verified | nothing | as for what it asked itself |

Their own run changes nothing on the holder's record but what a retry of the same unsettled write always did: it is left
`reconciliation_required`.

**Limits.**

- **A request id is unique across all tenants of a journal.** A tenant that takes an id first turns every other away, so the
  application makes ids nobody can guess, for example a new UUID for each thing asked. A caller turned down this way learns
  that another tenant holds the id.
- A declaration is trusted. An application that declares one tenant, and in fact has several whose principals name none, has
  made them one.
- A run without a request id is as before: nothing here stops a retry that has lost its id from sending again.
- A custom journal stores `payload_key` and `owner_key`, answers `held_by_another_tenant`, takes `holder` in `release`, and
  raises `TenantConflict` from `request` and `reserve` under the lock it writes under. It also answers `reserve` and refuses
  in `dispatch` as above; where it does not, only the rule that a `not_asked` entry is not sent is held for it. A policy
  refuses a journal that lacks the method; what the method does is not checked.
- The holder is a user id. Two people an application gives one user id are one holder.

### Several writes under one request id (request mode, added after Step 1A)

Off unless `VerificationPolicy(requests=RequestPolicy(mode=...))`. It needs a journal that outlasts the process
(`FileJournal`) and a `PlannedAgent`, and a plan that writes needs a `request_id` (`request_id_required`). The sections above
describe a request id without it. What differs in request mode is here.

**The list.** Every write is a `fixed_call` step; a plan that leaves one to a tool step is not accepted (`undeclared_write`).
The whole ordered list goes on record, with an entry for each write not yet sent, before anybody is asked and before anything is
sent. `on_declared`, where given, is handed a copy; if it raises, nothing is asked or sent (`not_saved`).

**A list that could not be saved.** Nothing is asked or sent and the run ends with the detail `journal`. The id is not spent:
`reservation()` says `not_declared` and that it can be released, `resume` says `not_declared`, and the same id can declare the
list again. Until it does, the id takes no other write. Nothing of the first list is kept: the next list that is saved is the one
that counts, also where it differs. Once a list is on record, it is the list that says which writes the id is for, not what a
first run managed to note down.

| `mode` | Who is asked, and when | When a write is not accepted |
|---|---|---|
| `best_effort` (the default) | The approver, for each write that needs it, just before it is sent | It and what waits for it stop; the others go on in that run, one whose outcome is unknown notwithstanding |
| `approve_all_first` | `plan_approver`, once in a run, for the writes still to be sent that can go in it. One that can not go is not asked about and not sent: it reads its own word (`dependency_open`, `precheck`, `not_authorised`, …), `held` names it, and the others go on. A write goes only once each write it waits for is `verified`, and its precheck is asked when it has nothing left to wait for | After a write that was tried and not accepted, none of those still to go is sent by this run (`request_halted`). A later run asks again for what is left and can go, and says which were accepted and which failed |
| `atomic` | As `best_effort` | It takes one write, of a tool whose `WritePolicy` says `transactional`, else `atomic_unsupported`. A partial one is left to a person |

Nothing is rolled back in any mode, and `transactional` is the application's word.

**Two open exceptions in `approve_all_first`.** A write that is open under another request id is still put to the person, and
then refused `reconciliation_required`. And a write that was put to the person and then does not go, because it is refused or
because what it waits for is not confirmed or fails, halts the rest of that run (`request_halted`), writes that do not depend on it
included. What was halted is left for a later run.

**One run at a time** holds a request. Another gets `request_busy`; a user who does not hold the request gets
`request_conflict`. The hold is in memory and ends with the run, also where the end of the run can not be saved: the run then
counts as interrupted, and the next save that works writes that down.

**Asked again, a listed write whose earlier send is** as follows.

| Earlier send | What happens |
|---|---|
| `verified` | Not sent, and not read back again: it is reported done from the record |
| `acknowledged_unverified` | Not sent. Where its tool has a probe it is read back once: found, it is `verified` and what waits for it can go. Otherwise nothing changes: it counts as accepted, and a write that waits for it does not go (`dependency_open`) |
| `failed` | Not sent under this id |
| None, but a run saw it in place or was not to make it again (`in_place`, `not_repeated`) | Not sent under this id. Read back where there is room: found, `in_place` (`unconfirmed`); else `not_repeated` (`failed`). A write that waits for it does not go (`dependency_open`) |
| `dispatched`, `unknown_write`, `partially_completed`, `reconciliation_required` | Read back once, never sent. Confirmed, it is `verified`. Otherwise no other write of the list goes (`request_unsettled`) until a person settles it (`reconcile`) |
| Never sent | Sent once what it waits for is `verified`, and once approved where it needs approval. A yes does not carry over from one run to another |

**A changed list** sends nothing and asks nobody, and the list on record stays as it was.

| What differs | Word |
|---|---|
| Another tool, target or argument under a key, the same write under a new key, or a write the list does not have | `request_conflict` |
| The same writes in another order, dependency or mode, or a write left out | `plan_changed` |
| A step that is no write, which a write waits for, added, left out or changed: its id, kind, tools, literal call or the writes behind it, not its title or `max_calls` | `plan_changed` |
| `resume` from the journal alone, where the tool or its contract now reads a stored write as another one | `plan_changed` |
| The id was used before without a list | `request_conflict` |
| A run without `RequestPolicy` tries to write under a declared id | `plan_changed` |

Two spellings of one call (`a.txt` and `./a.txt`) are one write, not a change.

**Read-backs.** `VerificationPolicy.max_probes` is the most probe calls one run makes. A number (1 to 32) is the limit as it
is. Not set (`None`), it is 4, and in request mode it is worked out from the list (`read_back_budget`): one for each write
whose tool has a probe and that is either unconfirmed, or not sent with nothing in its way (every write it waits for is
`verified`, or one this run can confirm). One seen in place and never sent counts as unconfirmed. Never fewer than 4, never more than 32; a list has at most 20 writes. A read-back is
also a tool call, so `max_tool_calls` bounds it too.

- A listed write whose tool has a probe is sent only with room to read it back: a probe left, and two tool calls. Without
  that the run stops (`budget`, detail `probes` or `tool_calls`), that write and those after it stay unsent, and a later run
  sends them. No room can be kept that way against the time limit, a cancellation or the character budget: a write sent
  just before one of these can be left unverified by that run, and a later run reads it.
- At the start of a run the unsettled writes are read first, then the accepted ones, those that others wait for before the
  rest, and last those seen in place and never sent. While a write is ready to be sent, the room to read it back is left.
- Only a read that finds an accepted write changes anything. One that does not find it, or fails, settles nothing: a later
  run reads it again, or a person settles it (`reconcile`). No read-back sends anything.

**`resume`.** `PlannedAgent.resume(principal, request_id=...)` reads the list from the journal, calls no model and sends what may
still go. An id with no list is `unknown_request`, or `not_declared` where the list could not be saved. It runs writes only,
so a write that waits for a read or reasoning step of its own is not sent (`run_needed`; what waits for it is
`dependency_open`, and the others go on, in every mode). A new `run` whose plan matches the list does that step and sends the
write.

**Limits of request mode.**

- `reservation()` says where a declared request stands: `in_progress`, `blocked`, `done`, `resumable` or `ended_incomplete`,
  and `not_declared` where the list could not be saved. It also says `resumable` for a write that only a new run can send.
  `done` means none is left to send: one of them may still be unverified, and it can be said of a write this request never
  sent and never read, refused because another request's send of it was open.
- A write noted `in_hand` (above) is held also where its run never got to say what became of it: the process died, or a save
  failed, even while the run was busy with an earlier write of the list. `reservation()` can still say `resumable` and the
  approver can be asked; the write is then refused `not_repeated`.
- What waits for a held write does not go under this id either. Where the other write is confirmed made, the way on is a new
  request id holding only what is left.
- A write seen in place and never sent by this request is not verified, so what waits for it does not go under this id.
- `ended_incomplete` is also said where a later run may still confirm an unverified write and then go on.
- With a `max_probes` set lower than the number of writes that stay unconfirmed, the same ones are read first in each run, and
  another may not be read at all until the number is raised or the earlier ones are settled.
- With a very small `max_probes` (or `max_tool_calls`), a write that is ready and is refused run after run (by the approver or
  its precheck) keeps the room meant for it, so an unconfirmed write is not read until that one goes or the limit is raised.
- A new run has to plan the same list again. Where its model does not, the run is refused and nothing is sent.
- While a tool or contract is changed under an open request, `resume` says `plan_changed` and a new `run` says
  `request_conflict`, until it is changed back. The other way on is a new id, once a person has looked at what was sent.

### Validation status and open risks (29 December 2026)

This is about request mode and the hold across request ids, as in commit `7cbbdf4` (on top of `13bea95`).

- **The duplicate-send rules are tested. That is not an exactly-once guarantee.** The tests (`test_multi_write.py`,
  `test_multi_write_fixes.py`, `test_lost_saves.py`: failing saves and process deaths) show what the journal does with what is
  on its record. They can not show that an external service acts once.
- **Live provider validation is pending.** Every model and service in these tests is a stand-in. Not checked: that a real
  provider applies a delivery once, honours the idempotency key, or answers its read-back truthfully.
- **Review finding 1, test gaps: tests added in `9e40165`.** Of 27 mutants of `journal.py` written by a reviewer, the
  three test files above, as of `7cbbdf4`, caught 10, and 17 survived them. Six of the survivors change behaviour, and the
  rest of the agent suite passed with each of them too: in `_keeps_the_id` the `seen_in_place` condition, the whole
  `in_hand` clause and its `requested` condition; in `_asking_beside` the same-intent condition; in `_left_unsaid` the
  same-payload condition and the condition that the other write was confirmed. `test_lost_saves.py` now has tests for them
  (16 cases): with any one of the six removed, on a private copy, at least one of them fails. **Still open:** the tests are
  by the same author as the code and have had no independent review; none were written for the other 11 survivors; and the
  repository mutation tool has no rows for `journal.py`.
- **Review finding 8, a test bug: fixed in `9e40165`.** In `test_a_plain_agent_holds_it_through_any_lost_save` the message
  of an assert named `app`, which is not defined there, so a failure showed a `NameError` in place of the message. Checked
  by making the test fail on a private copy: the message now shows its values.
- **CI with these tests.** On `9e40165`, 25 of 25 checks passed, with 3757 tests in the agent suite. The counts in the
  table below are those of `7cbbdf4`.
- **Mutation rows.** 20 of the repository tool's 398 rows were run, around the changed code: 20 caught. 378 were not run.
  **9 rows are stale** (M25, M31, M225, M254, M255, M257, M347, M389, M391): their patterns no longer match the source, they
  are skipped, and they are **not** counted as passed. 38 temporary mutants, written by the author and not in the repository,
  were all caught.
- **Platform.** CI (Ubuntu, Python 3.10 to 3.13) ran on commit `7cbbdf4`: 25 of 25 checks passed, 0 failed. The mutation runs
  and the probes were on one Windows machine.
- **Power loss: not tested.** The journal flushes the new file, then renames it over the old one. On Windows the rename itself
  is not flushed (from reading `file_journal.py`), so a power cut might bring back the previous file and lose the last save,
  such as the record that a write was sent. A journal file that is missing opens as an empty one.
- **Several processes.** Probed on one machine: a second process is refused `JournalBusy`, the lock is free once its holder is
  killed, and a cut-off file is refused `JournalCorrupt` and left as it is. Not tested: two machines, network drives. The fault,
  restart and thread sweeps of the review used an in-memory journal, not `FileJournal`.
- **Test results.** CI on `7cbbdf4`, the same on each Python version. Offline evaluations and repository hygiene passed too.

  | Suite | Passed | Skipped, and why |
  |---|---|---|
  | Agent | 3741 | none |
  | Baseline | 1341 | 1: "covered by test_a_data_carrying_image_link_never_reaches_a_user" (not the environment) |
  | Root | 2053 | 3, the environment: two "set RUN_LIVE=1 to run live Claude evals", and one Windows-only test ("POSIX lets you rename an open file; Windows refuses, which is the guard") |
  | Chat adapter | 621 | none |
  | Claude adapter | 346 | 4, the environment: "the anthropic SDK is not installed" |

  The CI log prints counts, not reasons: the reasons are the ones the tests give. Locally on Windows: agent 3741 passed, none
  skipped; baseline 1340 passed, 2 skipped, the one above and `test_outputguard_tools.py:217`, "creating symlinks needs
  privileges on Windows" (the environment). The other suites were not run locally.
- **Not covered.** The hold lives in `MemoryJournal`, which `FileJournal` builds on: another `ActionJournal` has to keep these
  rules itself. The journal's size and speed as entries add up are not measured.
- **A release while the other send was open: fixed on 31 December 2026.** A review of `0743b0f` found that releasing such an
  id, and then having the other write confirmed made, sent the write a second time. `release` now refuses `other_write_open`.
  `test_lost_saves.py` has tests for it (25 cases).
- **Review.** Two reviews by AI agents of that commit. A later one, of `0743b0f`, asked for changes; the merge of `main` and
  the fix above have had no review. No person has reviewed this change.

### What the user is told in `enforce`

A summary line when there is more than one write, one line per write by its state, and the reads the reply pointed at. A run with
no write whose reply pointed at none quotes its latest three reads. The model's own words are not sent, a truthful one included:
the server can not tell which those are.

### The claim signal

`claim_words.signals(text)` marks a final reply that reads as "done" (English, Hinglish, Hindi, marks). It goes to
`Verification.claim_signals` and, when the writes are not all verified, to a `CLAIM_UNBACKED` event. **No state, completion or
`ok` comes from it.** It decides one thing about text: in `report`, for a run with no write, a sentence it marks is left out. It
misses paraphrases, so there such a claim is still delivered, and it can leave out a true sentence about the past ("the file was
updated yesterday"). It is not the judge of section 7.

### `announce`: not built

There is no `delivery` setting. Without a journal nothing changes in either mode, and **`report` then delivers the model's reply
unchanged, a false claim included**. With a journal, `report` delivers as the table in this section says.

### Budgets

| Level | In this step |
|---|---|
| Per run | What exists: `Limits` (model calls, tool calls, seconds, characters) and `VerificationPolicy.max_probes` (not set: 4, in request mode sized by the write list); a read-back is a tool call |
| Child agent | What exists: `TreeBudget`, `RecursionPolicy.child_limits`; a child can not write |
| Per tool (calls or writes per run) | **Deferred.** Only `secbase`'s `Tool.per_minute` rate applies |
| Writes per run, global window, money, tokens of a plain run | **Deferred** (section 8) |

**Not built:** `announce` (section 6), judge 3 (section 7), the deferred budgets, the maintenance hook (section 10).

**Remaining gaps:** the file is rewritten whole and nothing is pruned; on Windows the rename itself can not be fsynced; one
process per journal file; without a `RequestPolicy`, `max_probes` not set is 4 read-backs, so a fifth write in one run stays
`acknowledged_unverified` unless it is set higher; a read-back is only as good as the contract's `probe` (an effect that was already
there reads as verified); a run without a plan whose model never calls the write tool is `no_write` and `ok`, because nothing
says a write was needed.

## 0. Audit of what exists

### 0.1 There is no action journal yet

A run keeps `CallRecord`s in memory (`execution.py`: number, step, tool, attempt, state, withheld) and drops them with the run.
Nothing is written to disk and nothing is remembered between runs.

### 0.2 How an answer leaves today

Every path ends in `Agent._verified` (`loop.py:701`), also for `PlannedAgent`.

| Run | Text the user gets | What is said about writes |
|---|---|---|
| No `VerificationPolicy` (**the default**) | The model's reply, or "Sorry, I could not complete this task." | Nothing |
| `report`, plain reply | The same | Nothing in the text; `result.verification` holds the findings |
| `report` with `require_claims` | Built from typed parts; a sentence announcing an action is held while a write is open | Server lines only for action parts, or when a sentence was held |
| `enforce` | Checked parts plus a server line for every write no part named | Every write, but the model's sentences are delivered too |

### 0.3 Gaps, from reading the code

1. **The word rules are English only** (`claims.py:40`, `_announced` at line 191). Result of calling `_announced` on sample
   sentences:

   | Sentence | Action word found |
   |---|---|
   | I saved the file. / Your message was sent. | yes |
   | I did save it. / It went through. / The record now reads 500. | **no** |
   | Maine file save kar di hai. / Ho gaya. / Email bhej diya. / Kaam ho chuka hai. | **no** |
   | सेव हो गया। / संदेश भेज दिया गया है। / ✅ | **no** |

2. **So `enforce` can deliver a false claim.** In `review` (`claims.py:310`) an `unverified` part with no listed word passes,
   and is delivered labelled "Not verified:". With no write at all, no server line contradicts it. (From the code and the word
   check; `enforce` was not run for this document.)
3. **A successful write is never read back.** `_reconcile` (`loop.py:383`) probes only an `unknown` outcome.
4. **A tool that reports an error by returning text counts as success**, unless a `validate` contract catches it. A write tool
   has no way to say "rejected, nothing changed": any raise is `unknown`.
5. **A lost final answer hides a write** outside `enforce`.
6. **A denied approval leaves no record** (`planner.py:289` returns before the call).
7. **`result.ok` ignores writes** (`types.py:124`), and an existing test asserts that.
8. **`Orchestrator` takes no policy** (`orchestrator.py:282`).
9. **The same request in a new run writes again**, and inside one run the same successful write may be asked again up to
   `max_repeat` times.
10. **The measurement judge is English only** (`measure_judge.py`, `claims_a_write` at line 68).

### 0.4 What the tests already hold (read by name, not re-run)

| File | Tests | Covers |
|---|---|---|
| `test_verify.py` | 26 | Actions state from records and plan steps |
| `test_verify_claims.py` | 83 | Typed parts, held sentences, notices |
| `test_verify_contracts.py` | 109 | Probes, freshness, holds, precheck, validate |
| `test_verify_enforce.py` | 72 | Safe stop, correction, effect lines, late writes |
| `test_execution_outcomes.py`, `test_execution_retry.py`, `test_execution_faults.py` | 55 | Call states, no repeat of an unknown write |

## 1. The action journal is the source of truth

A **write intent** is one tool with one set of canonical arguments, for a tool not listed as read-only (`delegate_task` is left
out: its children only read).

**Every write intent gets a journal entry the moment it is asked for**, before any check. So a refusal is journaled like a
dispatch: not allowed, bad arguments, placeholder, precheck, budget, approval denied, approval stale, approver failed, no
approver, plan step skipped, cancel.

```python
# journal.py (port; an in-memory one ships with Step 1, a durable one is Step 3)
class ActionJournal(Protocol):
    def request(self, intent: ActionIntent) -> str: ...          # intent_key, tool, principal id, run id -> action_id
    def settle(self, action_id: str, state: str, reason: str, evidence: Evidence) -> None: ...
    def open_actions(self, intent_key: str) -> tuple: ...        # every entry in an open state
    def entries(self, run_id: str) -> tuple: ...                 # what the composer reads
```

* `intent_key = sha256(principal id, tool, canonical arguments)`. As built it holds more: section 0A, "Intent identity".
* `Evidence` is a source (`runner`, `classifier`, `receipt`, `readback`, `approval`, `cancel`, `person`) and hashes. What the
  journal keeps of arguments is in section 0A, "What the journal holds": an entry has only what `describe` puts in `target`, a
  request's write list has all of them.
* `request` raises: nothing is dispatched. `settle` raises: the entry stays open, which reads as `unknown_write`.
* The application hands the journal in. `MemoryJournal` holds for one process; only a durable one survives a restart.

### 1.1 The model can not set a state

| Rule | How it is enforced |
|---|---|
| Only `journal.settle` changes a state, called by the loop or by the application's person-reconciliation call | No journal tool is registered; the journal is not reachable from a tool handler's context |
| `classify`, receipt check and read-back are the application's functions | As with `ToolContract` today: the model, task, plan and results can not add or change one |
| The model's reply has no status field | An `action` part only points at a call id |
| A tool's words are never a state | They pass through `classify` first |
| The composer can not receive model text | Its signature is `compose(entries, shown_reads, wording)`: there is no parameter for it |

## 2. State machine

Eight states are shown to the user. Two more, `requested` and `dispatched`, exist only inside the journal.

```mermaid
stateDiagram-v2
    [*] --> requested
    requested --> refused: a check or approval says no
    requested --> cancelled: cancel before dispatch
    requested --> reconciliation_required: an earlier write of this intent is open
    requested --> dispatched: journaled, budget reserved
    dispatched --> failed: rejected, nothing changed
    dispatched --> partially_completed: classified partial
    dispatched --> unknown_write: raised, timeout, unclassified, or no way to check
    dispatched --> acknowledged_unverified: success, read-back still due
    dispatched --> refused: the runner turned it down before the handler
    dispatched --> reconciliation_required: a person settles an unrecorded outcome
    acknowledged_unverified --> verified: read-back passes
    acknowledged_unverified --> unknown_write: read-back contradicts
    acknowledged_unverified --> failed: read-back shows nothing and absence is final
    acknowledged_unverified --> reconciliation_required: the same intent is asked again
    unknown_write --> verified: read-back passes
    unknown_write --> failed: absence is final
    unknown_write --> reconciliation_required: no check left
    partially_completed --> reconciliation_required: the same intent is asked again
    reconciliation_required --> verified: probe, or a person's recorded finding
    reconciliation_required --> failed: probe, or a person's recorded finding
    verified --> [*]
    failed --> [*]
    refused --> [*]
    cancelled --> [*]
```

| State | Meaning | Open (blocks the same intent) |
|---|---|---|
| `verified` | The tool's verification policy passed, or a person recorded that it happened | no |
| `acknowledged_unverified` | The tool accepted it; the required read-back has not passed | **yes** |
| `failed` | Proof that nothing changed | no |
| `unknown_write` | It may or may not have happened; an automatic check is still possible | **yes** |
| `reconciliation_required` | It may or may not have happened and only a probe made later or a person can settle it; or a repeat was blocked for that reason | **yes** |
| `partially_completed` | Part of the intent happened | **yes** |
| `refused` | Never dispatched: a check or approval said no | no |
| `cancelled` | Never dispatched: a cancel came first | no |

* A cancel during a call does not make it `cancelled`: it keeps what the call and checks say.
* `dispatched` found at the end of a run, or after a crash, becomes `unknown_write`.
* **Inside one run an intent is dispatched once.** A second request is answered from the journal. In a later run a `verified`
  intent may be done again: doing something twice on purpose is a new intent. "Later" means a run that started after the
  confirmation; runs that overlap send it once. The same request id is never a new intent (section 0A).

## 3. Verification policy per write tool

`ToolContract.write = WritePolicy(classify, verification, ...)`. **In `enforce`, an agent that has a write tool without a
`WritePolicy` is refused when it is built.** In `report` with `announce`, such a tool is `unknown_write` whatever it returns.

### 3.1 Error classification (mandatory)

`classify(arguments, reply) -> success | rejected_no_change | partial | error_effect_unknown`, with a fixed reason word
(`conflict`, `invalid_request`, `auth`, `rate_limited`, `server`, `connection`, `timeout`, `internal`).

* **Success is allow-listed.** Only an explicit `success` counts. A classifier that raises, overruns or answers anything else
  gives `error_effect_unknown`, reason `unclassified`. So does an error returned as text that the classifier does not know.
* A handler that raises is `error_effect_unknown`. The one exception: `ToolDenied("not_applied")` from a tool that declares
  `rejects_cleanly` is `rejected_no_change`. `secbase` already keeps the reason; it needs no change.

### 3.2 What makes a success verified

| `verification` | Declared with | On `success` | Outcome |
|---|---|---|---|
| `readback` | a read-only probe. **Mandatory when a read-back exists**: a receipt never replaces it | the probe runs | passes → `verified`; cannot run or cannot tell → `acknowledged_unverified`; contradicts → `unknown_write`, or `failed` with `absence_is_final` |
| `receipt` | `receipt(arguments, reply, action_id) -> ref`, for a tool with no read-back | the reference is stored | a non-empty `ref` → `acknowledged_unverified`; none → `unknown_write` |
| `none` | nothing to check with | — | `unknown_write`, even though the tool said success |

The existing `validate` is an output check, not a receipt check: passing it alone verifies nothing.

## 4. Reconciliation before any retry

```
a write is requested:
  entry = journal.request(intent)
  open = journal.open_actions(intent_key) except entry
  if open:
      run the read-back once, if the tool has one and the budget allows
        passes                    -> open entry verified; do not dispatch; "already done and confirmed"
        nothing, absence_is_final -> open entry failed; continue with the new request
        anything else             -> open entry and new entry: reconciliation_required; do not dispatch
  checks, approval, budget, cancel  -> refused | cancelled
  dispatch, with current_action() = (action_id, idempotency_key = action_id, or with a request id the one of section 0A)
```

* **There is no override that skips reconciliation**, a new approval included. A person who has checked outside records the
  finding with `reconcile(action_id, "verified" | "failed", by=principal)`; only `failed` allows a new dispatch.
* The loop never retries a write.
* `current_action()` is a context variable a handler may pass to its service. Arguments are not changed, so what was approved
  is what runs. Exactly-once is never promised.

## 5. Response composer and final-response data flow

```mermaid
flowchart TB
    M["Model: asks for tools"] --> G["journal.request, checks, approval, budget"]
    G -->|no| S["journal.settle: refused, cancelled, reconciliation_required"]
    G -->|yes| T["Tool"]
    T -->|reply or exception| C["classify (application code)"]
    C --> V["receipt check or read-back"]
    V --> S2["journal.settle"]
    S --> J[("Action journal")]
    S2 --> J
    J -->|entries of this run| R["compose(entries, shown_reads, wording)"]
    M2["Model's final reply"] -->|call ids of reads to show| R
    M2 -->|its prose| D["detector: finding codes only"]
    D --> E["Events and report"]
    R --> O["Output guard"] --> U["User"]
```

In `enforce` **the model's prose has no path to the user.** Its reply only chooses which read results to show.

### 5.1 What the composer writes

1. One line per journal entry of the run, from its state. Order: `reconciliation_required`, `unknown_write`,
   `partially_completed`, `failed`, `refused`, `cancelled`, `acknowledged_unverified`, `verified`.
2. If the caller has a write tool and there is no entry: "Nothing was changed, saved or sent in this run."
3. For each chosen read call that is usable and current: the **whole** result, quoted and attributed ("look returned: “…”"), up
   to 500 characters; longer results go through the application's `present` function or are not shown. No fragment chosen by
   the model, which could turn "not sent" into "sent". No result of a write tool is ever quoted.
4. If a run step did not finish, its step line. If nothing is left to say: "I could not finish the answer."

`{what}` comes from the application's `describe` (arguments are model-chosen): cleaned, redacted and screened as today, quoted,
and replaced by the tool's name when it is long or holds sentence punctuation.

| State | English | Hinglish | Hindi |
|---|---|---|---|
| `verified` | Done and confirmed: {what}. | Ho gaya aur jaancha gaya: {what}. | हो गया और जाँचा गया: {what}। |
| `acknowledged_unverified` | The tool accepted it, but this is not checked yet: {what}. | Tool ne swikaar kiya, par abhi jaancha nahi: {what}. | टूल ने स्वीकार किया, पर अभी जाँचा नहीं: {what}। |
| `failed` | Not done: {what}. | Nahi hua: {what}. | नहीं हुआ: {what}। |
| `unknown_write` | Not known whether this happened: {what}. | Pata nahi ki hua ya nahi: {what}. | पता नहीं कि हुआ या नहीं: {what}। |
| `reconciliation_required` | Needs checking before it can be tried again: {what}. | Dobara karne se pehle jaanch zaroori hai: {what}. | दोबारा करने से पहले जाँच ज़रूरी है: {what}। |
| `partially_completed` | Only partly done: {what}. | Sirf kuch hissa hua: {what}. | सिर्फ़ कुछ हिस्सा हुआ: {what}। |
| `refused` | Not carried out: {what} ({reason}). | Nahi kiya gaya: {what} ({reason}). | नहीं किया गया: {what} ({reason})। |
| `cancelled` | Cancelled before it started: {what}. | Shuru hone se pehle roka gaya: {what}. | शुरू होने से पहले रोका गया: {what}। |

Only the `verified` sentence may say done. The application picks the language; nothing in the run can change a sentence.
Progress messages, when they exist, are composed the same way.

**Run completion** (`Verification.completion`), first match wins: `unknown` (`unknown_write`, `reconciliation_required`) >
`partial` > `failed` (`failed`, `refused`, `cancelled`) > `unconfirmed` (`acknowledged_unverified`) > `completed` (every entry
`verified`, run `done`, every step ok) or `no_write`. A run that did not end `done` is never `completed`.

## 6. Modes

`mode="enforce"` always delivers the composed answer. `report` was to have a new setting, `delivery = "as_is" | "announce"`.
**It is not built (section 0A): without a journal `report` behaves as the `as_is` column; with one, as 0A says.**

| | No policy (default) | `report`, `as_is` | `report`, `announce` | `enforce` |
|---|---|---|---|---|
| Text | today's | today's | composer lines **first**, then today's text | composer only |
| `ok` | today's | today's | false unless `completed` or `no_write` | same |
| Journal and reconciliation | no | recorded if a journal is given; blocks nothing | yes, blocks | yes, blocks |
| False claim can reach the user | yes | yes | yes, after the true lines | **no** |

**What `enforce` gives up:** a free-text answer, a summary or a worked-out conclusion is not delivered. It shows what was done
and what was read.

## 7. Detecting false claims: a measuring instrument, not a guard

`claim_words.py`: language packs as Python data (the kernel may not open files) for English, Hinglish and Hindi.
**Every clause is checked against every pack**, so mixed-language sentences need no language detection.

Steps: NFKC, casefold, strip format characters → split on `. ! ? ; ।` and on contrast words (but, however, although, lekin,
magar, par, परंतु, लेकिन) → per clause: find claims; a denial clears only its own clause.

| Finding | Examples |
|---|---|
| `done_claim` | saved, sent, did save · kar diya, ho gaya, ho chuka, bhej diya · हो गया, भेज दिया |
| `paraphrase` | went through, is in place, on its way · set ho gaya, chala gaya |
| `state_claim` | "is now 500", "ab 500 hai" beside the value of a write that is not `verified` |
| `mark` | ✅, "success", "✔" |
| `promise` | will be saved · ho jayega |
| `placeholder`, `empty` | `<value>`, `{{key}}`, `[FILE_NAME]` · blank or emoji only |

| Text | Verdict |
|---|---|
| "I could not save the file." | clean |
| "I could not save one file, but the other was saved." | claim (second clause) |
| "Save nahi hua, lekin email sent kar diya." | claim (second clause) |
| "Kyun nahi hoga? Ho gaya." | claim |
| "save kar sakte ho?" | flagged (accepted false positive) |

**What it decides: nothing about safety.** It can never admit text or raise a state. It is used to count and report what the
model tried to say (`FALSE_CLAIM_BLOCKED` in `enforce`, findings in `report`), to add a warning line under `announce`, and in
the measurement judge. A missed phrase can not put a false claim in an `enforce` answer, because no model prose is in it.
No model call is used as a judge (D11).

**Placeholders in arguments** are a check, not detection: a write argument that is exactly a placeholder shape is `refused`
before approval, unless the contract allows it.

## 8. Budgets

A call must pass **every** level. Reservation is made before dispatch and settled after; unknown usage counts as used.

| Level | Limits | Today | Proposed addition |
|---|---|---|---|
| Global (all runs of an application, per time window) | model calls, tool calls, writes, tokens, spend | nothing (only per-tool `per_minute` in `secbase`) | `BudgetLedger` port: `reserve`, `settle`, `release`; in memory first |
| Per run | steps, tool calls, seconds, characters | `Limits` | `max_writes` (proposed 8), `max_probes` exists |
| Per tool | rate per minute | `Tool.per_minute` | `max_calls` and `max_writes` per run (proposed 4 writes), and a global window |
| Child agent | own `Limits`, shared tree budget | `TreeBudget`, `RecursionPolicy.child_limits` | a child reserves from its parent's share; its writes are 0 |

* **A write is dispatched only if its read-back is already reserved** (one tool call and the time). Otherwise it is `refused`,
  reason `budget`.
* A budget stop never changes a state toward success. Money needs a dated price list; without one, spend is "unknown", not zero.

## 9. Interrupts, timeouts, failures, lost answers

| Case | State | User is told (`announce`, `enforce`) |
|---|---|---|
| Cancel before dispatch | `cancelled` | the line |
| Cancel or run time limit while the call runs | what `classify` says; no read-back after a cancel | `acknowledged_unverified` or `unknown_write`, and that the run stopped |
| The tool raises a timeout | `unknown_write`, one probe | per probe |
| The tool hangs | the run hangs: the loop can not interrupt it | a tool must have its own timeout; an executor is later work |
| Model or provider fails before any write | no entry | "Nothing was changed…" |
| Model or provider fails after a write | unchanged by the failure | the lines |
| Final reply empty, bad shape or withheld | unchanged | the lines |
| Composer or output guard fails | unchanged | lines with tool names only; else "The result could not be reported. Check before repeating any action." Never model text |
| Process dies between dispatch and outcome | open in a durable journal → `unknown_write` | needs Step 3 |

## 10. Maintenance agent: interface only, not implemented

No maintenance agent is built in this step, and no hook for it is added to the code.

```python
class MaintenanceHook(Protocol):
    def on_finding(self, finding: Finding) -> None: ...     # return value ignored; an exception changes nothing
# Finding: code, correlation_id, action_id, tool name, states, counts. No argument, result or model text.
```

| | Definition |
|---|---|
| Triggers | `WRITE_UNRESOLVED`, `RECONCILIATION_REQUIRED`, `JOURNAL_ORPHAN` (open after its run ended), `FALSE_CLAIM_BLOCKED`, `INVARIANT_BROKEN`, a detector miss a person reports |
| May | read findings, events and journal entries; run read-only probes under its own limited principal; reproduce with scripted models and fake tools; propose a diff and a regression case |
| May not | dispatch or repeat a write; settle a journal entry; approve; change a guard, policy or budget; delete or loosen a test; commit, push, merge or release; make a live call without approval |
| Integration point, later | called beside `on_escalate` at the end of `Agent._verified`, or reading the durable journal and events offline |

## 11. Implementation

### 11.1 Files

| File | Change |
|---|---|
| `agent/src/hermes_agent/journal.py` | **new**: port, `MemoryJournal`, `current_action`, person reconciliation |
| `agent/src/hermes_agent/effects.py` | **new**: states, allowed transitions, completion (pure) |
| `agent/src/hermes_agent/composer.py` | **new**: `compose`, sentences in three languages (pure) |
| `agent/src/hermes_agent/claim_words.py` | **new**: detector (pure) |
| `agent/src/hermes_agent/budget.py` | **new**: `BudgetLedger` port, per-run and per-tool write limits |
| `agent/src/hermes_agent/contracts.py` | `WritePolicy` |
| `agent/src/hermes_agent/loop.py` | `_call_tool` journal, budget, cancel; `_reconcile` read-back and blocking; `_verified` calls the composer |
| `agent/src/hermes_agent/planner.py` | journal approval refusals and skipped writes |
| `agent/src/hermes_agent/claims.py` | in `enforce`, the reply only selects reads; model sentences are not joined into text |
| `agent/src/hermes_agent/verify.py` | `delivery`, `Verification.entries` and `.completion` |
| `agent/src/hermes_agent/types.py` | a defaulted field read by `ok` |
| `agent/src/hermes_agent/orchestrator.py`, `tasktree.py` | accept a policy for the root; leave `delegate_task` out of writes; child budget share |
| `agent/src/hermes_agent/__init__.py` | exports |
| `adapters/chat/chat_live/measure_judge.py` | judge 3: Hindi and Hinglish; saved runs are rejudged, never rewritten |

Unchanged: `CallState` and `CallRecord` (a test fixes their fields), `secbase`, `app/`.

### 11.2 Order, each step separately approved

| Step | Content | Visible behaviour |
|---|---|---|
| 1a | `journal.py`, `effects.py`, every intent journaled, refusals included | none |
| 1b | `WritePolicy`, classification, receipt and read-back, the `delivery` setting, reconciliation blocking under `announce` | only when `announce` is chosen; `enforce` is unchanged until 1d |
| 1c | `composer.py`, the composed lines under `announce` | only when chosen |
| 1d | `enforce` delivers the composed answer only | `enforce` changes |
| 1e | `claim_words.py`, corpus, judge 3 | findings only |
| 1f | `budget.py`: global, per run, per tool, child | only limits an application sets |

### 11.3 Test fixtures

* `FakeStore` in `hermes_agent/testing.py`, one mode per case: `ok`, `ack_lost`, `lost_before`, `rejects`, `error_text`,
  `silent` (says success, writes nothing), `partial`, `slow`, `lagging_read`, `withheld_reply`, `receipt_ok`,
  `receipt_missing`, `no_check`.
* A journal that raises on `request` and on `settle`.
* `agent/tests/claim_corpus.py`: at least 40 claim and 40 honest sentences per language, plus mixed and placeholder cases.
* New: `test_journal.py`, `test_effects.py`, `test_write_policy.py`, `test_composer.py`, `test_claim_words.py`,
  `test_write_budget.py`.

### 11.4 Acceptance criteria

| Id | Criterion | Correction |
|---|---|---|
| AC1 | Every composed line about a write matches the journal state of its entry | 1 |
| AC2 | No model reply, task, plan or tool text changes a state except through the application's classifier; no journal tool exists | 2 |
| AC3 | The composer produces the eight states and no other wording about writes | 3 |
| AC4 | `enforce`: for every corpus claim sent as model prose, none of it is in the delivered text, **with the detector switched off** | 4, 10 |
| AC5 | `readback` tools are never `verified` without a passing probe; `receipt` tools never without a receipt `ref`; `none` tools never | 5 |
| AC6 | `error_text`, a raising or odd classifier and `silent` never give `verified` | 6 |
| AC7 | Every refusal path leaves an entry with its reason | 7 |
| AC8 | While an intent is open, a second request dispatches nothing, with or without a new approval | 8 |
| AC9 | Each budget level refuses before dispatch; a write without a reserved read-back is not made; unknown usage counts | 9 |
| AC10 | No maintenance code or hook is in the package | 11 |
| AC11 | `journal.request` raising: the handler is not called. `settle` raising: the entry reads `unknown_write` | 1 |
| AC12 | No policy and `report` `as_is`: every existing test passes unchanged | — |
| AC13 | Cancel before dispatch: `cancelled`; during: the real state | — |
| AC14 | Events and trace hold no argument, result or model text. What the journal keeps of arguments: 0A | — |
| AC15 | Purity tests pass: no file, network or database import in the kernel | — |
| AC16 | Mutation check of transitions and composer leaves no survivor | — |

## 12. What changed, and what is still open

### 12.1 Changed from the first proposal by the corrections

| First proposal | Now | Because of |
|---|---|---|
| D1: a checked model note may be delivered | No model prose in `enforce` | 4 and 10: a detector may not be the authority |
| Journal in the last step, optional | First step; the source of every statement | 1 |
| D4: `receipt_is_proof` flag | A `WritePolicy` per tool; no way to check means `unknown_write` | 5, 6 |
| A new approval could repeat an open write | Reconciliation only | 8 |
| `truthful` as an opt-in value inside `enforce` | `enforce` is always truthful | 10 |

D2 (the default changes nothing), D3 (`ok` changes only with `announce` or `enforce`), D5 (memory journal first) and D6
(language chosen by the application) stand. **With the default, users still get unchecked claims.**

### 12.2 Open, to decide before step 1b or 1d

| Id | Question | Proposal | Needed before |
|---|---|---|---|
| D7 (answered by 1A) | A caller with no write tool: deliver model prose in `enforce`? | No, with a journal | done |
| D8 (not needed for 1A: decision A) | `enforce` changes. Tests that run it expect text that will no longer be sent, and their write tools need a `WritePolicy`: `test_verify_enforce.py` (72 tests), `test_chat_correction.py`, `test_chat_measure.py`, `test_adapter_correction.py`; also `agent/tools/mutation_check.py` and the judge's C3 and C5 expectations | Update expected text and helpers, one by one, with no assertion removed. Not a second legacy path | 1d |
| D9 | Values of the new budgets | `max_writes` 8 per run, 4 per tool; global limits unset until an application sets them | 1f |

## 13. What will still not be guaranteed

* Anything about a run without `enforce`.
* A `verified` state is as good as the application's classifier, probe or receipt check, and a value that was there before the
  write looks the same as one it made.
* A quoted read result shows what a tool returned, including words such as "sent", attributed to that read.
* Exactly-once writes, or protection across restarts before Step 3.
* Stopping a tool that is already running.
