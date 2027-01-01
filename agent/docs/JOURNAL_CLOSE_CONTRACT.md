# `close()` on a journal: the contract

What `MemoryJournal.close()` and `FileJournal.close()` promise a write that is under way. It is one `close()`, in
`hermes_agent/journal.py`, with the turns at the journal's lock that it is built on; `FileJournal` adds only that it gives its
file up at the end. The tests are in `tests/test_close_contract.py`, `tests/test_journal_faults.py` and
`tests/test_file_journal.py`.

## Words

- **Journal write**: a change to the journal; `FileJournal` saves it to the file.
- **Operation**: a call of a public method of a journal. Each is a **turn** at the journal's lock.
- **Send**: one write on its way, from just before `dispatch()` until its result is on record or it is given up. The loop marks
  it with `begin_send()` and `end_send()`.
- **Tool call**: the call of a tool that writes. It is made only inside a send. A read-only tool is not journaled, and nothing
  here concerns it: it goes on being called after `close()`, as before.
- **Handler**: the function of such a tool, running on the thread that sends.

## Promises, for both journals

1. **From the moment `close()` is called** no send is admitted, and no operation that had not yet got the journal's lock writes
   anything. One that holds it writes all it means to, unless it is that very operation `close()` was called from inside
   (see "Signal handlers").
2. **`close()` waits** for the operation under way, and for every send another thread had under way to end: its tool call has
   returned or raised, and so has any read-back of it. `FileJournal` then gives up the file lock.
3. **Once `close()` has returned** this object writes nothing and calls no write tool. What is on record can still be read, and
   the file can be opened. The exceptions are a handler's own call that is still running (see below); the writes that a
   `close()` from inside, or while waiting for, one of this thread's own journal operations leaves to be finished (see
   "Signal handlers"); and a `close()` from a signal handler or a callback that runs between the loop's last check and the
   tool (see "Not covered").
4. **The result of a call that was running when `close()` was called is not recorded.** The entry stays `dispatched`; whatever
   opens the file next, or loads the rows into a new `MemoryJournal`, reads it as `unknown_write`.
5. **`close(timeout=seconds)`** waits that long in all, for an operation under way as much as for the sends. If either is not
   over by then it raises `JournalBusy`: the journal stays closing (promise 1 holds), `FileJournal` keeps the file, and
   `close()` has to be called again. The default is no timeout: a handler that hangs keeps `close()` waiting, so give handlers
   a timeout of their own. `float("inf")` is the same as no timeout; NaN raises `ValueError` and closes nothing.
   Give an `int` or a `float`: a finite `Decimal` raises `TypeError` where the timeout is used, and the journal is already
   closing by then.
6. **A Ctrl+C while it waits** comes out of `close()`. The journal stays closing; call `close()` again.
7. Calling `close()` again is harmless.

## `close()` called from inside a handler

1. **It does not wait for the send it is part of**, so it never waits for itself. A lone handler's `close()` returns at once.
2. **It waits for the other threads' sends** like any `close()`. With a timeout it steps round none of them: all have ended, or
   `JournalBusy`.
3. **Without a timeout there is one exception:** it does not wait for another thread that is itself stopped in a `close()`
   without a timeout. Each would wait for the other for good; instead, handlers that close at once all return.
4. **After it returns nothing is sent and nothing is written**, by this handler's own run either: its result is not recorded,
   the run does not report success, and the same request asked for again is not sent.
5. **It can not stop the handler's call**, which goes on. `FileJournal`'s file is free while it still runs.
6. **`JournalBusy` inside a handler** leaves the handler running: its write may still be made, its result is not recorded, and
   the file stays held until the application calls `close()` again. A handler that lets the error out is a tool whose outcome
   is not known: the run goes on, with the write left open.
7. **From a thread the handler started and waits for**, give a timeout. That thread is not sending, so it waits for the
   handler's send, and the handler waits for it.

### Two handlers on one journal

| Handler A | Handler B, also sending | What happens |
|---|---|---|
| `close()` | does not close | A waits until B's send has ended |
| `close(timeout)` | does not close, and takes longer | A is told `JournalBusy` and goes on; B's call is not touched |
| `close()` | `close()` | Neither waits for the other; both return (rule 3) |
| `close()` | `close(timeout)` | Each waits for the other: B is told `JournalBusy` at its timeout, then A returns |
| `close(timeout)` | `close(timeout)` | Each waits for the other: at least one is told `JournalBusy`. Which, with equal timeouts, is not fixed |

In none of these is a second send of a write admitted: a send that began before `close()` is made once, and none is admitted
after it.

### Is the write of the closing handler made a second time?

| The same request, asked of | Tool declares absence final | Sent again? |
|---|---|---|
| the same journal, at any time | either | No |
| the next journal, after the handler's call ended | either | No: it is open, and the read-back finds it |
| the next journal, while the handler still runs | no | No: it is open |
| the next journal, while the handler still runs | **yes** | **Yes. Not covered.** |

The last row also applies where one handler's `close()` steps round another (rule 3). The code before this contract did the
same. Closing it means keeping the file until that call ends, which
`test_a_close_while_the_tool_is_running_does_not_wait_for_it_and_leaves_the_write_open` forbids as it stands. It is stated as a
strict expected failure in `test_close_contract.py`, so that whatever closes it has to remove the mark.

## Signal handlers

- **On the sending thread, before the loop's last check for the tool:** the file is given up and the tool is not called.
- **On the sending thread, during its tool call:** this is a `close()` from inside the handler (above). It waits for the other
  sends only, and the file is free although the call is not over.
- **From inside, or while waiting for, one of this thread's own journal operations:** `close()` returns at once. Of this
  thread's own operation, a save already being made is completed and no further one is begun (an operation that saves twice can
  so be left with the first only, and raises). Another thread's operation, which this one waits for, writes all it means to.
  Nothing that begins after the `close()` writes anything. The operation this thread is in then waits for the other sends as it
  ends, also where an error from the signal handler cut short its wait for the lock, and `FileJournal` gives up the file;
  `timeout` does not apply, and a Ctrl+C during that wait comes out of the operation. This holds for any code that runs
  there, not only a signal handler: a `close(timeout)` from `on_write` returns at once too, and the operation that called
  `on_write` then waits for the other sends however long they take.
- **While this thread is closing already:** the signal handler's `close()` returns at once, and the one under way goes on, with
  its own `timeout`; the handler's is not used, so a handler that must get out now has to raise. An error it raises, the one
  for a `timeout` that is NaN or no number among them, comes out of the one under way, and `close()` has to be called again.

**`close()` returns before the other sends have ended in these last two cases, and where one handler steps round another
(rule 3 above). In no other.**

## The two journals

`MemoryJournal` has a `close()` too, and it behaves as `FileJournal`'s does, so that code written and tried against one does
the same with the other. The difference is the file: a `FileJournal` can be opened again from its path, and for a
`MemoryJournal` a new one made from what `snapshot()`, `run_snapshot()` and `releases()` give stands in for that (the
releases as dictionaries, `dataclasses.asdict`). The tests that take `either` journal, or both classes,
hold them to this, among them `test_a_write_that_gets_the_lock_once_close_is_called_is_not_taken`,
`test_an_operation_that_has_the_lock_when_close_is_called_saves_all_it_means_to` and
`test_a_close_from_inside_an_operation_is_finished_as_that_operation_ends`.

## Not covered

- A caller that uses `dispatch()` and calls its tool itself, without `begin_send()` and `end_send()`, is not waited for.
- A handler that hands its call to another thread and returns before it is done.
- A send that a caller of `begin_send()` leaves under way on a thread that has ended (the loop never does): the thread's id
  can go to a new thread, on Linux at once, and a `close()` on that one does not wait for the send.
- A `close()` without a timeout from a thread that holds something a send needs: neither ever goes on. A handler that closes
  while it holds a client's lock that another writing tool takes is one; a handler that waits for a thread which is inside
  `close()` is another.
- Handlers of two journals that each close the other's journal with no timeout: each waits for the other's send. With a
  timeout, at least one is told `JournalBusy` and both go on.
- A `close()` between the loop's last check and the first line of the tool, from a signal handler or from a callback the
  runner asks there (`authorize`, the rate limiter): it returns, a `FileJournal`'s file is free, and the tool is still
  called. The entry is left open. A tool with `absence_is_final` can then be sent a second time by the next journal, when
  the request has no request id.
- A signal handler that closes and raises in the first or last instructions of an operation, where the journal can not finish
  the close there: it is finished as this thread's next operation ends, which then waits for the sends with no limit, or by
  `close()`, with its `timeout`.
- A signal handler's `close()` in the first instructions of `close()`, before it has got going: the handler's does its own
  waiting, with its own `timeout`, so the one under way can take longer than it was given.
- The last row of the table above.
- The process ending while a daemon thread is in a call, and exactly-once at the provider.

## What changed

| Before | Now |
|---|---|
| `MemoryJournal` had no `close()` | It has the same one as `FileJournal` |
| `MemoryJournal`'s operations took its lock | Each is a turn, as in `FileJournal`: one that gets the lock once `close()` is called writes nothing |
| `MemoryJournal._lock` was a lock | It locks nothing: each operation is a turn. A subclass method that held it to look and then write is no longer one step against the journal's own operations, and a lock of the subclass's own only keeps such methods apart from each other |
| `JournalBusy` was defined in `hermes_store` | Defined in `hermes_agent.journal`; `hermes_store` exports the same class |
| `close()` waited for a save under way only | It also waits for another thread's tool call |
| The file was free while another thread's call was running, so a second journal could send the write again | It is kept until the call ends, unless that handler closes the journal itself (the table above) |
| A call could be made after `close()` had returned | It can not (see "Not covered" for direct callers, signals and callbacks) |
| `close()` from inside a thread's own save gave the file up at once, and the save landed afterwards | The save finishes first |
| `reconcile()` took a write whose call was still running | Refused until the send ends |
| A call cut off by a Ctrl+C stayed `dispatched` until restart | `unknown_write` at once (`failed` if the tool was never reached). Either way it was marked as sent: its request id stays held and can not be released |

The file format is unchanged: a journal written by the earlier code opens in this one, and the other way round.

## Older tests this changed, and the promise that asks for it

| Test | Change | Why |
|---|---|---|
| `test_file_journal.py::test_only_a_turn_takes_the_lock_of_a_journal_on_disk` | `close` is checked to be `MemoryJournal`'s own, not a turn. The other operations are checked to be `MemoryJournal`'s own turns, where they were turns `FileJournal` made around them | Promise 2: `close()` waits for sends, which need the lock to end. Promise 1, for both journals: the turns are `MemoryJournal`'s now |
| `test_file_journal.py::test_a_close_during_the_save_of_a_send_does_not_let_the_write_go_twice` | The call no longer joins the thread that closes | Promise 2: that thread is waiting for this very call |
| `test_journal_faults.py`, five tests | `known_fault` marks removed; two `join(10)` are `join(2)` | Promises 2 and 3 are what they asked for |

**Not chosen: recording the result of a call that `close()` waited for** (promise 4). A run that starts after a write is
confirmed means it anew, so with the result recorded, a second journal would send the write again where today it finds it open
and does not. `test_a_close_during_the_save_of_a_send_does_not_let_the_write_go_twice` states that. Changing it is a separate
decision.
