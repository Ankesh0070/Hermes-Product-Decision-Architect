"""The journal on disk: what survives the process, what a damaged file does, and that a change that was not stored did not happen.
Offline; every file is in the test's own temporary folder."""
import _thread
import contextlib
import inspect
import json
import os
import signal
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
from test_write_truth import DONE, App, Store, put, use

from hermes_agent import Completion, Stop, WriteState
from hermes_agent.journal import JournalError, MemoryJournal
from hermes_store import FileJournal, JournalBusy, JournalCorrupt, file_journal

S = WriteState

# a process of its own: it writes one action, then waits to be killed, so nothing is closed or flushed on the way out
CHILD = """
import sys
from hermes_store import FileJournal
journal = FileJournal(sys.argv[1])
journal.open_run("run-1", principal_id="p")
entry = journal.request(intent_key="intent", run_id="run-1", principal_id="p", tool_name="put", operation="update", target="note a")
journal.dispatch(entry.action_id)
if sys.argv[2] != "dispatched":
    journal.settle(entry.action_id, sys.argv[2])
print(entry.action_id, entry.idempotency_key, flush=True)
sys.stdin.readline()
"""


def start(path, state):
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in sys.path if p), PYTHONDONTWRITEBYTECODE="1")
    child = subprocess.Popen([sys.executable, "-B", "-c", CHILD, str(path), state], stdin=subprocess.PIPE,
                             stdout=subprocess.PIPE, text=True, env=env)
    line = child.stdout.readline().split()
    return child, line


def kill(child):
    child.kill()
    child.communicate(timeout=30)


@pytest.mark.parametrize("state,after", [("dispatched", S.UNKNOWN_WRITE), (S.ACKNOWLEDGED_UNVERIFIED, S.ACKNOWLEDGED_UNVERIFIED),
                                         (S.UNKNOWN_WRITE, S.UNKNOWN_WRITE), (S.PARTIALLY_COMPLETED, S.PARTIALLY_COMPLETED)])
def test_a_killed_process_leaves_the_state_and_the_idempotency_key(tmp_path, state, after):
    path = tmp_path / "journal.json"
    child, (action_id, key) = start(path, state)
    try:
        with pytest.raises(JournalBusy):                       # one process holds a journal at a time
            FileJournal(path)
    finally:
        kill(child)
    with FileJournal(path) as journal:
        entry = journal.get(action_id)
        assert (entry.current_state, entry.idempotency_key, entry.intent_key) == (after, key, "intent")
        assert journal.open_actions("intent") == (entry,) and entry.reconciliation_required
        run = journal.run_record("run-1")
        assert (run.status, run.completion) == ("interrupted", Completion.UNKNOWN)


def test_a_new_journal_object_reads_back_exactly_what_was_written(tmp_path):
    path = tmp_path / "journal.json"
    app = App(use(put()), DONE, journal=FileJournal(path))
    assert app.run().completion == Completion.COMPLETED
    before = app.journal.snapshot(), app.journal.run_snapshot()
    app.journal.close()
    with FileJournal(path) as again:
        assert (again.snapshot(), again.run_snapshot()) == before
    assert [p.name for p in tmp_path.iterdir() if p.suffix == ".tmp"] == []


def test_after_a_restart_the_open_write_is_read_back_and_not_sent(tmp_path):
    path = tmp_path / "journal.json"
    store = Store(put="ack_lost", get="crash")
    with FileJournal(path) as journal:
        first = App(use(put()), DONE, store=store, journal=journal).run()
    assert first.completion == Completion.UNKNOWN and store.puts == [("a", "hello")]
    store.how_put, store.how_get = "ok", "ok"
    with FileJournal(path) as journal:
        second = App(use(put()), DONE, store=store, journal=journal).run()
    assert store.puts == [("a", "hello")] and store.gets == ["a", "a"]
    assert second.text == "Not sent by this run. A check just now shows it is in place: “note a”."


@pytest.mark.parametrize("broken", ["replace", "fsync"])
def test_a_change_that_is_not_stored_does_not_happen(tmp_path, monkeypatch, broken):
    path = tmp_path / "journal.json"
    with FileJournal(path) as journal:
        journal.open_run("r")
        entry = journal.request(intent_key="i", run_id="r", principal_id="p", tool_name="t", operation="t", target="t")
        before = path.read_bytes()

        def fail(*args, **kwargs):
            raise OSError("disk")

        monkeypatch.setattr(file_journal.os, broken, fail)
        with pytest.raises(OSError):
            journal.dispatch(entry.action_id)
        assert path.read_bytes() == before and journal.get(entry.action_id).current_state == S.REQUESTED
        assert sorted(p.name for p in tmp_path.iterdir()) == ["journal.json", "journal.json.lock"]


def test_the_data_is_on_disk_before_the_rename(tmp_path, monkeypatch):
    order = []
    real_sync, real_replace = os.fsync, os.replace
    monkeypatch.setattr(file_journal.os, "fsync", lambda n: (order.append("fsync"), real_sync(n))[1])
    monkeypatch.setattr(file_journal.os, "replace", lambda a, b: (order.append("replace"), real_replace(a, b))[1])
    with FileJournal(tmp_path / "journal.json") as journal:
        journal.open_run("r")
    assert order[:2] == ["fsync", "replace"]


def test_a_write_is_not_sent_when_the_disk_says_no(tmp_path, monkeypatch):
    app = App(use(put()), DONE, journal=FileJournal(tmp_path / "journal.json"))
    monkeypatch.setattr(file_journal.os, "replace", lambda a, b: (_ for _ in ()).throw(OSError("full")))
    result = app.run()
    assert app.store.puts == [] and result.stop == Stop.DONE and not result.ok
    app.journal.close()


def damaged(path):
    with FileJournal(path) as journal:
        journal.open_run("r")
        entry = journal.request(intent_key="i", run_id="r", principal_id="p", tool_name="t", operation="t", target="t")
        journal.dispatch(entry.action_id)
    return path.read_bytes()


def resigned(data, change):
    """The snapshot with `change` made to its body and the checksum made to match."""
    document = json.loads(data)
    change(document["body"])
    document["sha256"] = file_journal.hashlib.sha256(file_journal._canonical(document["body"])).hexdigest()
    return json.dumps(document).encode()


@pytest.mark.parametrize("damage", [
    lambda data: b"", lambda data: data[:len(data) // 2], lambda data: b"not json", lambda data: b"\xff\xfe",
    lambda data: b'{"results": [1, 2, 3]}',                                  # somebody else's file
    lambda data: data.replace(b'"dispatched"', b'"cancelled"'),             # changed without the checksum
    lambda data: resigned(data, lambda b: b["actions"][0].update(current_state="verified")),    # verified by nothing
    lambda data: resigned(data, lambda b: b["actions"][0].update(current_state="sure")),
    lambda data: resigned(data, lambda b: b["actions"].append(dict(b["actions"][0]))),
    lambda data: resigned(data, lambda b: b["runs"][0].pop("status")),
], ids=["empty", "cut", "text", "bytes", "other", "edited", "verified", "state", "twice", "field"])
def test_a_damaged_snapshot_stops_the_journal_and_is_left_as_it_is(tmp_path, damage):
    path = tmp_path / "journal.json"
    bad = damage(damaged(path))
    path.write_bytes(bad)
    with pytest.raises(JournalCorrupt) as caught:
        FileJournal(path)
    assert path.read_bytes() == bad and str(path) in str(caught.value)
    path.unlink()                                               # a person's decision, and the lock was given back
    FileJournal(path).close()


def test_a_closed_journal_takes_no_change(tmp_path):
    journal = FileJournal(tmp_path / "journal.json")
    journal.close()
    journal.close()
    with pytest.raises(JournalError, match="closed"):
        journal.open_run("r")


# ------------------------------------------------------------------------------------------ closing while something is saved
def held_save(journal, holding=b""):
    """The first save of `journal` whose file has `holding` in it stops just before it takes the old file's place."""
    saving, go_on = threading.Event(), threading.Event()

    def held(source, target):
        if not saving.is_set() and holding in Path(source).read_bytes():
            saving.set()
            go_on.wait(20)
        FileJournal._replace(source, target)

    journal._replace = held
    return saving, go_on


class Watched:
    """The journal's thread lock, noting that a thread had to wait for it."""

    def __init__(self, lock, moved):
        self.lock, self.moved, self.waited = lock, moved, False

    def acquire(self, blocking=True):
        if not self.lock.acquire(blocking=False):
            self.waited = True
            self.moved.set()
            self.lock.acquire()
        return True

    def release(self):
        self.lock.release()


def close_elsewhere(journal):
    """`journal.close()` on another thread. Comes back once that thread waits for the lock, or has returned without waiting:
    which of the two is the second thing given back. No time is guessed; the 20 seconds only stop a test that hangs."""
    moved = threading.Event()
    journal._turn_lock = watched = Watched(journal._turn_lock, moved)

    def close():
        journal.close()
        moved.set()

    thread = threading.Thread(target=close, daemon=True)
    thread.start()
    assert moved.wait(20)
    return thread, watched.waited


def test_close_waits_for_a_save_that_is_under_way(tmp_path):
    path = tmp_path / "journal.json"
    journal = FileJournal(path)
    journal.open_run("r")
    entry = journal.request(intent_key="i", run_id="r", principal_id="p", tool_name="t", operation="t", target="t")
    saving, go_on = held_save(journal)
    sender = threading.Thread(target=journal.dispatch, args=(entry.action_id,))
    sender.start()
    try:
        assert saving.wait(20)
        closer, waited = close_elsewhere(journal)
        assert waited
        with pytest.raises(JournalBusy):                       # the file is still this one's: the save is not done
            FileJournal(path).close()
    finally:
        go_on.set()
        sender.join(20)
    closer.join(20)
    with FileJournal(path) as again:
        assert again.get(entry.action_id).current_state == S.UNKNOWN_WRITE


def test_a_close_during_the_save_of_a_send_does_not_let_the_write_go_twice(tmp_path):
    path = tmp_path / "journal.json"
    first, early, closers, waiting = FileJournal(path), [], [], []

    class AnswersAfterTheClose(Store):
        def put(self, key, text):
            # close() now waits for this call (docs/JOURNAL_CLOSE_CONTRACT.md), so it can not be joined here as it was: it
            # has been called, which is what keeps the result from being saved, and it has not returned
            waiting.extend(thread.is_alive() for thread in closers)
            return super().put(key, text)

    store = AnswersAfterTheClose()
    saving, go_on = held_save(first, b'"current_state":"dispatched"')
    run = threading.Thread(target=App(use(put()), DONE, store=store, journal=first).run)
    run.start()
    try:
        assert saving.wait(20)
        closer, _waited = close_elsewhere(first)
        closers.append(closer)
        try:
            early.append(FileJournal(path))                    # only if the lock was given up under the save
        except JournalBusy:
            pass
    finally:
        go_on.set()
        run.join(20)
    closer.join(20)
    assert waiting == [True] and not closer.is_alive()
    with early[0] if early else FileJournal(path) as second:
        App(use(put()), DONE, store=store, journal=second).run()
    assert store.puts == [("a", "hello")]
    with FileJournal(path) as third:
        assert [r["dispatched_at"] is not None for r in third.snapshot()].count(True) == 1


def test_a_close_while_the_tool_is_running_does_not_wait_for_it_and_leaves_the_write_open(tmp_path):
    path = tmp_path / "journal.json"
    first, found = FileJournal(path), []

    class Closes(Store):
        def put(self, key, text):
            first.close()
            with FileJournal(path) as again:
                found.extend(r["current_state"] for r in again.snapshot())
            return super().put(key, text)

    store = Closes()
    App(use(put()), DONE, store=store, journal=first).run()
    assert found == ["unknown_write"] and store.puts == [("a", "hello")]


def a_sent_write(journal):
    """The id of a write on record as sent and not settled."""
    journal.open_run("r")
    entry = journal.request(intent_key="i", run_id="r", principal_id="p", tool_name="t", operation="t", target="t")
    journal.dispatch(entry.action_id)
    return entry.action_id


def test_a_save_that_holds_the_lock_before_close_does_is_not_refused(tmp_path):
    """The lock is taken and the save has not reached `_commit`. close() is called then: it waits, and the save goes through."""
    path = tmp_path / "journal.json"
    journal = FileJournal(path)
    action_id, said = a_sent_write(journal), []
    holding, go_on = threading.Event(), threading.Event()
    commit = journal._commit

    def not_yet_begun(*args, **kwargs):                 # under the journal's lock, before `_commit` has looked at anything
        holding.set()
        go_on.wait(20)
        commit(*args, **kwargs)

    journal._commit = not_yet_begun

    def claim():
        try:
            journal.claim(action_id, "x")
        except JournalError as error:
            said.append(str(error))

    thread = threading.Thread(target=claim)
    thread.start()
    try:
        assert holding.wait(20)
        closer, waited = close_elsewhere(journal)
        assert waited
    finally:
        go_on.set()
        thread.join(20)
    closer.join(20)
    assert said == [] and not closer.is_alive()
    with pytest.raises(JournalError, match="closed"):
        journal.claim(action_id, "late")
    with FileJournal(path) as again:
        assert again.get(action_id).user_visible_claim == "x"


class NotYet:
    """The journal's thread lock, holding back whoever comes to take it through this, just before it does."""

    def __init__(self, lock):
        self.lock, self.reached, self.go_on = lock, threading.Event(), threading.Event()

    def acquire(self, blocking=True):
        self.reached.set()
        self.go_on.wait(20)
        return self.lock.acquire()

    def release(self):
        self.lock.release()


def test_a_save_after_close_is_called_is_refused_though_close_does_not_have_the_lock_yet(tmp_path):
    path = tmp_path / "journal.json"
    journal = FileJournal(path)
    action_id = a_sent_write(journal)
    with pytest.raises(JournalError):
        journal.dispatch(action_id)                         # refused: what it noted goes with it all the same
    lock = journal._turn_lock
    journal._turn_lock = slow = NotYet(lock)
    closer = threading.Thread(target=journal.close, daemon=True)
    closer.start()
    try:
        assert slow.reached.wait(20)                        # close() is called and has not got the lock
        journal._turn_lock = lock                           # this thread takes it the ordinary way, ahead of close()
        with pytest.raises(JournalError, match="closed"):
            journal.claim(action_id, "late")
    finally:
        slow.go_on.set()
        closer.join(20)
    assert not closer.is_alive()
    with FileJournal(path) as again:
        assert again.get(action_id).user_visible_claim != "late"


def test_close_lets_both_saves_of_the_operation_that_holds_the_lock_finish(tmp_path):
    path = tmp_path / "journal.json"
    journal = FileJournal(path)
    action_id, said = a_sent_write(journal), []
    saving, go_on = held_save(journal)

    def reconcile():
        try:
            journal.reconcile(action_id, "failed", by="ann")        # two saves under one hold of the lock
        except JournalError as error:
            said.append(str(error))

    thread = threading.Thread(target=reconcile)
    thread.start()
    try:
        assert saving.wait(20)
        closer, waited = close_elsewhere(journal)
        assert waited
    finally:
        go_on.set()
        thread.join(20)
    closer.join(20)
    assert said == []
    with FileJournal(path) as again:
        assert again.get(action_id).current_state == S.FAILED


def test_close_ends_while_other_threads_go_on_saving_and_reading(tmp_path):
    """Nothing hangs and nothing is starved: once close() is called only the one that has the lock still saves, so close() gets
    it soon, though the others go on trying."""
    path = tmp_path / "journal.json"
    journal = FileJournal(path)
    action_id, closed, saved = a_sent_write(journal), threading.Event(), threading.Event()
    late = []

    def save(source, target):
        late.append(journal._close_called)                         # had close() been called when this save reached the disk?
        FileJournal._replace(source, target)
        saved.set()

    journal._replace = save

    def hammer(call):
        while not closed.is_set():
            try:
                call()                                      # refused calls are tried again on purpose
            except JournalError:
                pass

    calls = [lambda: journal.claim(action_id, "x")] * 8 + [lambda: journal.get(action_id)] * 4
    threads = [threading.Thread(target=hammer, args=(call,), daemon=True) for call in calls]
    for thread in threads:
        thread.start()
    assert saved.wait(20)
    closer = threading.Thread(target=journal.close, daemon=True)
    closer.start()
    closer.join(30)
    starved = closer.is_alive()                             # looked at while the others are still at it
    closed.set()
    for thread in threads:
        thread.join(30)
    closer.join(20)
    assert not starved and not closer.is_alive() and not any(thread.is_alive() for thread in threads)
    assert late.count(True) <= 1                            # once close() is called, only the one that had the lock
    FileJournal(path).close()


def test_a_save_that_fails_while_close_waits_still_lets_the_file_go(tmp_path):
    path = tmp_path / "journal.json"
    journal = FileJournal(path)
    action_id, said = a_sent_write(journal), []
    before = path.read_bytes()
    saving, go_on = threading.Event(), threading.Event()

    def fails(source, target):
        saving.set()
        go_on.wait(20)
        raise OSError("disk")

    journal._replace = fails

    def claim():
        try:
            journal.claim(action_id, "x")
        except OSError:
            said.append("OSError")

    thread = threading.Thread(target=claim)
    thread.start()
    try:
        assert saving.wait(20)
        closer, waited = close_elsewhere(journal)
        assert waited
    finally:
        go_on.set()
        thread.join(20)
    closer.join(20)
    assert said == ["OSError"] and path.read_bytes() == before and not list(tmp_path.glob("*.tmp"))
    FileJournal(path).close()


def test_two_closes_at_once_are_harmless(tmp_path):
    path = tmp_path / "journal.json"
    journal = FileJournal(path)
    action_id = a_sent_write(journal)
    saving, go_on = held_save(journal)
    thread = threading.Thread(target=journal.claim, args=(action_id, "x"))
    thread.start()
    try:
        assert saving.wait(20)
        first, _waited = close_elsewhere(journal)
        second = threading.Thread(target=journal.close, daemon=True)
        second.start()
    finally:
        go_on.set()
        thread.join(20)
    first.join(20)
    second.join(20)
    assert not first.is_alive() and not second.is_alive()
    FileJournal(path).close()


class Doors:
    """The journal's thread lock, running what a test left for a thread as that thread comes to take it."""

    def __init__(self, lock):
        self.lock, self.before = lock, {}

    def acquire(self, blocking=True):
        self.before.pop(threading.current_thread().name, lambda: None)()
        return self.lock.acquire()

    def release(self):
        self.lock.release()


def free(lock):
    """Whether another thread can take `lock` now."""
    took = []

    def look():
        if lock.acquire(blocking=False):
            took.append(True)
            lock.release()

    thread = threading.Thread(target=look)
    thread.start()
    thread.join(20)
    return took == [True]


def test_a_save_that_was_waiting_for_the_lock_when_close_was_called_is_refused(tmp_path):
    """The thread comes for the lock before close() is called and gets it afterwards, ahead of close(). What counts is when it
    got the lock, not when it asked for it."""
    path = tmp_path / "journal.json"
    journal = FileJournal(path)
    action_id, said = a_sent_write(journal), []
    waiting, closing, let_close = threading.Event(), threading.Event(), threading.Event()
    lock = journal._turn_lock
    doors = Doors(lock)

    def claim():
        try:
            journal.claim(action_id, "waited")
        except JournalError as error:
            said.append(str(error))

    def held_back():
        closing.set()
        let_close.wait(20)

    waiter = threading.Thread(target=claim, name="waiter", daemon=True)
    closer = threading.Thread(target=journal.close, name="closer", daemon=True)
    with lock:
        journal._turn_lock = doors
        doors.before.update(waiter=waiting.set, closer=held_back)
        waiter.start()
        assert waiting.wait(20)
        closer.start()
        assert closing.wait(20)                  # close() is called, and is kept from the lock until the waiter is done
    waiter.join(20)
    let_close.set()
    closer.join(20)
    assert said == ["the journal is closed"] and not closer.is_alive()
    with FileJournal(path) as again:
        assert again.get(action_id).user_visible_claim != "waited"


def test_close_lets_an_operation_that_calls_another_finish(tmp_path):
    """reserve() saves through request(). close() is called between the two: what the first one noted holds for both."""
    path = tmp_path / "journal.json"
    journal = FileJournal(path)
    journal.open_run("r")
    holding, go_on, said = threading.Event(), threading.Event(), []
    entries = journal.request_entries

    def held(request_key):                      # reserve() asks for these under the lock, before it calls request()
        holding.set()
        go_on.wait(20)
        return entries(request_key)

    journal.request_entries = held

    def reserve():
        try:
            journal.reserve(intent_key="i", run_id="r", principal_id="p", tool_name="t", operation="t", target="t")
        except JournalError as error:
            said.append(str(error))

    thread = threading.Thread(target=reserve)
    thread.start()
    try:
        assert holding.wait(20)
        closer, waited = close_elsewhere(journal)
        assert waited
    finally:
        go_on.set()
        thread.join(20)
    closer.join(20)
    assert said == []
    with FileJournal(path) as again:
        assert len(again.snapshot()) == 1


@pytest.mark.parametrize("operation", ["get", "claim"])
@pytest.mark.parametrize("send", ["signalled", "noted"])
def test_a_ctrl_c_while_waiting_for_the_lock_does_not_leave_it_held(tmp_path, send, operation):
    """Another thread has the lock when the Ctrl+C comes. Where the wait goes on, the interrupt is raised once the lock is had,
    and nothing may stand between that and giving it back. "noted" only marks the signal as come, so the wait goes on
    everywhere; "signalled" raises it, which on Windows from CPython 3.14 ends the wait."""
    press = {"signalled": lambda: signal.raise_signal(signal.SIGINT), "noted": _thread.interrupt_main}[send]
    path = tmp_path / "journal.json"
    journal = FileJournal(path)
    action_id = a_sent_write(journal)
    lock = journal._turn_lock
    held, calling = threading.Event(), threading.Event()

    def hold():
        with lock:
            held.set()
            calling.wait(20)
            time.sleep(0.2)                     # the main thread is waiting for the lock by now
            press()
            time.sleep(0.1)                     # still waiting, or let go by the interrupt

    wanted = [True]

    def interrupt(signum, frame):
        if wanted:                              # once the test is over, a late signal must not stop the whole run
            raise KeyboardInterrupt

    handler = signal.signal(signal.SIGINT, interrupt)       # with Ctrl+C ignored nothing would be raised
    holder = threading.Thread(target=hold, daemon=True)
    try:
        holder.start()
        assert held.wait(20)
        with pytest.raises(KeyboardInterrupt):
            calling.set()
            journal.get(action_id) if operation == "get" else journal.claim(action_id, "x")
        holder.join(20)
        assert free(lock)
    finally:
        wanted.clear()
        holder.join(20)
        signal.signal(signal.SIGINT, handler)
    journal.close()


def test_a_ctrl_c_as_an_operation_fails_leaves_nothing_held_or_noted(tmp_path):
    """CPython 3.10 handles a waiting signal before the first instruction of a `finally` that an error has reached, which would
    skip what the block is there to do. Later versions pass this without the two `try`s in `_turn`'s cleanups, so of the
    versions CI runs only 3.10 keeps those in place."""
    def fails(journal):
        max(filter(None, map(_thread.interrupt_main, (signal.SIGINT,))))     # one C call: the signal waits as this raises

    handler = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        with FileJournal(tmp_path / "journal.json") as journal:
            with pytest.raises(KeyboardInterrupt):
                file_journal._turn(fails)(journal)
            assert journal._turn_late is None
            assert free(journal._turn_lock)
    finally:
        signal.signal(signal.SIGINT, handler)


def test_only_a_turn_takes_the_lock_of_a_journal_on_disk(tmp_path):
    """The `with self._lock:` in MemoryJournal's operations takes nothing here, so it has nothing for an interrupt to leave held
    (CPython 3.14 can, with any `with`). Each of those operations is a turn instead."""
    with FileJournal(tmp_path / "journal.json") as journal:
        assert isinstance(journal._lock, contextlib.nullcontext)
    for name, value in vars(MemoryJournal).items():
        if name.startswith("_"):
            continue
        if name == "close":         # the one that must not be a turn: it waits for the sends, and they need the lock to end
            assert getattr(FileJournal, name) is value, name
            continue
        if inspect.isfunction(value):
            # a turn already on MemoryJournal (docs/JOURNAL_CLOSE_CONTRACT.md, one close() for both), and not replaced here
            assert getattr(FileJournal, name) is value and hasattr(value, "__wrapped__"), name
        else:
            assert not hasattr(value, "__get__"), name          # a property and the like would not be made a turn
