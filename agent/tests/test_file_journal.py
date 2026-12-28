"""The journal on disk: what survives the process, what a damaged file does, and that a change that was not stored did not happen.
Offline; every file is in the test's own temporary folder."""
import json
import os
import subprocess
import sys
import threading
from pathlib import Path

import pytest
from test_write_truth import DONE, App, Store, put, use

from hermes_agent import Completion, Stop, WriteState
from hermes_agent.journal import JournalError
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


def close_elsewhere(journal):
    """`journal.close()` on another thread, which is given half a second to come back."""
    started = threading.Event()

    def close():
        started.set()
        journal.close()

    thread = threading.Thread(target=close)
    thread.start()
    assert started.wait(20)
    thread.join(0.5)
    return thread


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
        closer = close_elsewhere(journal)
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
    store, first, early = Store(), FileJournal(path), []
    saving, go_on = held_save(first, b'"current_state":"dispatched"')
    run = threading.Thread(target=App(use(put()), DONE, store=store, journal=first).run)
    run.start()
    try:
        assert saving.wait(20)
        closer = close_elsewhere(first)
        try:
            early.append(FileJournal(path))                    # only if the lock was given up under the save
        except JournalBusy:
            pass
    finally:
        go_on.set()
        run.join(20)
    closer.join(20)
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
