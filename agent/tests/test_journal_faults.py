"""Faults put into the action journal: a save that fails half way, a Ctrl+C, a process that dies, a call made back into the
journal, a `close()` or a person that gets in while a tool call is running. Offline; every file is in the test's own folder.

Each test says what has to hold, not how the journal is to see to it: refusing the call that gets in is as good as taking it
safely. A test marked `known_fault` states something that does not hold yet. The mark is strict, so a change that makes what
its test states hold turns the test red until the mark is taken off; and it takes only an AssertionError, so a test whose
fault was never put in (`FaultMissed`) is a failure, not the fault it was written for.

Most faults get in through the helpers below, a few through a patch of the test's own, and both reach inside `FileJournal`. The
comparisons read the file as it is laid out now; `test_with_no_fault_object_and_file_agree` fails when that is no longer so. A
journal stored differently needs the helpers looked at, not only the marks.
"""
import contextlib
import dataclasses
import faulthandler
import inspect
import itertools
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time

import pytest
from test_write_truth import DONE, App, Store, put, use

from hermes_agent import Stop, WriteState
from hermes_agent import journal as journal_module
from hermes_agent.journal import JournalError, MemoryJournal
from hermes_store import FileJournal, JournalBusy, file_journal

S = WriteState
KEY = "one.t"                                       # a request key: the request, then the tenant
READ_BACK = {"readback": "passed", "evidence": (("readback", "passed"),)}


class FaultMissed(Exception):
    """The test did not get its fault in where it means to. Not an AssertionError, so `known_fault` does not take it."""


def need(condition, what):
    if not condition:
        raise FaultMissed(what)


def known_fault(reason):
    return pytest.mark.xfail(strict=True, raises=AssertionError, reason=reason)


@pytest.fixture(autouse=True)
def a_hang_ends_the_run(capfd):
    """A journal that never lets go of its lock stops a test for good, and a run that never ends is not a red one. After three
    minutes in one test the process says where each thread is, and ends."""
    with capfd.disabled():
        terminal = os.dup(2)                        # past pytest's capture, where what is written would be lost
    faulthandler.dump_traceback_later(180, exit=True, file=terminal)
    try:
        yield
    finally:
        faulthandler.cancel_dump_traceback_later()
        os.close(terminal)


# ------------------------------------------------------------------------------------------------ how a fault gets in
def at_next_save(journal, before=None, after=None):
    """At the next save of a `FileJournal`: `before()` runs when the new file is written and not yet in place, `after()` when
    it has taken the old one's place. Once; a save made from inside either of them is an ordinary one."""
    need("_replace" in vars(FileJournal), "FileJournal no longer swaps its file in through _replace")
    fired = []

    def replace(source, target):
        del journal._replace
        fired.append(True)
        if before:
            before()
        FileJournal._replace(source, target)
        if after:
            after()

    journal._replace = replace
    return fired


def interrupted_at(stop, action, swapped, swallowed):
    """Run `action` with a KeyboardInterrupt raised at the `stop`th of these places in the journal's two modules, where CPython
    looks for a signal: as a function of theirs begins, and as a call their code made into C returns. False when there are
    fewer. Raising before any instruction at all would also report places a Ctrl+C can not reach. A generator's beginning is
    left out: closing one that was not run out begins it too, and what is raised there Python drops. `swapped` is added to
    when the swap of the file is one of the places: a sweep that never saw it did not step through the save. `swallowed` gets
    `stop` when nothing comes out of `action`: the Ctrl+C is then lost."""
    files, reached, raised = {journal_module.__file__, file_journal.__file__}, 0, []

    def watch(frame, event, arg):
        nonlocal reached
        if event not in ("call", "c_return") or frame.f_code.co_filename not in files:
            return
        if event == "call" and frame.f_code.co_flags & inspect.CO_GENERATOR:
            return
        if arg is os.replace:
            swapped.append(True)
        reached += 1
        if reached == stop:
            raised.append(True)
            raise KeyboardInterrupt

    before = sys.getprofile()
    sys.setprofile(watch)
    try:
        action()
        if raised:
            swallowed.append(stop)
    except BaseException:                           # what comes out need not be the KeyboardInterrupt: there is a test of that
        if not raised:
            raise
    finally:
        sys.setprofile(before)
    return bool(raised)


def came_out_of(act, *expected):
    """What `act()` raised of the `expected` types, or None."""
    try:
        act()
    except expected as raised:
        return raised
    return None


class SlowStore(Store):
    """The first `put` has reached the service and has its effect only when `go` is set."""

    def __init__(self):
        super().__init__()
        self.reached, self.go = threading.Event(), threading.Event()

    def put(self, key, text):
        if not self.reached.is_set():
            self.reached.set()
            self.go.wait(30)
        return super().put(key, text)


@contextlib.contextmanager
def a_call_under_way(journal, **app):
    """A run on another thread, stopped inside its tool call for as long as the block lasts."""
    store = SlowStore()
    sender = threading.Thread(target=lambda: App(use(put()), DONE, journal=journal, store=store, **app).run(), daemon=True)
    sender.start()
    try:
        need(store.reached.wait(30), "the tool was not reached")
        yield store
    finally:
        store.go.set()
        sender.join(30)
    need(not sender.is_alive(), "the first run did not end")


# ------------------------------------------------------------------------------------------------ object against file
def on_disk(path):
    """What the file holds, as written. Opening it instead would turn `dispatched` and `running` into something else."""
    if not path.exists():
        return [[], [], []]
    body = json.loads(path.read_bytes())["body"]
    return [body["actions"], body["runs"], body.get("releases", [])]


def in_memory(journal):
    releases = [dataclasses.asdict(r) for r in journal.releases()]
    return json.loads(json.dumps([journal.snapshot(), journal.run_snapshot(), releases]))


def state_on_file(path, action):
    return {row["action_id"]: row["current_state"] for row in on_disk(path)[0]}.get(action)


def can_be_had(path):
    """Is the file free for another journal?"""
    try:
        FileJournal(path).close()
    except JournalBusy:
        return False
    return True


# ------------------------------------------------------------------------------------------------ every operation that saves
def wish(run="r1", intent="I", **more):
    return {"intent_key": intent, "run_id": run, "principal_id": "u", "tool_name": "put", "operation": "update",
            "target": "note a", "owner_key": "me", **more}


def a_run(journal, run="r1", request=""):
    journal.open_run(run, principal_id="u", request_key=request, owner_key="me")


def written(journal, **more):
    a_run(journal, request=more.get("request_key", ""))
    return journal.request(**wish(**more)).action_id


def sent(journal, *then):
    action = written(journal)
    journal.dispatch(action)
    for state, what in then:
        journal.settle(action, state, **what)
    return action


def given_up(journal):
    """A write under a request id that was refused, in a run that has ended: it may be released."""
    action = written(journal, request_key=KEY)
    journal.settle(action, S.REFUSED, error_class="denied")
    journal.close_run("r1", stop=Stop.DONE)
    return action


# each makes a journal ready and gives back the one operation to try on it
def open_run(journal):
    return lambda: journal.open_run("r1")


def close_run(journal):
    a_run(journal)
    return lambda: journal.close_run("r1", stop=Stop.DONE)


def request(journal):
    a_run(journal)
    return lambda: journal.request(**wish())


def reserve(journal):
    a_run(journal, request=KEY)
    return lambda: journal.reserve(**wish(request_key=KEY))


def answered(journal):
    a_run(journal, request=KEY)
    action = journal.reserve(**wish(request_key=KEY)).action_id
    return lambda: journal.answered(action, "approved")


def dispatch(journal):
    action = written(journal)
    return lambda: journal.dispatch(action)


def settle_verified(journal):
    action = sent(journal, (S.ACKNOWLEDGED_UNVERIFIED, {}))
    return lambda: journal.settle(action, S.VERIFIED, **READ_BACK)


def settle_failed(journal):
    action = sent(journal)
    return lambda: journal.settle(action, S.FAILED)


def claim(journal):
    action = sent(journal, (S.ACKNOWLEDGED_UNVERIFIED, {}), (S.VERIFIED, READ_BACK))
    return lambda: journal.claim(action, "Done.")


def reconcile(journal):
    action = sent(journal, (S.UNKNOWN_WRITE, {}))
    return lambda: journal.reconcile(action, S.VERIFIED, by="ops")


def confirm_not_sent(journal):
    action = written(journal, request_key=KEY)
    journal.close_run("r1", stop=Stop.DONE)
    return lambda: journal.confirm_not_sent(action, request_key=KEY, by="ops")


def release(journal):
    given_up(journal)
    return lambda: journal.release(KEY, request_id="one", generation=0, reason="approval_denied", by="app")


OPERATIONS = (open_run, close_run, request, reserve, answered, dispatch, settle_verified, settle_failed, claim, reconcile,
              confirm_not_sent, release)
every_operation = pytest.mark.parametrize("operation", OPERATIONS, ids=lambda op: op.__name__)


@pytest.fixture(params=["memory", "file"])
def either(request, tmp_path):
    """Both journals have to keep the same promises."""
    if request.param == "memory":
        yield MemoryJournal()
    else:
        with FileJournal(tmp_path / "journal.json") as journal:
            yield journal


@pytest.fixture
def no_fsync(monkeypatch):
    """A sweep saves thousands of times, and what it tries is an interrupt, not a power cut."""
    monkeypatch.setattr(file_journal.os, "fsync", lambda _: None)


# ------------------------------------------------------------------------------------------------ a save that fails
@every_operation
def test_with_no_fault_object_and_file_agree(tmp_path, operation):
    """Holds today, and the comparisons below stand on it. With the file laid out another way, or kept somewhere else, this
    fails, where they would take the difference for the fault they were written for."""
    path = tmp_path / "journal.json"
    with FileJournal(path) as journal:
        operation(journal)()
        assert in_memory(journal) == on_disk(path)


@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
@every_operation
def test_an_error_before_the_new_file_is_in_place_changes_nothing(tmp_path, operation, error):
    """Holds today. An object updated ahead of its file fails here."""
    path = tmp_path / "journal.json"

    def fail():
        raise error("before the swap")

    with FileJournal(path) as journal:
        act = operation(journal)
        was = in_memory(journal)
        fired = at_next_save(journal, before=fail)
        came_out = came_out_of(act, error, JournalError)
        need(fired, "nothing was saved")
        assert in_memory(journal) == was and on_disk(path) == was
        assert error is OSError or isinstance(came_out, KeyboardInterrupt), "the Ctrl+C was swallowed"


@known_fault("the object is updated after the file is swapped in: an error in between leaves the two apart")
@pytest.mark.parametrize("error", [OSError, KeyboardInterrupt])
@every_operation
def test_an_error_after_the_new_file_is_in_place_leaves_object_and_file_agreeing(tmp_path, operation, error):
    """OSError: the folder can not be synced. KeyboardInterrupt: Ctrl+C. Either way the change is on disk."""
    path = tmp_path / "journal.json"

    def fail():
        raise error("after the swap")

    with FileJournal(path) as journal:
        act = operation(journal)
        fired = at_next_save(journal, after=fail)
        came_out = came_out_of(act, error, JournalError)
        need(fired, "nothing was saved")
        assert in_memory(journal) == on_disk(path)
        assert error is OSError or isinstance(came_out, KeyboardInterrupt), "the Ctrl+C was swallowed"


class FolderThatWillNotSync:
    """`os` as `file_journal` is to see it for one save: on any system the folder is synced after the swap, and that fails.
    The rest is the real `os`."""

    name = "posix"                                  # on Windows, which can not sync a folder, the journal does not try

    def __init__(self, folder):
        self.folder, self.handle, self.failed = folder, object(), False

    def __getattr__(self, attribute):
        return getattr(os, attribute)

    def open(self, path, *args, **kwargs):
        return self.handle if path == self.folder else os.open(path, *args, **kwargs)

    def fsync(self, number):
        if number is self.handle:
            self.failed = True
            raise OSError("the folder can not be synced")
        os.fsync(number)

    def close(self, number):
        if number is not self.handle:
            os.close(number)


@known_fault("the folder is synced after the swap, and the object is updated after that")
@pytest.mark.parametrize("operation", (request, close_run, release), ids=lambda op: op.__name__)     # one per way of updating
def test_a_folder_that_will_not_sync_leaves_object_and_file_agreeing(tmp_path, monkeypatch, operation):
    """The error comes from the journal's own save, not from `_replace`: handling only what comes out of that is not enough."""
    path = tmp_path / "journal.json"
    with FileJournal(path) as journal:
        act = operation(journal)
        seen = FolderThatWillNotSync(os.path.dirname(journal.path))
        with monkeypatch.context() as patched:
            patched.setattr(file_journal, "os", seen)
            with contextlib.suppress(OSError, JournalError):
                act()
        need(seen.failed, "the folder was not synced")
        assert in_memory(journal) == on_disk(path)


@known_fault("a Ctrl+C after the file is swapped in leaves the object behind the file")
@every_operation
def test_a_ctrl_c_anywhere_leaves_object_and_file_agreeing(tmp_path, operation, no_fsync):
    apart, swapped, swallowed = [], [], []
    for stop in itertools.count(1):
        path = tmp_path / f"{stop}.json"
        with FileJournal(path) as journal:
            if not interrupted_at(stop, operation(journal), swapped, swallowed):
                break
            if in_memory(journal) != on_disk(path):
                apart.append(stop)
    need(stop > 10 and swapped, "the save was not stepped through")
    assert not apart, f"apart after an interrupt at {len(apart)} of {stop - 1} places, the first at {apart[0]}"
    assert not swallowed, f"the Ctrl+C was swallowed at places {swallowed}"


@every_operation
def test_a_ctrl_c_anywhere_leaves_a_journal_that_goes_on_and_opens(tmp_path, operation, no_fsync):
    """Holds today: the interrupt comes out, no lock stays held, the next change is taken, a file that was there is still
    there, and it can be opened."""
    swapped, swallowed = [], []
    for stop in itertools.count(1):
        path = tmp_path / f"{stop}.json"
        with FileJournal(path) as journal:
            act = operation(journal)
            was_there = path.exists()
            if not interrupted_at(stop, act, swapped, swallowed):
                break
            assert not swallowed, f"the Ctrl+C at place {stop} was swallowed"
            assert path.exists() or not was_there, f"an interrupt at place {stop} left no file: it reads as an empty journal"
            if path.exists():               # as the interrupt left it, on a copy: the next save would put a torn file right
                FileJournal(shutil.copyfile(path, tmp_path / f"{stop}.left.json")).close()
            failed = []

            def go_on():
                try:
                    journal.open_run("afterwards")
                except BaseException as error:                          # noqa: BLE001 - handed to the test's thread
                    failed.append(error)

            other = threading.Thread(target=go_on, daemon=True)         # another thread: an RLock lets its holder in again
            other.start()
            other.join(20)
            assert not other.is_alive() and not failed, (stop, failed)
        FileJournal(path).close()
    need(stop > 10 and swapped, "the save was not stepped through")


@known_fault("a Ctrl+C before the new file is wrapped leaves its descriptor open; on Windows the clean-up then fails, and "
             "what comes out is a PermissionError, which the loop takes for a save that failed")
def test_a_ctrl_c_before_the_new_file_is_wrapped_stays_a_ctrl_c_and_leaves_nothing_open(tmp_path, monkeypatch):
    made, came_out, make = [], None, tempfile.mkstemp

    def noted(*args, **kwargs):
        made.append(make(*args, **kwargs))
        return made[-1]

    def pressed(*args, **kwargs):
        raise KeyboardInterrupt

    with FileJournal(tmp_path / "journal.json") as journal:
        with monkeypatch.context() as patched:
            patched.setattr(file_journal.tempfile, "mkstemp", noted)
            patched.setattr(file_journal.os, "fdopen", pressed)
            try:
                journal.open_run("r1")
            except BaseException as error:                              # noqa: BLE001 - its type is what is checked
                came_out = type(error)
    need(made and came_out, "the save was not interrupted")
    try:
        os.close(made[0][0])                        # closes it if it was left open, so that the test's folder can go
        left_open = True
    except OSError:
        left_open = False
    assert (came_out, left_open) == (KeyboardInterrupt, False)


CHILD = """
import json, os, pathlib, sys
import test_journal_faults as faults
from hermes_store import FileJournal
path = pathlib.Path(sys.argv[1])
journal = FileJournal(path)
act = getattr(faults, sys.argv[2])(journal)
print(json.dumps(faults.on_disk(path)), flush=True)
faults.at_next_save(journal, **{sys.argv[3]: lambda: os._exit(7)})
act()
"""


@pytest.mark.parametrize("when", ["before", "after"])
@every_operation
def test_a_process_that_dies_in_a_save_leaves_the_old_file_or_the_new_one(tmp_path, operation, when):
    """Holds today. `os._exit`: nothing is closed, flushed or cleaned up on the way out."""
    path = tmp_path / "journal.json"
    env = dict(os.environ, PYTHONPATH=os.pathsep.join(p for p in sys.path if p), PYTHONDONTWRITEBYTECODE="1")
    child = subprocess.run([sys.executable, "-B", "-c", CHILD, str(path), operation.__name__, when], capture_output=True,
                           text=True, env=env, timeout=120)
    need(child.returncode == 7, f"the child did not die in its save: {child.returncode} {child.stderr[-400:]}")
    old = json.loads(child.stdout)
    assert (on_disk(path) == old) is (when == "before")
    FileJournal(path).close()


# ------------------------------------------------------------------------------------------------ a call back into the journal
def two_wishes(journal, second_intent):
    a_run(journal)
    a_run(journal, "r2")
    one = journal.request(**wish()).action_id
    return one, journal.request(**wish("r2", second_intent)).action_id


@known_fault("on_write runs before the change counts, and the lock lets the same thread back in")
def test_the_on_write_hook_can_not_open_a_second_send_of_one_intent():
    nested, ids, told = [], [], []                  # `told`: the sends whose caller goes on to call its tool

    def hook(row):
        if row["current_state"] == S.DISPATCHED and row["run_id"] == "r1" and not nested:
            nested.append(True)
            with contextlib.suppress(JournalError):
                journal.dispatch(ids[1])
                told.append(ids[1])

    journal = MemoryJournal(on_write=hook)
    ids.extend(two_wishes(journal, "I"))
    with contextlib.suppress(JournalError):
        journal.dispatch(ids[0])
        told.append(ids[0])
    need(nested, "the hook did not run")
    assert len(told) == 1, told                     # two calls, whatever the journal holds
    assert [entry.action_id for entry in journal.open_actions("I")] == told


@known_fault("the save that is under way was built before the nested one, and takes its place")
def test_a_change_made_from_inside_a_save_is_not_undone_by_that_save(tmp_path):
    """A signal handler runs on the thread it interrupts, and can do this. Here the call is made from the save itself."""
    path = tmp_path / "journal.json"
    with FileJournal(path) as journal:
        one, other = two_wishes(journal, "J")
        journal.dispatch(other)
        taken = []

        def nested():
            with contextlib.suppress(JournalError):
                journal.settle(other, S.FAILED)
                taken.append(True)

        fired = at_next_save(journal, before=nested)
        returned = []
        with contextlib.suppress(JournalError):
            journal.dispatch(one)
            returned.append(True)
        need(fired, "nothing was saved")
        assert in_memory(journal) == on_disk(path)
        assert not taken or journal.get(other).current_state == S.FAILED        # both can agree on having lost it
        assert not returned or state_on_file(path, one) == S.DISPATCHED         # or the outer one, and its tool is called


@known_fault("a write sent from inside another save is not in the file that save puts in place")
def test_a_write_sent_from_inside_a_save_is_on_record_once_dispatch_returns(tmp_path):
    path = tmp_path / "journal.json"
    with FileJournal(path) as journal:
        a_run(journal)
        a_run(journal, "r2")
        one = journal.request(**wish()).action_id
        went, early = [], []

        def nested():
            with contextlib.suppress(JournalError):
                other = journal.request(**wish("r2", "J")).action_id
                journal.dispatch(other)
                went.append(other)                  # from here the tool is called, so the file has to hold it now
                if state_on_file(path, other) != S.DISPATCHED:
                    early.append(other)             # a save still to come is too late

        fired = at_next_save(journal, before=nested)
        with contextlib.suppress(JournalError):
            journal.dispatch(one)
            went.append(one)                        # as is this one, which has to be on record too
        need(fired, "nothing was saved")
        assert not early, "dispatch returned with nothing on file"
        assert all(state_on_file(path, action) == S.DISPATCHED for action in went)


# ------------------------------------------------------------------------------------------------ close()
# What close() owes a send that is under way is not settled. `test_no_tool_call_is_made_once_close_has_returned` states one
# answer: no call once close() has returned. Two tests in test_file_journal.py bear on how that can be met:
#     test_a_close_during_the_save_of_a_send_does_not_let_the_write_go_twice
#     test_a_close_while_the_tool_is_running_does_not_wait_for_it_and_leaves_the_write_open
# A close() that refuses during a send passes the test here and fails both. One that waits need not fail them. Tried with a
# close() that does what today's does, but gives up the file lock only once another thread's send is over: both passed, the
# first only after its 20 s join gave up. The call's result is then not saved, so the entry stays `dispatched`, and the loop
# has to say when a send starts and ends. A close() that lets the result be saved before it takes effect fails the first,
# which counts on the write being left open. The second closes from inside the tool, on the sending thread itself, which a
# close() can not wait for.
@known_fault("close() called from inside a thread's own save gives the file up, and the save lands afterwards")
def test_a_journal_that_has_given_its_file_up_writes_nothing_more(tmp_path):
    """A `close()` that returns has given the file up, or does so once the save it was called from is done."""
    path, closed, taken, returned = tmp_path / "journal.json", [], [], []
    with FileJournal(path) as journal:
        a_run(journal)
        action = journal.request(**wish()).action_id

        def close_and_let_another_in():
            try:
                journal.close()
                closed.append(True)
                with FileJournal(path) as other:
                    other.open_run("other-run")
            except JournalError:                    # refused, or put off: the file is still this one's
                return
            taken.append(True)

        fired = at_next_save(journal, before=close_and_let_another_in)
        with contextlib.suppress(JournalError):
            journal.dispatch(action)
            returned.append(True)
        need(fired, "nothing was saved")
        assert not closed or can_be_had(path)       # a close() that does nothing has not closed
    assert not taken or "other-run" in {row["run_id"] for row in on_disk(path)[1]}
    assert not returned or state_on_file(path, action) == S.DISPATCHED         # or the tool is called with no record


@known_fault("close() between the save of `dispatched` and the call returns, and the call is made all the same")
def test_no_tool_call_is_made_once_close_has_returned(tmp_path):
    """A `close()` that returns having only put the closing off has returned all the same."""
    asked, closed, late = [], [], []

    class Noting(Store):
        def put(self, key, text):
            late.append(bool(closed))               # whether close() had returned by the time of this call
            return super().put(key, text)

    journal = FileJournal(tmp_path / "journal.json")
    plain = journal.dispatch

    def close():
        with contextlib.suppress(JournalError):     # refused while a send is under way: that is as good
            journal.close()
            closed.append(True)

    closer = threading.Thread(target=close, daemon=True)    # not the sender: a close() that waits for the call has to be able to

    def dispatch_then_close(*args, **kwargs):
        record = plain(*args, **kwargs)
        if not asked:
            asked.append(True)
            closer.start()
            closer.join(10)
        return record

    journal.dispatch = dispatch_then_close
    try:
        App(use(put()), DONE, journal=journal, store=Noting()).run()
        need(asked, "nothing was dispatched")
        closer.join(30)
        need(not closer.is_alive(), "close() did not return")
    finally:
        if not closer.is_alive():               # one that never came back has the lock, and another would wait for it too
            journal.close()
    assert True not in late


@pytest.mark.parametrize("final", [
    pytest.param(True, marks=known_fault(
        "close() does not wait for the call and the next journal reads the write as left behind. A tool that declares "
        "absence final is then sent again, though its first write is still on the way")),
    False], ids=["absence-is-final", "absence-is-not-final"])
def test_closing_a_journal_during_a_call_does_not_let_the_write_be_made_twice(tmp_path, final):
    path = tmp_path / "journal.json"
    first = FileJournal(path)

    def close():
        with contextlib.suppress(JournalError):
            first.close()

    with a_call_under_way(first, final=final) as store:
        closer = threading.Thread(target=close, daemon=True)
        closer.start()
        closer.join(10)                             # a close() that waits for the call is still waiting, and holds the file
        with contextlib.suppress(JournalBusy):
            with FileJournal(path) as second:
                App(use(put()), DONE, journal=second, store=store, final=final).run()
    closer.join(30)
    need(not closer.is_alive(), "close() did not return")
    again = threading.Thread(target=close, daemon=True)     # the call is over: a close() that was refused is taken now
    again.start()
    again.join(30)
    need(not again.is_alive(), "close() did not return")
    FileJournal(path).close()       # it can be had again: a file that is never given up would keep the second journal out too
    assert len(store.puts) == 1, store.puts


# ------------------------------------------------------------------------------------------------ others who get in
@known_fault("a write on record as `dispatched` can be closed as failed by a person while its call is still running")
def test_a_finding_about_a_running_call_does_not_let_the_write_be_made_twice(either):
    with a_call_under_way(either) as store:
        action = either.snapshot()[0]["action_id"]
        with contextlib.suppress(JournalError):
            either.reconcile(action, S.FAILED, by="ops")
        App(use(put()), DONE, journal=either, store=store).run()
    assert len(store.puts) == 1, store.puts


class CutOff(Store):
    """The service does the write, and Ctrl+C comes before the reply. Once: a second call is answered and shows in `puts`, where
    a second interrupt would end the whole test run instead of failing the test that found it."""

    def put(self, key, text):
        result = super().put(key, text)
        if len(self.puts) == 1:
            raise KeyboardInterrupt
        return result


def cut_off_run(journal):
    store = CutOff()
    with contextlib.suppress(KeyboardInterrupt):
        App(use(put()), DONE, journal=journal, store=store).run()
    need(store.puts and journal.snapshot(), "the call was not cut off")
    return store


@known_fault("nothing marks a call that was cut off: the entry says it is running until the journal is opened again")
def test_a_call_cut_off_by_ctrl_c_is_not_left_on_record_as_running(either):
    cut_off_run(either)
    assert either.snapshot()[0]["current_state"] in (S.UNKNOWN_WRITE, S.RECONCILIATION_REQUIRED, S.VERIFIED)   # not `failed`


def test_a_call_cut_off_by_ctrl_c_is_not_made_again(either):
    """Holds today, and has to go on holding once the entry no longer says `dispatched`."""
    store = cut_off_run(either)
    App(use(put()), DONE, journal=either, store=store).run()
    assert len(store.puts) == 1, store.puts


@known_fault("request() and dispatch() do not look at the run they are asked for")
def test_no_write_is_sent_for_a_run_that_has_ended(either):
    """Asked for before the run ended or after it: it is the send that must not happen."""
    either.open_run("r1")
    early = either.request(**wish(intent="early")).action_id
    either.close_run("r1", stop=Stop.DONE)
    taken = []
    for when, ask in (("early", lambda: early), ("late", lambda: either.request(**wish(intent="late")).action_id)):
        with contextlib.suppress(JournalError):
            either.dispatch(ask())
            taken.append(when)
    assert not taken


@pytest.mark.parametrize("kind", ["memory", "file"])
def test_of_many_threads_that_want_one_intent_one_sends(tmp_path, kind):
    """Holds today. In memory a save takes no time, and threads with no lock would still go one at a time: the hook, which
    runs between the check and the change, holds each of them up there."""
    def slow(row):
        if row["current_state"] == S.DISPATCHED:
            time.sleep(0.05)

    made = contextlib.nullcontext(MemoryJournal(on_write=slow)) if kind == "memory" else FileJournal(tmp_path / "journal.json")
    with made as journal:
        ids = []
        for n in range(16):
            journal.open_run(f"r{n}")
            ids.append(journal.request(**wish(f"r{n}")).action_id)
        start, won = threading.Barrier(len(ids)), []

        def go(action):
            start.wait(30)
            with contextlib.suppress(JournalError):
                journal.dispatch(action)
                won.append(action)

        threads = [threading.Thread(target=go, args=(action,), daemon=True) for action in ids]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(60)
        assert len(won) == 1 and len(journal.open_actions("I")) == 1
