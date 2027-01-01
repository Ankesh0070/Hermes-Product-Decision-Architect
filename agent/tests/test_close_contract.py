"""docs/JOURNAL_CLOSE_CONTRACT.md, tried. Offline; every file is in the test's own folder. The 20 and 30 second limits only
stop a test that hangs; what a test counts on is an event, never how long a thread takes to get somewhere."""
import _thread
import contextlib
import dataclasses
import inspect
import signal
import sys
import threading
import time
import types

import pytest
from test_write_truth import DONE, App, Store, put, use

from hermes_agent import WriteState
from hermes_agent import journal as journal_module
from hermes_agent.journal import JournalError, MemoryJournal, Send
from hermes_agent.loop import Agent
from hermes_store import FileJournal, JournalBusy

S = WriteState
LOOKS = 10_000                                   # a close() that has looked this often whether it must still wait, waits


class Held(Store):
    """`put` of each key in `holds` reaches the service and comes back only when that key's event is set."""

    def __init__(self, *holds):
        super().__init__()
        self.reached = {key: threading.Event() for key in holds}
        self.go = {key: threading.Event() for key in holds}

    def put(self, key, text):
        result = super().put(key, text)
        if key in self.go and not self.reached[key].is_set():
            self.reached[key].set()
            self.go[key].wait(30)
        return result


def start(target, *args, name=None):
    thread = threading.Thread(target=target, args=args, name=name, daemon=True)
    thread.start()
    return thread


def ended(thread, seconds=20):
    thread.join(seconds)
    return not thread.is_alive()


def waits_in_close(monkeypatch, name):
    """An Event that is set once close() on the thread of that name is waiting for a send: it has gone to sleep LOOKS times.
    A close() that does not wait, or that gives up before then, never sets it. Until it is set, that thread's sleeps take no
    time and are put on the clock it reads: a close() that would give up after so many looks, or so many seconds, does so
    here and at once. For a close() without a timeout only."""
    waiting, looks, ahead = threading.Event(), [], [0.0]
    sleep_before, clock_before = journal_module.time.sleep, journal_module.time.monotonic

    def sleep(seconds):
        if threading.current_thread().name == name:
            looks.append(True)
            if len(looks) < LOOKS:
                ahead[0] += seconds
                return
            waiting.set()
        sleep_before(seconds)

    def monotonic():
        return clock_before() + (ahead[0] if threading.current_thread().name == name else 0.0)

    monkeypatch.setattr(journal_module, "time", types.SimpleNamespace(sleep=sleep, monotonic=monotonic))
    return waiting


def asks_for_the_lock(journal, name):
    """An Event that is set when the thread of that name asks for the journal's lock and is ready to wait for it. Only for a
    test in which another thread has the lock at that moment, and keeps it."""
    asking, lock = threading.Event(), journal._turn_lock

    class Watched:
        def acquire(self, blocking=True, timeout=-1):
            if blocking and threading.current_thread().name == name:
                asking.set()
            return lock.acquire(blocking, timeout)

        def release(self):
            lock.release()

    journal._turn_lock = Watched()
    return asking


def arrives(thread, event, seconds=20):
    """True once `event` is set and `thread` is still there. False as soon as the thread has ended, so that one which was to
    stop and wait, and did not, fails here."""
    deadline = time.monotonic() + seconds
    while thread.is_alive() and time.monotonic() < deadline:
        if event.wait(0.01):
            return thread.is_alive()
    return False


def send(journal, store, key="a", name=None, **app):
    """A run that writes one note, on its own thread."""
    return start(App(use(put(key)), DONE, journal=journal, store=store, **app).run, name=name)


def states(path):
    with FileJournal(path) as journal:
        return [(row["target"], row["current_state"]) for row in journal.snapshot()]


def busy(path):
    try:
        FileJournal(path).close()
    except JournalBusy:
        return True
    return False


@pytest.fixture
def path(tmp_path):
    return tmp_path / "journal.json"


@pytest.fixture(params=["memory", "file"])
def either(request, tmp_path):
    """What is not about the file holds for both journals."""
    journal = MemoryJournal() if request.param == "memory" else FileJournal(tmp_path / "journal.json")
    yield journal
    with contextlib.suppress(JournalError):
        journal.close(timeout=5)


def kept(journal):
    """Is the file still held? A MemoryJournal has none, so there is nothing to see."""
    return not isinstance(journal, FileJournal) or busy(journal.path)


def given_up(journal):
    return not isinstance(journal, FileJournal) or not busy(journal.path)


def reopened(journal):
    """What an application goes on with: the same file, or a MemoryJournal made from all that a file would hold."""
    if isinstance(journal, FileJournal):
        return FileJournal(journal.path)
    return MemoryJournal(tuple(journal.snapshot()), runs=tuple(journal.run_snapshot()),
                         releases=tuple(dataclasses.asdict(release) for release in journal.releases()))


def rows(journal):
    return [(row["target"], row["current_state"]) for row in journal.snapshot()]


def dozes_in(monkeypatch, name, dozing, wake=None):
    """Sets `dozing` when the thread of that name waits inside close(); with `wake`, keeps it there until that is set."""
    sleep_before = journal_module.time.sleep

    def sleep(seconds):
        if threading.current_thread().name == name:
            dozing.set()
            if wake is not None:
                wake.wait(30)
        sleep_before(seconds)

    monkeypatch.setattr(journal_module, "time", types.SimpleNamespace(sleep=sleep, monotonic=journal_module.time.monotonic))


# ------------------------------------------------------------------------------------------------ 2, 3, 4: it waits
def test_close_returns_only_when_another_threads_call_has_ended(either, monkeypatch):
    store = Held("a")
    sender = send(either, store)
    assert store.reached["a"].wait(30)
    waiting = waits_in_close(monkeypatch, "closer")
    closer = start(either.close, name="closer")
    try:
        assert arrives(closer, waiting) and kept(either)
    finally:
        store.go["a"].set()
    assert ended(closer) and ended(sender) and given_up(either)
    with reopened(either) as again:
        assert [state for _target, state in rows(again)] == [S.UNKNOWN_WRITE]          # the result was not saved
        App(use(put()), DONE, journal=again, store=store).run()
    assert store.puts == [("a", "hello")]


def test_once_close_is_called_no_new_write_is_sent(either, monkeypatch):
    store = Held("a")
    sender = send(either, store)
    assert store.reached["a"].wait(30)
    waiting = waits_in_close(monkeypatch, "closer")
    closer = start(either.close, name="closer")
    try:
        assert arrives(closer, waiting)
        assert ended(send(either, store, "b"))
        assert store.puts == [("a", "hello")]
    finally:
        store.go["a"].set()
    assert ended(closer) and ended(sender)


def test_a_send_begun_once_close_is_called_is_not_waited_for(either, monkeypatch):
    journal, store = either, Held("a")
    about_to_begin, closing, refused, finish = (threading.Event() for _ in range(4))
    begin, dispatch = journal.begin_send, journal.dispatch

    def begin_once_closing(mark, action_id):
        if threading.current_thread().name == "late":
            about_to_begin.set()
            closing.wait(30)
        begin(mark, action_id)

    def dispatch_then_stay(*args, **kwargs):
        try:
            return dispatch(*args, **kwargs)
        finally:
            if threading.current_thread().name == "late":
                refused.set()
                finish.wait(30)

    journal.begin_send, journal.dispatch = begin_once_closing, dispatch_then_stay
    one = send(journal, store, "a")
    assert store.reached["a"].wait(30)
    late = send(journal, store, "b", name="late")              # its entry is on record before close() is called
    assert about_to_begin.wait(30)
    waiting = waits_in_close(monkeypatch, "closer")
    closer = start(journal.close, name="closer")
    try:
        assert arrives(closer, waiting)
        closing.set()
        assert refused.wait(30)                                # its send began after that, and is not over
        store.go["a"].set()
        assert ended(closer) and late.is_alive()
    finally:
        closing.set()
        store.go["a"].set()
        finish.set()
    assert ended(late) and ended(one) and store.puts == [("a", "hello")]


def test_a_timeout_keeps_the_file_and_close_can_be_called_again(either):
    store = Held("a")
    sender = send(either, store)
    assert store.reached["a"].wait(30)
    try:
        with pytest.raises(JournalBusy, match="still under way"):
            either.close(timeout=0.1)
        assert kept(either)
        with pytest.raises(JournalError, match="closed"):
            either.open_run("r")
    finally:
        store.go["a"].set()
    assert ended(sender)
    either.close(timeout=20)
    assert given_up(either)


def test_a_ctrl_c_while_close_waits_comes_out_and_the_file_is_kept(either, monkeypatch):
    store = Held("a")
    sender = send(either, store)
    assert store.reached["a"].wait(30)

    def interrupted(_seconds):
        raise KeyboardInterrupt

    try:
        monkeypatch.setattr(journal_module, "time", types.SimpleNamespace(sleep=interrupted, monotonic=time.monotonic))
        with pytest.raises(KeyboardInterrupt):
            either.close()
        monkeypatch.undo()
        assert kept(either)
    finally:
        store.go["a"].set()
    assert ended(sender)
    either.close()
    assert given_up(either)


# ------------------------------------------------------------------------------------------------ 5: it never waits for itself
def test_a_handler_that_closes_waits_for_the_other_sends_only(either, monkeypatch):
    closed = []

    class Closes(Held):
        def put(self, key, text):
            if key == "b":
                either.close()
                closed.append(True)
            return super().put(key, text)

    store = Closes("a")
    one = send(either, store, "a")
    assert store.reached["a"].wait(30)
    waiting = waits_in_close(monkeypatch, "b")
    two = send(either, store, "b", name="b")
    try:
        assert arrives(two, waiting) and not closed and kept(either)
    finally:
        store.go["a"].set()
    assert ended(two) and ended(one) and closed


def test_a_handler_that_closes_with_a_timeout_does_not_wait_for_itself(either):
    closed = []

    class Closes(Store):
        def put(self, key, text):
            either.close(timeout=5)
            closed.append(True)
            return super().put(key, text)

    assert ended(send(either, Closes())) and closed and given_up(either)


def test_a_handler_whose_close_gave_up_is_still_waited_for(either, monkeypatch):
    """Its call is running again, so another handler that closes must not take it for one that is stopped in close(): the file
    would be given up, and the next journal could make this write a second time."""
    gave_up, go_on = threading.Event(), threading.Event()

    class Closes(Held):
        def put(self, key, text):
            if key == "b":
                with pytest.raises(JournalBusy):
                    either.close(timeout=0.1)
                gave_up.set()
                go_on.wait(30)                                       # this write has not been made yet
                return super().put(key, text)
            result = super().put(key, text)                          # "a" is held here, and then closes too
            either.close()
            return result

    store = Closes("a")
    waiting = waits_in_close(monkeypatch, "a")
    one = send(either, store, "a", name="a")
    assert store.reached["a"].wait(30)
    two = send(either, store, "b")
    assert gave_up.wait(30)
    store.go["a"].set()
    try:
        assert arrives(one, waiting) and kept(either)
    finally:
        go_on.set()
    assert ended(one) and ended(two) and given_up(either)


def test_a_handler_waiting_in_close_with_a_timeout_is_still_waited_for(either, monkeypatch):
    """It will not wait for good, so there is no deadlock to step round: it is a call under way like any other. Nor does it
    step round the one that waits for it: at its timeout it is told so."""
    dozing, wake, said = threading.Event(), threading.Event(), []
    dozes_in(monkeypatch, "b", dozing, wake)                         # "b" stays where it is, inside close(timeout=...)

    class Closes(Held):
        def put(self, key, text):
            if key == "b":
                try:
                    either.close(timeout=0.2)
                    said.append("b returned")
                except JournalBusy:
                    said.append("b busy")
                return super().put(key, text)
            result = super().put(key, text)
            either.close()
            said.append("a returned")
            return result

    store = Closes("a")
    waiting = waits_in_close(monkeypatch, "a")
    one = send(either, store, "a", name="a")
    assert store.reached["a"].wait(30)
    two = send(either, store, "b", name="b")
    try:
        assert dozing.wait(30)
        store.go["a"].set()
        assert arrives(one, waiting) and kept(either)
    finally:
        store.go["a"].set()
        wake.set()
    assert ended(one) and ended(two) and given_up(either)
    assert said == ["b busy", "a returned"] and sorted(store.puts) == [("a", "hello"), ("b", "hello")]


def test_a_thread_that_is_not_sending_waits_even_for_a_handler_that_is_in_close(either, monkeypatch):
    dozing, wake = threading.Event(), threading.Event()
    dozes_in(monkeypatch, "a", dozing, wake)                         # "a" stays where it is, inside close()

    class Closes(Held):
        def put(self, key, text):
            if key == "a":
                either.close()
            return super().put(key, text)

    store = Closes("b")
    two = send(either, store, "b")
    assert store.reached["b"].wait(30)
    one = send(either, store, "a", name="a")
    try:
        assert dozing.wait(30)
        store.go["b"].set()
        assert ended(two)
        waiting = waits_in_close(monkeypatch, "closer")
        closer = start(either.close, name="closer")                  # nothing of its own for "a" to wait for
        assert arrives(closer, waiting) and kept(either)
    finally:
        store.go["b"].set()
        wake.set()
    assert ended(one) and ended(closer) and given_up(either)


def test_a_close_from_inside_another_journals_save_is_not_put_off(tmp_path):
    one, other = FileJournal(tmp_path / "one.json"), FileJournal(tmp_path / "other.json")
    free = []

    def swap(source, target):
        other.close()
        free.append(not busy(tmp_path / "other.json"))
        FileJournal._replace(source, target)

    one._replace = swap
    one.open_run("r")
    assert free == [True]
    one.close()


def test_a_close_on_the_sending_thread_before_the_tool_means_no_call(either):
    store = Store()
    plain = either.dispatch

    def dispatch_then_close(*args, **kwargs):              # as a signal handler could, between the save and the call
        record = plain(*args, **kwargs)
        either.close()
        return record

    either.dispatch = dispatch_then_close
    result = App(use(put()), DONE, journal=either, store=store).run()
    assert store.puts == [] and not result.ok and given_up(either)
    with reopened(either) as again:                                      # marked as sent: nothing says it was not
        assert [state for _target, state in rows(again)] == [S.UNKNOWN_WRITE]


def close_at_once(journal, keys, limits=()):
    together, limit = threading.Barrier(len(keys)), dict(limits)

    class Closes(Store):
        def put(self, key, text):
            together.wait(20)
            journal.close(limit.get(key))
            return super().put(key, text)

    store = Closes()
    threads = [send(journal, store, key) for key in keys]
    assert all([ended(thread) for thread in threads])
    assert sorted(store.puts) == [(key, "hello") for key in keys] and given_up(journal)


def test_two_handlers_that_close_at_once_do_not_wait_for_each_other(either):
    close_at_once(either, "ab")


def test_three_handlers_that_close_at_once_do_not_wait_for_each_other(either):
    close_at_once(either, "abc")


@pytest.mark.parametrize("limits", [{"a": float("inf"), "b": float("inf")}, {"b": float("inf")}], ids=["both", "one"])
def test_an_infinite_timeout_is_no_timeout(either, limits):
    """Handlers step round each other only when they gave no limit, and no wait ends at infinity."""
    close_at_once(either, "ab", limits)


def test_a_timeout_that_is_not_a_number_is_refused_and_closes_nothing(either):
    under_way, said, store = a_send_on_another_thread(either), [], Store()

    def close():
        try:
            either.close(float("nan"))
            said.append("returned")
        except ValueError as error:
            said.append(str(error))

    try:
        assert ended(start(close)) and len(said) == 1 and "timeout" in said[0]
    finally:
        under_way.over = True
    App(use(put()), DONE, journal=either, store=store).run()
    assert store.puts == [("a", "hello")] and kept(either)                      # still open: it takes writes


def test_a_close_from_on_write_returns_at_once_and_dispatch_does_the_waiting(monkeypatch):
    """The journal's own hook is code inside its own operation: `timeout` does not apply, and the tool is not called."""
    returned, box = [], {}

    def on_write(row):
        if threading.current_thread().name == "closes" and row["current_state"] == S.DISPATCHED and not returned:
            box["journal"].close(timeout=0.1)
            returned.append(True)

    journal = box["journal"] = MemoryJournal(on_write=on_write)
    store = Held("a")
    one = send(journal, store, "a")
    assert store.reached["a"].wait(30)
    waiting = waits_in_close(monkeypatch, "closes")
    two = send(journal, store, "b", name="closes")
    try:
        assert arrives(two, waiting) and returned == [True]
    finally:
        store.go["a"].set()
    assert ended(one) and ended(two) and store.puts == [("a", "hello")]


class OnlyTheProtocol:
    """A journal of someone else's: what `ActionJournal` asks for, and no `begin_send`, `end_send` or `may_call`."""

    def __init__(self, journal):
        self.journal = journal

    def __getattr__(self, name):
        if name in ("begin_send", "end_send", "may_call"):
            raise AttributeError(name)
        return getattr(self.journal, name)


def test_a_journal_without_the_send_methods_still_has_a_cut_off_call_settled(either):
    class CtrlC(Store):
        def put(self, key, text):
            super().put(key, text)
            raise KeyboardInterrupt

    with pytest.raises(KeyboardInterrupt):
        App(use(put()), DONE, journal=OnlyTheProtocol(either), store=CtrlC()).run()
    assert rows(either) == [("note a", S.UNKNOWN_WRITE)]


def closing_from_inside_the_save(journal, returned):
    """The save of `dispatched` calls close() just before it swaps the file, as a signal handler could."""
    def swap(source, target):
        with open(source, "rb") as saved:
            sends = b'"current_state":"dispatched"' in saved.read()
        if sends and threading.current_thread().name == "closes" and not returned:
            journal.close()
            returned.append(True)
        FileJournal._replace(source, target)

    journal._replace = swap


def test_a_close_from_inside_its_own_save_returns_and_the_save_is_made(path):
    journal, store, returned = FileJournal(path), Store(), []
    closing_from_inside_the_save(journal, returned)
    thread = threading.Thread(target=App(use(put()), DONE, journal=journal, store=store).run, name="closes", daemon=True)
    thread.start()
    assert ended(thread) and returned and store.puts == []
    assert not busy(path) and [state for _target, state in states(path)] == [S.UNKNOWN_WRITE]


def test_a_close_from_inside_its_own_save_waits_for_the_others_once_the_save_is_done(path, monkeypatch):
    journal, store, returned = FileJournal(path), Held("a"), []
    closing_from_inside_the_save(journal, returned)
    one = send(journal, store, "a")
    assert store.reached["a"].wait(30)
    two = threading.Thread(target=App(use(put("b")), DONE, journal=journal, store=store).run, name="closes", daemon=True)
    waiting = waits_in_close(monkeypatch, "closes")
    two.start()
    try:
        assert arrives(two, waiting) and returned and busy(path)     # close() came back; dispatch() is doing the waiting
    finally:
        store.go["a"].set()
    assert ended(two) and ended(one)
    assert store.puts == [("a", "hello")] and not busy(path)


def test_after_a_close_from_inside_its_own_save_nothing_more_is_saved(path):
    journal, refused = FileJournal(path), []

    def swap(source, target):
        if not refused:
            journal.close()                                          # as a signal handler could, and then carry on
            with pytest.raises(JournalError, match="closed"):
                journal.open_run("late")
            refused.append(True)
        FileJournal._replace(source, target)

    journal._replace = swap
    journal.open_run("r")                                            # the save that was being made is made
    assert refused and not busy(path)
    with FileJournal(path) as again:
        assert [row["run_id"] for row in again.run_snapshot()] == ["r"]


def test_a_close_while_waiting_for_another_threads_operation_lets_that_one_save_all_it_means_to(path):
    journal = FileJournal(path)
    journal.open_run("r")
    entry = journal.request(intent_key="i", run_id="r", principal_id="p", tool_name="t", operation="t", target="t")
    saving, go_on, returned, settled = threading.Event(), threading.Event(), threading.Event(), []

    def held(source, target):
        if not saving.is_set():
            saving.set()
            go_on.wait(20)
        FileJournal._replace(source, target)

    class ClosesWhileWaiting:
        """The thread lock. A thread called "closes" runs close() as it begins to wait for it, as a signal handler could."""

        def __init__(self, lock):
            self.lock, self.done = lock, False

        def acquire(self, blocking=True):
            if blocking and not self.done and threading.current_thread().name == "closes":
                self.done = True
                journal.close()
                returned.set()
            return self.lock.acquire(blocking)

        def release(self):
            self.lock.release()

    journal._replace = held
    one = start(lambda: settled.append(journal.settle(entry.action_id, S.REFUSED, call_n=3)))       # two saves
    assert saving.wait(20)
    journal._turn_lock = ClosesWhileWaiting(journal._turn_lock)
    two = threading.Thread(target=journal.get, args=(entry.action_id,), name="closes", daemon=True)
    two.start()
    try:
        assert returned.wait(20) and busy(path)
    finally:
        go_on.set()
    assert ended(one) and ended(two) and settled and not busy(path)
    with FileJournal(path) as again:
        row = again.get(entry.action_id)
        assert (row.current_state, row.call_n) == (S.REFUSED, 3)


# ------------------------------------------------------------------------------------------------ from inside a write's handler
@pytest.mark.parametrize("timeout", [None, 5])
def test_a_handler_that_closes_gets_close_back_at_once(either, timeout):
    returned, results = [], []

    class Closes(Store):
        def put(self, key, text):
            either.close(timeout)
            either.close(timeout)                                    # asked again: harmless
            returned.append(given_up(either))
            return super().put(key, text)

    store = Closes()
    run = start(lambda: results.append(App(use(put()), DONE, journal=either, store=store).run()))
    assert ended(run) and returned == [True] and store.puts == [("a", "hello")]
    assert not results[0].ok and rows(either) == [("note a", S.DISPATCHED)]      # the result is not on record, nor claimed


def test_after_a_handler_closed_the_same_journal_sends_nothing_again(either):
    class Closes(Store):
        def put(self, key, text):
            either.close()
            return super().put(key, text)

    store = Closes()
    App(use(put()), use(put()), DONE, journal=either, store=store).run()         # the model asks for it twice
    App(use(put()), DONE, journal=either, store=store).run()
    App(use(put("b")), DONE, journal=either, store=store).run()
    assert store.puts == [("a", "hello")]


@pytest.mark.parametrize("final", [True, False], ids=["absence-is-final", "absence-is-not-final"])
def test_after_the_call_of_a_handler_that_closed_the_write_is_not_made_again(either, final):
    class Closes(Store):
        def put(self, key, text):
            either.close()
            return super().put(key, text)

    store = Closes()
    App(use(put()), DONE, journal=either, store=store, final=final).run()
    with reopened(either) as again:
        App(use(put()), DONE, journal=again, store=store, final=final).run()
    assert store.puts == [("a", "hello")]


def while_the_handler_is_still_running(journal, final):
    """A handler closes the journal before its write is made, and the same request is run on what is opened next."""
    class Closes(Store):
        rerun = False

        def put(self, key, text):
            if not self.rerun:
                self.rerun = True
                journal.close()
                with reopened(journal) as again:
                    App(use(put()), DONE, journal=again, store=self, final=final).run()
            return super().put(key, text)

    store = Closes()
    App(use(put()), DONE, journal=journal, store=store, final=final).run()
    assert store.rerun
    return store.puts


def test_while_a_handler_that_closed_still_runs_a_write_that_may_exist_is_not_sent(either):
    assert while_the_handler_is_still_running(either, final=False) == [("a", "hello")]


@pytest.mark.xfail(strict=True, raises=AssertionError,
                   reason="not covered: the file is free while the closing handler still runs, and final absence sends again")
def test_while_a_handler_that_closed_still_runs_final_absence_does_not_send_it_again(path):
    assert while_the_handler_is_still_running(FileJournal(path), final=True) == [("a", "hello")]


WRITES = {
    "open_run": lambda j, ids: j.open_run("new"),
    "close_run": lambda j, ids: j.close_run("live", stop="done"),
    "request": lambda j, ids: j.request(**wish("new", "live")),
    "reserve": lambda j, ids: j.reserve(**wish("new", "live")),
    "answered": lambda j, ids: j.answered(ids["asked"], "approved"),
    "dispatch": lambda j, ids: j.dispatch(ids["asked"]),
    "settle": lambda j, ids: j.settle(ids["asked"], S.REFUSED),
    "claim": lambda j, ids: j.claim(ids["asked"], "said"),
    "reconcile": lambda j, ids: j.reconcile(ids["sent"], S.VERIFIED, by="ops"),
    "release": lambda j, ids: j.release("k.t", request_id="k", generation=0, reason="user_cancelled", by="ops"),
    "confirm_not_sent": lambda j, ids: j.confirm_not_sent(ids["refused"], request_key="k.t", by="ops"),
}
READS = {"held_by_another_tenant", "request_entries", "carried", "get", "open_actions", "entries", "reservation", "releases",
         "run_record", "child_runs", "tree_entries", "snapshot", "run_snapshot"}


def wish(name, run_id, **more):
    return dict(intent_key=name, run_id=run_id, principal_id="p", tool_name="t", operation="t", target=name, **more)


def something_of_each_kind(journal):
    """One entry for every write in `WRITES` to work on."""
    journal.open_run("old")
    refused = journal.request(**wish("refused", "old", request_key="k.t")).action_id
    journal.settle(refused, S.REFUSED)
    journal.close_run("old", stop="done")
    journal.open_run("live")
    asked = journal.request(**wish("asked", "live")).action_id
    sent = journal.request(**wish("sent", "live")).action_id
    journal.dispatch(sent)
    return {"refused": refused, "asked": asked, "sent": sent}


def test_every_public_operation_of_a_journal_is_named_as_a_write_or_not():
    public = {name for name, value in vars(MemoryJournal).items() if not name.startswith("_") and inspect.isfunction(value)}
    assert public == set(WRITES) | READS | {"close", "begin_send", "end_send", "may_call"}


@pytest.mark.parametrize("operation", sorted(WRITES))
def test_each_write_is_taken_while_the_journal_is_open(either, operation):
    WRITES[operation](either, something_of_each_kind(either))               # or the next test would prove nothing


def test_once_close_has_returned_to_a_handler_nothing_more_is_written(either):
    ids, taken, at_close = something_of_each_kind(either), [], []

    def everything():
        return either.snapshot(), either.run_snapshot(), either.releases()

    class Closes(Store):
        def put(self, key, text):
            either.close()
            at_close.append(everything())
            for name, write in WRITES.items():
                try:
                    write(either, ids)
                    taken.append(name)
                except JournalError as error:
                    if "the journal is closed" not in str(error):
                        taken.append(f"{name}: {error}")
            return super().put(key, text)

    store = Closes()
    App(use(put()), DONE, journal=either, store=store).run()
    App(use(put("b")), DONE, journal=either, store=store).run()
    assert taken == [] and at_close == [everything()]
    assert store.puts == [("a", "hello")]
    with reopened(either) as again:
        assert len(again.snapshot()) == len(at_close[0][0])


def test_a_close_with_a_timeout_steps_round_no_one(either, monkeypatch):
    """The first handler waits in close() for the second. The second asks with a timeout: it is told the first is still under
    way, not that the journal is closed, and goes on."""
    second_in, waiting, said = threading.Event(), threading.Event(), []
    dozes_in(monkeypatch, "a", waiting)

    class Closes(Store):
        def put(self, key, text):
            if key == "a":
                second_in.wait(30)
                either.close()
                said.append("a returned")
            else:
                second_in.set()
                waiting.wait(30)
                try:
                    either.close(timeout=0.2)
                    said.append("b returned")
                except JournalBusy:
                    said.append("b busy")
            return super().put(key, text)

    store = Closes()
    threads = [send(either, store, name, name=name) for name in ("a", "b")]
    assert all([ended(thread) for thread in threads])
    assert said == ["b busy", "a returned"] and sorted(store.puts) == [("a", "hello"), ("b", "hello")]
    assert given_up(either)


def test_a_thread_the_handler_waits_for_needs_a_timeout(either):
    """That thread is not sending, so it waits for the handler's own call, which is waiting for it."""
    said = []

    class Closes(Store):
        def put(self, key, text):
            def close():
                try:
                    either.close(timeout=0.2)
                    said.append("returned")
                except JournalBusy:
                    said.append("busy")

            assert ended(start(close))
            return super().put(key, text)

    store = Closes()
    assert ended(send(either, store)) and said == ["busy"] and store.puts == [("a", "hello")]
    either.close()
    assert given_up(either)


@pytest.mark.parametrize("base", [MemoryJournal, FileJournal], ids=["memory", "file"])
def test_a_send_begun_before_close_has_the_lock_is_not_sent(path, base):
    """close() has been called and has not got to the lock yet. It will not wait for a send it did not admit."""
    closing, go_on = threading.Event(), threading.Event()

    class Slow(base):
        def _stop_saving(self, by):
            closing.set()
            go_on.wait(30)
            super()._stop_saving(by)

    journal, store = Slow() if base is MemoryJournal else Slow(path), Store()
    closer = start(journal.close)
    assert closing.wait(30)
    try:
        App(use(put()), DONE, journal=journal, store=store).run()
        assert store.puts == []
    finally:
        go_on.set()
    assert ended(closer) and given_up(journal)


def test_a_close_from_inside_a_memory_journals_own_operation_does_not_wait_there(monkeypatch):
    """As a signal handler could. Waiting with the journal's lock held would stop the very sends it waits for."""
    returned = []

    class Closes(MemoryJournal):
        def _commit(self, rows, runs, releases=None):
            sent = [row for row in rows.values() if row.current_state == S.DISPATCHED]
            if threading.current_thread().name == "closes" and len(sent) == 2 and not returned:
                self.close()
                returned.append(True)

    journal, store = Closes(), Held("a")
    one = send(journal, store, "a")
    assert store.reached["a"].wait(30)
    waiting = waits_in_close(monkeypatch, "closes")
    two = send(journal, store, "b", name="closes")
    try:
        assert arrives(two, waiting) and returned                    # close() came back; dispatch() is doing the waiting
        with pytest.raises(JournalError, match="closed"):
            journal.open_run("late")                                 # nothing is written once close() has been called
    finally:
        store.go["a"].set()
    assert ended(two) and ended(one) and store.puts == [("a", "hello")]
    assert ended(start(journal.close))


@pytest.mark.parametrize("base", [MemoryJournal, FileJournal], ids=["memory", "file"])
def test_a_write_that_gets_the_lock_once_close_is_called_is_not_taken(path, base):
    """close() has been called and is still on its way to the lock. A write that gets there first is refused all the same."""
    closing, go_on = threading.Event(), threading.Event()

    class Slow(base):
        def _stop_saving(self, by):
            closing.set()
            go_on.wait(30)
            super()._stop_saving(by)

    journal = Slow() if base is MemoryJournal else Slow(path)
    closer = start(journal.close)
    assert closing.wait(30)
    try:
        with pytest.raises(JournalError, match="closed"):
            journal.open_run("late")
    finally:
        go_on.set()
    assert ended(closer) and journal.run_snapshot() == [] and given_up(journal)


@pytest.mark.parametrize("base", [MemoryJournal, FileJournal], ids=["memory", "file"])
def test_an_operation_that_has_the_lock_when_close_is_called_saves_all_it_means_to(path, base):
    saving, go_on = threading.Event(), threading.Event()

    class Slow(base):
        def _commit(self, rows, runs, releases=None):
            if threading.current_thread().name == "settles" and not saving.is_set():
                saving.set()
                go_on.wait(30)
            super()._commit(rows, runs, releases)

    journal = Slow() if base is MemoryJournal else Slow(path)
    journal.open_run("r")
    action_id = journal.request(**wish("new", "r")).action_id
    settles = start(lambda: journal.settle(action_id, S.REFUSED, call_n=3), name="settles")       # two saves
    assert saving.wait(30)
    asking = asks_for_the_lock(journal, "closer")
    closer = start(journal.close, name="closer")
    try:
        assert arrives(closer, asking)
    finally:
        go_on.set()
    assert ended(settles) and ended(closer) and given_up(journal)
    with reopened(journal) as again:
        row = again.get(action_id)
        assert (row.current_state, row.call_n) == (S.REFUSED, 3)


@pytest.mark.parametrize("base", [MemoryJournal, FileJournal], ids=["memory", "file"])
def test_a_close_from_inside_an_operation_is_finished_as_that_operation_ends(path, base, monkeypatch):
    returned = []

    class Closes(base):
        def _commit(self, rows, runs, releases=None):
            super()._commit(rows, runs, releases)
            sent = [row for row in rows.values() if row.current_state == S.DISPATCHED]
            if threading.current_thread().name == "closes" and len(sent) == 2 and not returned:
                self.close()
                returned.append(True)

    journal, store = Closes() if base is MemoryJournal else Closes(path), Held("a")
    one = send(journal, store, "a")
    assert store.reached["a"].wait(30)
    waiting = waits_in_close(monkeypatch, "closes")
    two = send(journal, store, "b", name="closes")
    try:
        assert arrives(two, waiting) and returned and kept(journal)  # close() came back; the operation is doing the waiting
        with pytest.raises(JournalError, match="closed"):
            journal.open_run("late")
    finally:
        store.go["a"].set()
    assert ended(two) and ended(one) and store.puts == [("a", "hello")] and given_up(journal)


def test_a_handlers_close_times_out_while_another_handler_is_sending(either):
    told = []

    class Closes(Held):
        def put(self, key, text):
            if key == "b":
                with pytest.raises(JournalBusy, match="still under way"):
                    either.close(timeout=0.2)
                told.append(kept(either))
            return super().put(key, text)

    store = Closes("a")
    one = send(either, store, "a")
    assert store.reached["a"].wait(30)
    two = send(either, store, "b")
    try:
        assert ended(two) and told == [True] and one.is_alive()          # told, not stuck: "b" went on and ended
        for key in ("a", "b", "c"):                                      # the same writes again, and a new one
            assert ended(send(either, store, key))
        assert sorted(store.puts) == [("a", "hello"), ("b", "hello")]
        assert kept(either)                                              # so no other journal can send them either
    finally:
        store.go["a"].set()
    assert ended(one)
    either.close()
    assert given_up(either)
    with pytest.raises(JournalError, match="closed"):
        either.open_run("late")
    with reopened(either) as again:
        assert sorted(rows(again)) == [("note a", S.UNKNOWN_WRITE), ("note b", S.UNKNOWN_WRITE)]
        for key in "ab":
            App(use(put(key)), DONE, journal=again, store=store).run()
    assert sorted(store.puts) == [("a", "hello"), ("b", "hello")]


def test_a_handlers_close_returns_once_the_other_handler_is_done(either, monkeypatch):
    waiting, at_return = threading.Event(), []
    dozes_in(monkeypatch, "b", waiting)

    def everything():
        return either.snapshot(), either.run_snapshot()

    class Closes(Held):
        def put(self, key, text):
            if key == "b":
                either.close(timeout=20)
                at_return.append(everything())
            return super().put(key, text)

    store = Closes("a")
    one = send(either, store, "a")
    assert store.reached["a"].wait(30)
    two = send(either, store, "b", name="b")
    try:
        assert waiting.wait(30) and two.is_alive()
    finally:
        store.go["a"].set()
    assert ended(one) and ended(two)
    assert ended(send(either, store, "c"))
    assert at_return == [everything()] and sorted(store.puts) == [("a", "hello"), ("b", "hello")]


@pytest.mark.parametrize("kind", ["memory", "file"])
def test_handlers_that_close_each_others_journal_with_a_timeout_are_both_told_busy(tmp_path, kind):
    """Without a timeout these two wait for each other for good: docs/JOURNAL_CLOSE_CONTRACT.md, "Not covered"."""
    journals = {key: MemoryJournal() if kind == "memory" else FileJournal(tmp_path / f"{key}.json") for key in "ab"}
    both_in, both_told, told = threading.Barrier(2), threading.Barrier(2), []

    class Closes(Store):
        def put(self, key, text):
            both_in.wait(20)
            try:
                journals["b" if key == "a" else "a"].close(timeout=0.2)
                told.append("returned")
            except JournalBusy:
                told.append("busy")
            both_told.wait(20)                               # neither send ends before both have been told
            return super().put(key, text)

    store = Closes()
    threads = [send(journals[key], store, key) for key in "ab"]
    assert all([ended(thread) for thread in threads]) and told == ["busy", "busy"]
    assert sorted(store.puts) == [("a", "hello"), ("b", "hello")]
    for key, journal in journals.items():
        journal.close()                                      # nothing is under way now
        assert given_up(journal)
        with pytest.raises(JournalError, match="closed"):
            journal.open_run("late")
        with reopened(journal) as again:
            assert rows(again) == [(f"note {key}", S.UNKNOWN_WRITE)]
            App(use(put(key)), DONE, journal=again, store=store).run()
    assert sorted(store.puts) == [("a", "hello"), ("b", "hello")]


# ------------------------------------------------------------------------------------------------ a person and a cut-off call
@pytest.mark.parametrize("kind", ["memory", "file"])
def test_a_write_under_way_is_not_reconciled(path, kind):
    journal, store = MemoryJournal() if kind == "memory" else FileJournal(path), Held("a")
    store.how_get = "crash"                          # no read-back, so the write is still open when the send has ended
    sender = send(journal, store)
    assert store.reached["a"].wait(30)
    action_id = journal.snapshot()[0]["action_id"]
    try:
        with pytest.raises(JournalError, match="still under way"):
            journal.reconcile(action_id, S.FAILED, by="ops")
    finally:
        store.go["a"].set()
    assert ended(sender)
    assert journal.reconcile(action_id, S.FAILED, by="ops").current_state == S.FAILED


def test_a_call_cut_off_before_the_tool_is_failed_and_can_be_sent_again(either):
    store = Store()

    def cut_off(_send):
        raise KeyboardInterrupt

    either.may_call = cut_off                                     # after the save of `dispatched`, before the tool
    with pytest.raises(KeyboardInterrupt):
        App(use(put()), DONE, journal=either, store=store).run()
    assert store.puts == [] and either.snapshot()[0]["current_state"] == S.FAILED
    del either.may_call
    App(use(put()), DONE, journal=either, store=store).run()
    assert store.puts == [("a", "hello")]


SEND_PATH = (Agent._call_tool, Agent._call_once, Agent._cut_off, MemoryJournal.begin_send.__wrapped__,
             MemoryJournal.end_send.__wrapped__, MemoryJournal.may_call.__wrapped__)


def test_a_ctrl_c_at_any_line_of_a_send_leaves_nothing_under_way(tmp_path):
    """An interrupt at each line in turn, from before the send begins until after it has ended. After each, no entry is left as
    running, close() on another thread comes back, and the write is not made twice (unless it was confirmed, after which a
    new run means it anew). Two lines are left out: the store that ends a send, and the `try:` that guards it. A line event
    comes there, a signal is not looked for there, which is what `FileJournal`'s own cleanups count on too (see `_turn`)."""
    codes = {function.__code__ for function in SEND_PATH}
    source, first = inspect.getsourcelines(Agent._call_tool)
    ends = [first + n for n, line in enumerate(source) if line.strip().startswith("send.over = True")]
    assert len(ends) == 1 and source[ends[0] - first - 1].strip() == "try:"
    left_out = {ends[0] - 1, ends[0]}
    for stop in range(1, 1000):
        path, store, lines = tmp_path / f"journal-{stop}.json", Store(), []

        def watch(frame, event, arg):
            if frame.f_code not in codes:
                return None

            def line(frame, event, arg):
                if event == "line" and frame.f_lineno not in left_out:
                    lines.append(True)
                    if len(lines) == stop:
                        raise KeyboardInterrupt
                return line

            return line

        journal = FileJournal(path)
        before = sys.gettrace()
        sys.settrace(watch)
        try:
            with contextlib.suppress(KeyboardInterrupt):
                App(use(put()), DONE, journal=journal, store=store).run()
        finally:
            sys.settrace(before)
        assert S.DISPATCHED not in [row["current_state"] for row in journal.snapshot()], stop
        closer = start(journal.close, 10)
        assert ended(closer) and not busy(path), stop
        confirmed = S.VERIFIED in [state for _target, state in states(path)]
        with FileJournal(path) as again:
            App(use(put()), DONE, journal=again, store=store).run()
        assert len(store.puts) <= (2 if confirmed else 1), stop
        if len(lines) < stop:
            break
    assert len(lines) > 30 and len(lines) < stop                      # the sweep stepped through a send and past its end


def test_a_real_ctrl_c_in_the_tool_leaves_the_write_unknown_and_close_returns(path):
    handler = signal.signal(signal.SIGINT, signal.default_int_handler)
    try:
        journal = FileJournal(path)

        class Interrupted(Store):
            def put(self, key, text):
                super().put(key, text)
                _thread.interrupt_main()
                for _ in range(1000):
                    time.sleep(0.001)
                raise AssertionError("the interrupt did not arrive")

        with pytest.raises(KeyboardInterrupt):
            App(use(put()), DONE, journal=journal, store=Interrupted()).run()
        assert journal.snapshot()[0]["current_state"] == S.UNKNOWN_WRITE
        assert ended(start(journal.close, 10)) and not busy(path)
    finally:
        signal.signal(signal.SIGINT, handler)


# ------------------------------------------------------------------------------------------------ found by a review of the diff
BOTH = pytest.mark.parametrize("base", [MemoryJournal, FileJournal], ids=["memory", "file"])


def slow_to_save(base, path):
    """A journal of `base` whose save on the thread called "slow" stays under way, lock held, until `go_on` is set."""
    saving, go_on = threading.Event(), threading.Event()

    class Slow(base):
        def _commit(self, rows, runs, releases=None):
            if threading.current_thread().name == "slow" and not saving.is_set():
                saving.set()
                go_on.wait(30)
            super()._commit(rows, runs, releases)

    return Slow() if base is MemoryJournal else Slow(path), saving, go_on


def test_no_operation_takes_the_lock_a_second_time_with_a_with(either):
    """A `with` can be left holding its lock by a Ctrl+C (see `_turn`), and close() on another thread would not get it again.
    A turn has the real lock already, so what the operations take inside it is nothing."""
    assert isinstance(either._lock, contextlib.nullcontext)


@BOTH
def test_a_timeout_bounds_the_wait_for_an_operation_under_way_too(path, base):
    journal, saving, go_on = slow_to_save(base, path)
    slow = start(journal.open_run, "r", name="slow")
    assert saving.wait(20)
    told = []

    def close():
        with pytest.raises(JournalBusy, match="still under way"):
            journal.close(timeout=0.1)
        told.append(True)

    try:
        assert ended(start(close), 10) and told == [True] and kept(journal)
    finally:
        go_on.set()
    assert ended(slow) and [run["run_id"] for run in journal.run_snapshot()] == ["r"]      # it had the lock: saved whole
    assert ended(start(journal.close, 10)) and given_up(journal)


@BOTH
def test_a_close_is_finished_though_the_wait_it_was_called_from_is_cut_short(path, base):
    """A signal handler that closes and then raises, while this thread waits for the lock: the operation never begins."""
    journal, saving, go_on = slow_to_save(base, path)
    finishing = threading.Event()

    class ClosesAndRaises:
        def __init__(self, lock):
            self.lock, self.done = lock, False

        def acquire(self, blocking=True):
            if blocking and threading.current_thread().name == "closes":
                if not self.done:
                    self.done = True
                    journal.close()
                    raise KeyboardInterrupt
                finishing.set()                                      # the close, being finished, asks for the lock
            return self.lock.acquire(blocking)

        def release(self):
            self.lock.release()

    slow = start(journal.open_run, "r", name="slow")
    assert saving.wait(20)
    journal._turn_lock = ClosesAndRaises(journal._turn_lock)
    came_out = []

    def read():
        try:
            journal.get("missing")
        except KeyboardInterrupt:
            came_out.append(True)

    two = start(read, name="closes")
    try:
        assert arrives(two, finishing)                           # the close is being finished, as the interrupt leaves
    finally:
        go_on.set()
    assert ended(slow) and ended(two) and came_out == [True]
    assert journal._release_due is None and journal._closing and given_up(journal)


@BOTH
def test_only_the_thread_that_closed_from_inside_an_operation_finishes_that_close(path, base, monkeypatch):
    """It asked, and it waits. Another thread's operation ends as it would have, with a send still under way."""
    journal, saving, go_on = slow_to_save(base, path)
    store = Held("a")
    sender = send(journal, store)
    assert store.reached["a"].wait(30)
    returned = threading.Event()

    class ClosesWhileWaiting:
        def __init__(self, lock):
            self.lock, self.done = lock, False

        def acquire(self, blocking=True):
            if blocking and not self.done and threading.current_thread().name == "closes":
                self.done = True
                journal.close()
                returned.set()
            return self.lock.acquire(blocking)

        def release(self):
            self.lock.release()

    slow = start(journal.open_run, "r", name="slow")
    assert saving.wait(20)
    journal._turn_lock = ClosesWhileWaiting(journal._turn_lock)
    waiting = waits_in_close(monkeypatch, "closes")
    two = start(journal.get, "missing", name="closes")
    try:
        assert returned.wait(20)
        go_on.set()
        assert ended(slow, 10) and arrives(two, waiting)
    finally:
        go_on.set()
        store.go["a"].set()
    assert ended(two) and ended(sender) and given_up(journal)


@BOTH
def test_a_close_from_inside_a_nested_operation_is_finished_by_the_outermost_one(path, base, monkeypatch):
    """`dispatch` asks `open_actions`, which is an operation too. Finishing as that one ends, with the lock still held, would
    wait for sends that need the lock to end."""
    returned = []

    class Closes(base):
        def open_actions(self, intent_key):
            if threading.current_thread().name == "closes" and not returned and self._inside_own_operation():
                self.close()
                returned.append(True)
            return super().open_actions(intent_key)

    journal, store = Closes() if base is MemoryJournal else Closes(path), Held("a")
    one = send(journal, store, "a")
    assert store.reached["a"].wait(30)
    waiting = waits_in_close(monkeypatch, "closes")
    two = send(journal, store, "b", name="closes")
    try:
        assert arrives(two, waiting) and returned == [True]
    finally:
        store.go["a"].set()
    assert ended(one) and ended(two) and store.puts == [("a", "hello")] and given_up(journal)


def test_close_waits_for_the_read_back_of_a_send(either, monkeypatch):
    reading, go_on = threading.Event(), threading.Event()

    class ReadsSlowly(Store):
        def get(self, key):
            text = super().get(key)
            if self.puts and not reading.is_set():
                reading.set()
                go_on.wait(30)
            return text

    sender = send(either, ReadsSlowly())
    assert reading.wait(30)
    waiting = waits_in_close(monkeypatch, "closer")
    closer = start(either.close, name="closer")
    try:
        assert arrives(closer, waiting) and kept(either)
    finally:
        go_on.set()
    assert ended(closer) and ended(sender) and given_up(either)


@pytest.mark.parametrize("kind", ["memory", "file"])
def test_a_thread_stopped_in_another_journals_close_is_still_waited_for(tmp_path, kind, monkeypatch):
    """A handler steps round a thread that waits in close() of its own journal, and of no other: that one goes on."""
    journal, other = [MemoryJournal() if kind == "memory" else FileJournal(tmp_path / f"{name}.json") for name in "ab"]
    held, closing_other, returned = Held("c"), threading.Event(), threading.Event()

    class Closes(Store):
        def put(self, key, text):
            if key == "a":
                closing_other.set()
                other.close()
            else:
                journal.close()
                returned.set()
            return super().put(key, text)

    store = Closes()
    third = send(other, held, "c")
    assert held.reached["c"].wait(30)
    first, second = waits_in_close(monkeypatch, "a"), waits_in_close(monkeypatch, "b")
    one = send(journal, store, "a", name="a")
    assert closing_other.wait(30) and arrives(one, first)
    two = send(journal, store, "b", name="b")
    try:
        assert arrives(two, second) and not returned.is_set()
    finally:
        held.go["c"].set()
    assert ended(third) and ended(one) and ended(two) and returned.is_set()


class ClosesOnAcquire:
    """The thread lock of `journal`. `when(timeout)` says to call close() as the lock is asked for, as a signal handler could."""

    def __init__(self, journal, when):
        self.journal, self.lock, self.when = journal, journal._turn_lock, when

    def acquire(self, blocking=True, timeout=-1):
        if blocking and self.when(timeout):
            self.journal.close()
        return self.lock.acquire(blocking, timeout)

    def release(self):
        self.lock.release()


def a_send_on_another_thread(journal):
    """A send whose thread stays until it is over, as a real one's does. Once a thread has ended, its id may go to the next
    one started (on Linux it does at once), and the send would pass for that one's own."""
    under_way, begun = Send(), threading.Event()

    def sending():
        journal.begin_send(under_way, "x")
        begun.set()
        while not under_way.over:
            time.sleep(0.01)

    start(sending)
    assert begun.wait(20)
    return under_way


def closes_in_time(journal, seconds, then=lambda: None, told="still under way"):
    """close(timeout=`seconds`) on a thread called "closer", which is told JournalBusy. What `then` saw there."""
    seen = []

    def close():
        with pytest.raises(JournalBusy, match=told):
            journal.close(timeout=seconds)
        seen.append(then())

    return start(close, name="closer"), seen


def test_a_timeout_bounds_the_wait_to_give_the_file_up_too(path, monkeypatch):
    """The sends are over and another thread has the lock. A signal handler that closes meanwhile changes nothing."""
    journal = FileJournal(path)
    dozing, held, let_go = threading.Event(), threading.Event(), threading.Event()
    under_way, lock = a_send_on_another_thread(journal), journal._turn_lock
    dozes_in(monkeypatch, "closer", dozing)
    closer, seen = closes_in_time(journal, 5, lambda: journal._release_due, told="another operation")
    assert dozing.wait(20)                                       # it has the journal closing, and waits for the send

    def hold():
        with lock:
            held.set()
            let_go.wait(30)

    holder = start(hold)
    assert held.wait(20)
    journal._turn_lock = ClosesOnAcquire(journal, lambda timeout: timeout != -1
                                         and threading.current_thread().name == "closer")
    under_way.over = True
    try:
        assert ended(closer, 20) and seen == [None] and busy(path)
    finally:
        let_go.set()
    assert ended(holder) and ended(start(journal.close, 10)) and not busy(path)


def test_the_timeout_is_one_for_the_whole_of_close(either, monkeypatch):
    """What the wait for the lock has used is not there again for the wait for the sends. The clock is the test's own."""
    clock = [0.0]

    def sleep(seconds):
        clock[0] += seconds

    class Slow(ClosesOnAcquire):
        def acquire(self, blocking=True, timeout=-1):
            if timeout != -1:
                clock[0] += 8                                    # the lock took this long to get
            return self.lock.acquire(blocking, timeout)

    under_way, lock = a_send_on_another_thread(either), either._turn_lock
    monkeypatch.setattr(journal_module, "time", types.SimpleNamespace(monotonic=lambda: clock[0], sleep=sleep))
    either._turn_lock = Slow(either, None)
    closer, seen = closes_in_time(either, 10, lambda: clock[0])
    try:
        assert ended(closer) and len(seen) == 1 and seen[0] < 11          # 8 for the lock, 2 for the send: not 10 more
    finally:
        either._turn_lock, under_way.over = lock, True


def test_a_close_from_a_signal_handler_during_close_does_not_do_the_waiting_over(either, monkeypatch):
    """With no timeout of its own it would wait for good, and the timeout of the close() under way would mean nothing."""
    under_way, asked = a_send_on_another_thread(either), []

    def sleep(seconds):
        if threading.current_thread().name == "closer" and not asked:
            asked.append(True)
            either.close()
        time.sleep(seconds)

    monkeypatch.setattr(journal_module, "time", types.SimpleNamespace(sleep=sleep, monotonic=time.monotonic))
    closer, seen = closes_in_time(either, 0.5)
    try:
        assert ended(closer, 10) and len(seen) == 1 and asked == [True] and kept(either)
    finally:
        under_way.over = True


@BOTH
def test_a_close_asked_for_again_while_a_deferred_one_is_finished_leaves_nothing_behind(path, base, monkeypatch):
    """Two signals: one lands in an operation, one while that operation finishes the close. What the second one's handler
    raises comes out, and nothing is left for a later operation to wait in."""
    journal = MemoryJournal() if base is MemoryJournal else FileJournal(path)
    under_way, closed, asked, came = a_send_on_another_thread(journal), [], [], []

    def first(timeout):
        if closed or threading.current_thread().name != "reads":
            return False
        closed.append(True)
        return True

    def sleep(seconds):
        if threading.current_thread().name == "reads" and not asked:
            asked.append(True)
            journal.close()
            raise KeyboardInterrupt
        time.sleep(seconds)

    def read():
        try:
            journal.get("missing")
        except KeyboardInterrupt:
            came.append("interrupted")
        journal.snapshot()
        came.append(journal._release_due)

    monkeypatch.setattr(journal_module, "time", types.SimpleNamespace(sleep=sleep, monotonic=time.monotonic))
    journal._turn_lock = ClosesOnAcquire(journal, first)
    try:
        assert ended(start(read, name="reads"), 10) and came == ["interrupted", None] and kept(journal)
    finally:
        under_way.over = True
    assert ended(start(journal.close, 10)) and given_up(journal)


def test_a_close_left_half_done_does_not_take_the_timeout_from_the_next_close(either):
    """As a signal handler that closes and raises in the first instructions of an operation leaves it."""
    under_way, seen = a_send_on_another_thread(either), []

    def close():
        either._release_due = threading.get_ident()
        with pytest.raises(JournalBusy):
            either.close(timeout=0.2)
        seen.append(either._release_due)

    try:
        assert ended(start(close), 10) and seen == [None]
    finally:
        under_way.over = True


@pytest.mark.parametrize("timeout", [float("inf"), 10 ** 12], ids=["infinite", "huge"])
def test_a_timeout_longer_than_a_lock_can_wait_is_taken(either, timeout):
    either.close(timeout)
    assert given_up(either)


def test_a_send_that_is_over_is_no_longer_kept(either):
    App(use(put()), DONE, journal=either, store=Store()).run()
    assert either._sends == set()
