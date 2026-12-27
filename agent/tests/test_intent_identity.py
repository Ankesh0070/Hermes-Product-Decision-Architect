"""M1: what makes two writes the same one, and what an application's `request_id` adds.

Offline: the scripted model and fake tools. Without a `request_id` nothing here promises that a write happens only once, and
with one the promise stops at this journal: what a provider does with a second delivery is the provider's.
"""
import os
import subprocess
import sys
import threading
import time
from dataclasses import dataclass
from pathlib import Path

import pytest
import test_write_truth
from helpers import WRITER, Principal
from test_write_truth import DONE, Store, classify, plan, put

from hermes_agent import (Agent, Completion, ExecutionPolicy, Limits, MemoryJournal, Stop, ToolContract, VerificationPolicy,
                          WritePolicy, WriteState, current_action)
from hermes_agent.journal import JournalError, intent_key
from hermes_agent.plan import intent_arguments
from hermes_agent.testing import ScriptedApprover, ScriptedModel, call, say, step_fixed, use
from hermes_store import FileJournal
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner

S = WriteState
BIG = 2 ** 53


def save_tool(root, handler=None, name="save"):
    def save(path, size=0.0, note="", flag=False):
        return handler(path, size, note) if handler else "saved"

    params = {"path": Param("path", root=str(root)), "size": Param("float", required=False),
              "note": Param("str", max_len=40, required=False), "flag": Param("bool", required=False)}
    return Tool(name, "write", params, save)


class App(test_write_truth.App):
    """These callers name no tenant: the application declares that it has one."""

    def __init__(self, *turns, **settings):
        super().__init__(*turns, **{"single_tenant": "one", **settings})


def one_call(tool, arguments, journal, principal=WRITER, resources=None, tenancy=None, **kwargs):
    """A run of its own that asks for `tool` once."""
    registry = ToolRegistry()
    registry.register(tool)
    runner = ToolRunner(registry, authorize=lambda p, perm: perm in p.permissions)
    policy = VerificationPolicy(mode="enforce", require_claims=True, journal=journal,
                                contracts={tool.name: ToolContract(resources=resources, write=WritePolicy(classify))},
                                **(tenancy or {"single_tenant": "one"}))
    agent = Agent(ScriptedModel([use(call(tool.name, **arguments)), say(DONE)]), runner, verification=policy,
                  execution=ExecutionPolicy(read_only_tools=frozenset()))
    return agent.run(principal, "Do the task and report.", **kwargs)


class Saver:
    """A write tool with no read-back. `how="lost"`: the handler raises, so the write stays unknown."""

    def __init__(self, root, journal, resources=None, how="ok"):
        self.sent, self.how, self.journal, self.resources = [], how, journal, resources

        def handler(path, size, note):
            self.sent.append((path, size, note))
            if self.how == "lost":
                raise RuntimeError("reply lost")
            return "saved"

        self.tool = save_tool(root, handler)

    def run(self, arguments, principal=WRITER, **kwargs):
        return one_call(self.tool, arguments, self.journal, principal, self.resources, **kwargs)


def states(result):
    return [(e.current_state, e.error_class) for e in result.verification.entries]


def key(root, arguments, principal="u", tool="save", action="save", target=()):
    canonical = intent_arguments(save_tool(root), arguments)
    assert canonical is not None
    return intent_key(principal, tool, canonical, action=action, target=target)


# ------------------------------------------------------------------------------------------------ 1. one write, one key
SAME = [
    ({"path": "a.txt"}, {"path": "./a.txt"}),
    ({"path": "a.txt"}, {"path": "sub/../a.txt"}),
    ({"path": "b", "size": 5}, {"path": "b", "size": 5.0}),
    ({"path": "c"}, {"path": "c", "note": ""}),
    ({"path": "c"}, {"path": "c", "size": 0}),
    ({"path": "c"}, {"path": "c", "flag": False}),
    ({"path": "c", "size": 0.0}, {"path": "c", "size": -0.0}),
    ({"path": "c", "size": 1, "note": "n"}, {"note": "n", "size": 1.0, "path": "c"}),
]
DIFFERENT = [
    ({"path": "c", "note": "x"}, {"path": "c", "note": "x "}),
    ({"path": "c", "note": "x"}, {"path": "c", "note": "X"}),
    ({"path": "a.txt"}, {"path": "b.txt"}),
    ({"path": "c", "size": BIG}, {"path": "c", "size": BIG + 1}),        # as floats these two are one number
    ({"path": "c", "size": 1}, {"path": "c", "size": 1.5}),
    ({"path": "c"}, {"path": "c", "note": "n"}),
    ({"path": "c"}, {"path": "c", "flag": True}),
]


@pytest.mark.parametrize("first,second", SAME)
def test_two_spellings_of_one_write_have_one_key(tmp_path, first, second):
    assert key(tmp_path, first) == key(tmp_path, second)


@pytest.mark.parametrize("first,second", DIFFERENT)
def test_two_different_writes_have_two_keys(tmp_path, first, second):
    assert key(tmp_path, first) != key(tmp_path, second)


def test_the_key_tells_apart_who_what_and_where(tmp_path):
    arguments = {"path": "a.txt"}
    keys = [key(tmp_path, arguments), key(tmp_path, arguments, principal="v"), key(tmp_path, arguments, tool="copy"),
            key(tmp_path, arguments, action="update"), key(tmp_path, arguments, target=("file:a",))]
    assert len(set(keys)) == len(keys)


def test_the_kind_of_an_argument_is_part_of_the_key(tmp_path):
    as_text = Tool("t", "write", {"v": Param("str", max_len=5)}, lambda v: "")
    as_choice = Tool("t", "write", {"v": Param("enum", choices=("a",))}, lambda v: "")
    assert intent_key("u", "t", intent_arguments(as_text, {"v": "a"})) != \
        intent_key("u", "t", intent_arguments(as_choice, {"v": "a"}))


@pytest.mark.parametrize("arguments", [{}, {"path": "../../x"}, {"path": 5}, {"path": "a", "nope": 1}, {"path": "a", "size": "1"}])
def test_arguments_that_do_not_fit_have_no_canonical_form(tmp_path, arguments):
    assert intent_arguments(save_tool(tmp_path), arguments) is None


def test_a_second_spelling_of_an_unsettled_write_is_not_sent_after_a_restart(tmp_path):
    (first, second), file = SAME[0], tmp_path / "journal.json"
    with FileJournal(file) as journal:
        lost = Saver(tmp_path, journal, how="lost")
        lost.run(first)
    with FileJournal(file) as journal:
        again = Saver(tmp_path, journal)
        result = again.run(second)
    assert len(lost.sent) == 1 and again.sent == []
    assert states(result) == [(S.RECONCILIATION_REQUIRED, "reconciliation_required")] and not result.ok


def test_the_handler_is_given_what_it_was_given_before(tmp_path):
    saver = Saver(tmp_path, MemoryJournal())
    saver.run({"path": "./a.txt", "size": 5})
    (path, size, note), = saver.sent
    assert path == tmp_path.resolve() / "a.txt" and size == 5 and type(size) is int and note == ""


def test_arguments_that_do_not_fit_are_still_journaled_and_not_sent(tmp_path):
    saver = Saver(tmp_path, MemoryJournal())
    result = saver.run({"path": "../../x"})
    assert saver.sent == [] and [state for state, _why in states(result)] == [S.REFUSED] and not result.ok


def test_a_declared_target_that_can_not_be_told_stops_the_write(tmp_path):
    saver = Saver(tmp_path, MemoryJournal(), resources=lambda a: ())
    result = saver.run({"path": "a.txt"})
    assert saver.sent == [] and result.completion == Completion.FAILED and not result.ok


# ------------------------------------------------------------------------------------------------ 2. the same request again
ALREADY = "Already done and confirmed earlier, not repeated: “note a”."


def test_a_verified_write_retried_under_the_same_request_is_not_sent_again(tmp_path):
    file, store = tmp_path / "journal.json", Store()
    with FileJournal(file) as journal:
        first = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    with FileJournal(file) as journal:                                      # a new process
        again = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    assert first.completion == Completion.COMPLETED and len(store.puts) == 1 and len(store.gets) == 2
    assert states(again) == [(S.REFUSED, "already_done")] and again.text == ALREADY
    assert again.completion == Completion.COMPLETED and again.ok


def test_a_retry_of_many_verified_writes_is_neither_cut_off_nor_counted_as_failed():
    store, journal = Store(), MemoryJournal()
    turns = use(put("a", "1"), put("b", "2"), put("c", "3"), put("d", "4")), DONE
    App(*turns, store=store, journal=journal).run(request_id="req-1")
    again = App(*turns, store=store, journal=journal).run(request_id="req-1")       # 4 is more than max_denials
    assert len(store.puts) == 4 and states(again) == [(S.REFUSED, "already_done")] * 4
    assert again.completion == Completion.COMPLETED and again.ok and again.stop == Stop.DONE
    assert again.call_records == () and [t.outcome for t in again.trace if t.kind == "tool"] == ["reused"] * 4


def test_a_retry_does_not_call_a_write_done_that_is_no_longer_there():
    store, journal = Store(), MemoryJournal()
    App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    store.data["a"] = "changed by somebody else"
    again = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    assert len(store.puts) == 1 and states(again) == [(S.REFUSED, "not_repeated")]
    assert again.completion == Completion.FAILED and not again.ok


def test_a_persons_finding_is_reused_where_there_is_nothing_to_read_back():
    store, journal = Store(), MemoryJournal()
    first = App(use(call("send", to="bo")), DONE, store=store, journal=journal).run(request_id="req-1")
    journal.reconcile(first.verification.entries[0].action_id, S.VERIFIED, by="ops")
    again = App(use(call("send", to="bo")), DONE, store=store, journal=journal).run(request_id="req-1")
    assert len(store.sends) == 1 and states(again) == [(S.REFUSED, "already_done")] and again.ok


@pytest.mark.parametrize("how_put,how_get,first_state", [
    ("ack_lost", "crash", S.UNKNOWN_WRITE),
    ("ok", "crash", S.ACKNOWLEDGED_UNVERIFIED),
    ("silent", "ok", S.RECONCILIATION_REQUIRED),
    ("partial", "ok", S.PARTIALLY_COMPLETED),
])
def test_an_unsettled_write_is_not_retried_under_the_same_request(how_put, how_get, first_state):
    store, journal = Store(put=how_put, get=how_get), MemoryJournal()
    final = first_state != S.RECONCILIATION_REQUIRED      # where absence is final, a silent write reads as failed at once
    first = App(use(put()), DONE, store=store, journal=journal, final=final).run(request_id="req-1")
    assert states(first)[0][0] == first_state
    store.how_put, store.how_get, reads = "ok", "ok", len(store.gets)
    again = App(use(put()), DONE, store=store, journal=journal, final=True).run(request_id="req-1")
    assert len(store.puts) == 1 and len(store.gets) == reads                 # not sent, and not settled by the retry itself
    assert states(again) == [(S.RECONCILIATION_REQUIRED, "reconciliation_required")]
    assert again.completion == Completion.UNKNOWN and not again.ok
    assert journal.get(first.verification.entries[0].action_id).current_state == S.RECONCILIATION_REQUIRED


def test_a_failed_write_is_not_retried_under_the_same_request_but_is_under_a_new_one():
    store, journal = Store(put="rejects"), MemoryJournal()
    first = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    assert states(first)[0][0] == S.FAILED
    store.how_put = "ok"
    again = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    assert len(store.puts) == 1 and states(again) == [(S.REFUSED, "not_repeated")] and again.completion == Completion.FAILED
    fresh = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-2")
    assert len(store.puts) == 2 and fresh.completion == Completion.COMPLETED


@pytest.mark.parametrize("mode", ["enforce", "report"])
@pytest.mark.parametrize("how_put,how_get,expected", [("ack_lost", "crash", Completion.UNKNOWN),
                                                      ("ok", "crash", Completion.UNCONFIRMED),
                                                      ("rejects", "ok", Completion.FAILED)])
def test_a_retry_that_asks_for_nothing_does_not_pass_over_the_unsettled_write(mode, how_put, how_get, expected):
    store, journal = Store(put=how_put, get=how_get), MemoryJournal()
    App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    again = App(DONE, store=store, journal=journal, mode=mode).run(request_id="req-1")
    assert again.completion == expected and not again.ok
    assert "note a" in again.text and "Done." not in again.text


def test_a_refusal_in_the_retry_does_not_hide_that_the_earlier_write_is_unsettled():
    store, journal, told = Store(put="ack_lost", get="crash"), MemoryJournal(), []
    steps = plan(step_fixed("s1", "put", key="a", text="hello"))
    App(steps, DONE, planned=True, store=store, journal=journal).run(request_id="req-1")
    # Before: the retry put the unsettled write to the approver again, and the answer showed that "no" beside it.
    # Now nobody is asked about a write the request has sent and not settled: it may already have happened, so no answer
    # can decide anything about it, and no prompt may open the way to a second write. It stays one to be checked.
    approver = ScriptedApprover(False)
    app = App(steps, DONE, planned=True, gate=True, approver=approver, store=store, journal=journal,
              on_escalate=lambda principal, what: told.append(what))
    again = app.run(request_id="req-1")
    assert approver.seen == []                                                          # no approval prompt
    assert len(store.puts) == 1 and again.completion == Completion.UNKNOWN and not again.ok
    assert "Needs checking before it can be tried again: “note a”." in again.text and "approval" not in again.text
    assert [state for _n, _tool, state in told[0].writes] == [S.RECONCILIATION_REQUIRED]


def test_after_a_restart_the_first_run_still_says_what_the_request_is(tmp_path):
    store, path = Store(), tmp_path / "journal.json"
    with FileJournal(path) as journal:
        App(use(put("a", "1"), put("b", "2"), put("c", "3")), DONE, store=store, journal=journal).run(request_id="req-1")
    with FileJournal(path) as journal:
        part = App(use(put("c", "3")), DONE, store=store, journal=journal).run(request_id="req-1")
        other = App(use(put("d", "4")), DONE, store=store, journal=journal).run(request_id="req-1")
    assert len(store.puts) == 3 and states(part) == [(S.REFUSED, "already_done")] and part.completion == Completion.COMPLETED
    assert states(other) == [(S.REFUSED, "request_conflict")] and not other.ok


def test_an_approval_that_was_refused_does_not_use_up_the_request():
    store, journal = Store(), MemoryJournal()
    steps = plan(step_fixed("s1", "put", key="a", text="hello"))
    App(steps, DONE, planned=True, gate=True, approver=ScriptedApprover(False), store=store, journal=journal).run(
        request_id="req-1")
    assert store.puts == []
    again = App(steps, DONE, planned=True, gate=True, store=store, journal=journal).run(request_id="req-1")
    assert len(store.puts) == 1 and again.completion == Completion.COMPLETED


# ------------------------------------------------------------------------------------ 3. the same request, another intent
@pytest.mark.parametrize("second", [put("a", "other"), put("b", "hello"), call("send", to="bo")])
def test_a_request_id_is_not_reused_for_something_else(second):
    store, journal = Store(), MemoryJournal()
    App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    again = App(use(second), DONE, store=store, journal=journal).run(request_id="req-1")
    assert len(store.puts) == 1 and store.sends == [] and states(again) == [(S.REFUSED, "request_conflict")]
    assert again.completion == Completion.FAILED and not again.ok
    assert "request conflict" in again.text


def test_a_conflict_beside_an_unsettled_write_stays_unknown():
    store, journal = Store(put="ack_lost", get="crash"), MemoryJournal()
    App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    store.how_put, store.how_get = "ok", "ok"
    again = App(use(put("a", "other")), DONE, store=store, journal=journal).run(request_id="req-1")
    assert len(store.puts) == 1 and again.completion == Completion.UNKNOWN and not again.ok


def test_one_request_may_hold_several_writes_and_all_of_them_can_be_retried():
    store, journal = Store(), MemoryJournal()
    turns = use(put("a", "one"), put("b", "two")), DONE
    first = App(*turns, store=store, journal=journal).run(request_id="req-1")
    again = App(*turns, store=store, journal=journal).run(request_id="req-1")
    assert first.completion == again.completion == Completion.COMPLETED and len(store.puts) == 2
    part = App(use(put("b", "two")), DONE, store=store, journal=journal).run(request_id="req-1")
    assert part.completion == Completion.COMPLETED and len(store.puts) == 2


# ------------------------------------------------------------------------------------------------ 4. another request
def test_another_request_id_is_another_intent():
    store, journal = Store(), MemoryJournal()
    one = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    two = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-2")
    first, second = one.verification.entries[0], two.verification.entries[0]
    assert len(store.puts) == 2 and two.completion == Completion.COMPLETED
    assert first.intent_key == second.intent_key and first.idempotency_key != second.idempotency_key


@pytest.mark.parametrize("inner,sends,reason", [("req-2", 2, ""), ("req-1", 1, ""), ("", 1, "in_place")])
def test_two_runs_that_overlap(inner, sends, reason):
    # Before, under the same request id: the inner run, which needs no approval, sent the write while the outer one was
    # still being approved, and the outer then read `already_done`. A "no" from the approver could no longer stop it.
    # Now no other run of the request sends a write while its approval is open: the inner run sends nothing and is
    # `unknown`, and the outer one, once it has its yes, is the one that sends.
    store, journal, during = Store(), MemoryJournal(), {}
    outer = "req-1"

    def meanwhile(principal, request):
        run = App(use(put()), DONE, store=store, journal=journal).run(request_id=inner)
        during.update(completion=run.completion, ok=run.ok, sent=len(store.puts))
        return True

    app = App(plan(step_fixed("s1", "put", key="a", text="hello")), DONE, planned=True, gate=True, approver=meanwhile,
              store=store, journal=journal)
    result = app.run(request_id=outer)
    assert len(store.puts) == sends and [why for _state, why in states(result)] == [reason]
    if inner == outer:
        assert during == {"completion": Completion.UNKNOWN, "ok": False, "sent": 0}


def test_the_same_request_id_of_another_principal_of_the_tenant_is_the_same_request():
    store, journal = Store(), MemoryJournal()
    App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    app = App(use(put("a", "other")), DONE, store=store, journal=journal)
    result = app.agent.run(Principal("someone", WRITER.permissions), "Do the task and report.", request_id="req-1")
    assert len(store.puts) == 1 and result.completion == Completion.FAILED
    assert [e.error_class for e in result.verification.entries] == ["request_conflict"]


# ------------------------------------------------------------------------------------------------ 5. no request id
def test_without_a_request_id_nothing_stops_a_later_run_from_writing_again():
    store, journal = Store(), MemoryJournal()
    results = [App(use(put()), DONE, store=store, journal=journal).run() for _ in range(2)]
    entries = [r.verification.entries[0] for r in results]
    assert len(store.puts) == 2                                              # no exactly-once without an id
    assert all(e.request_key == "" and e.idempotency_key == e.action_id for e in entries)


def test_the_key_a_handler_is_given_stays_the_same_for_one_request():
    store, journal = Store(), MemoryJournal()
    for _ in range(2):
        App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    first, second = journal.snapshot()
    assert first["idempotency_key"] == second["idempotency_key"] != first["action_id"]
    assert store.ids == [(first["action_id"], first["idempotency_key"])]


# ------------------------------------------------------------------------------------------- 6. a crash after the dispatch
class Died(BaseException):
    """The process ends inside the call: no code of the loop runs after it."""


class Dying(Store):
    def __init__(self, happened):
        super().__init__()
        self.happened = happened

    def put(self, key, text):
        self.puts.append((key, text))
        if self.happened:
            self.data[key] = text
        raise Died


@pytest.mark.parametrize("happened", [True, False])
def test_a_crash_after_dispatch_is_never_retried_by_itself(tmp_path, happened):
    file, store = tmp_path / "journal.json", Dying(happened)
    with FileJournal(file) as journal:
        with pytest.raises(Died):
            App(use(put()), DONE, store=store, journal=journal, final=True).run(request_id="req-1")
    for _ in range(2):
        with FileJournal(file) as journal:
            again = App(use(put()), DONE, store=store, journal=journal, final=True).run(request_id="req-1")
            saved = journal.snapshot()
        assert len(store.puts) == 1 and again.completion == Completion.UNKNOWN and not again.ok
        assert states(again) == [(S.RECONCILIATION_REQUIRED, "reconciliation_required")]
        assert saved[0]["current_state"] == S.RECONCILIATION_REQUIRED


def test_after_a_person_has_looked_the_crashed_write_can_be_reported_done(tmp_path):
    file, store = tmp_path / "journal.json", Dying(True)
    with FileJournal(file) as journal:
        with pytest.raises(Died):
            App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    with FileJournal(file) as journal:
        journal.reconcile(journal.snapshot()[0]["action_id"], S.VERIFIED, by="ops")
        again = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    assert len(store.puts) == 1 and again.completion == Completion.COMPLETED and again.ok


def test_many_runs_of_one_request_at_once_send_once():
    class Slow(Store):
        def put(self, key, text):
            time.sleep(0.05)
            return super().put(key, text)

    store, journal, gate, results = Slow(), MemoryJournal(), threading.Barrier(12), []

    def one_run():
        app = App(use(put()), DONE, store=store, journal=journal)
        gate.wait()
        results.append(app.run(request_id="req-1"))

    threads = [threading.Thread(target=one_run) for _ in range(12)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(results) == 12 and len(store.puts) == 1
    assert {(r.completion, r.ok) for r in results} <= {(Completion.COMPLETED, True), (Completion.UNKNOWN, False)}


# ------------------------------------------------------------------------------------------- 7. the id itself
@pytest.mark.parametrize("bad", ["has space", "x" * 129, "a\nb", "ü", 7, None])
def test_a_bad_request_id_is_refused_before_anything_happens(bad):
    app = App(use(put()), DONE)
    with pytest.raises(ValueError):
        app.run(request_id=bad)
    assert app.model.seen == [] and app.journal.run_snapshot() == [] and app.store.puts == []


def test_a_request_id_without_a_journal_is_refused():
    app = App(DONE)
    with pytest.raises(ValueError):
        Agent(ScriptedModel([say("hello")]), app.agent.runner).run(WRITER, "t", request_id="req-1")


def test_the_request_id_is_not_stored_and_not_shown_to_the_model(tmp_path):
    file = tmp_path / "journal.json"
    with FileJournal(file) as journal:
        app = App(use(put()), DONE, journal=journal)
        app.run(request_id="ticket-48213")
    assert "ticket-48213" not in file.read_text(encoding="utf-8") and "ticket-48213" not in repr(app.model.seen)


def test_a_planned_run_takes_a_request_id():
    store, journal = Store(), MemoryJournal()
    steps = plan(step_fixed("s1", "put", key="a", text="hello"))
    results = [App(steps, DONE, planned=True, store=store, journal=journal).run(request_id="req-1") for _ in range(2)]
    assert len(store.puts) == 1 and [r.completion for r in results] == [Completion.COMPLETED] * 2


# ------------------------------------------------------------------------------------------- 8. whose write, and where
@dataclass(frozen=True)
class Member(Principal):
    tenant_id: object = None
    org_id: object = None


def member(tenant_field, value):
    return Member("u1", WRITER.permissions, **{tenant_field: value})


SENT = (S.UNKNOWN_WRITE, "no_evidence")          # sent by a tool with no receipt and nothing to read back


def person_confirms(journal, result):
    journal.reconcile(result.verification.entries[0].action_id, S.VERIFIED, by="ops")


@pytest.mark.parametrize("tenant_field", ["tenant_id", "org_id"])
def test_the_same_user_id_in_another_tenant_is_another_caller(tmp_path, tenant_field):
    journal = MemoryJournal()
    saver = Saver(tmp_path, journal)
    person_confirms(journal, saver.run({"path": "a.txt"}, member(tenant_field, "north")))
    other = saver.run({"path": "a.txt"}, member(tenant_field, "south"))
    assert len(saver.sent) == 2 and states(other) == [SENT]


@pytest.mark.parametrize("tenant_field", ["tenant_id", "org_id"])
def test_a_request_id_one_tenant_holds_is_turned_down_for_another(tmp_path, tenant_field):
    journal, tenancy = MemoryJournal(), {"tenant_key": tenant_field}
    saver = Saver(tmp_path, journal)
    person_confirms(journal, saver.run({"path": "a.txt"}, member(tenant_field, "north"), request_id="req-1", tenancy=tenancy))
    other = saver.run({"path": "a.txt"}, member(tenant_field, "south"), request_id="req-1", tenancy=tenancy)
    assert len(saver.sent) == 1 and (other.stop, other.detail) == (Stop.REFUSED, "tenant_identity_conflict")


@pytest.mark.parametrize("tenant_field", ["tenant_id", "org_id"])
def test_an_unsettled_write_of_one_tenant_does_not_hold_up_another(tmp_path, tenant_field):
    journal = MemoryJournal()
    lost = Saver(tmp_path, journal, how="lost")
    lost.run({"path": "a.txt"}, member(tenant_field, 1))
    saver = Saver(tmp_path, journal)
    assert states(saver.run({"path": "a.txt"}, member(tenant_field, 2))) == [SENT]
    again = saver.run({"path": "a.txt"}, member(tenant_field, 1))
    assert len(saver.sent) == 1 and states(again) == [(S.RECONCILIATION_REQUIRED, "reconciliation_required")]


def test_a_retry_in_the_same_tenant_is_still_a_retry(tmp_path):
    journal = MemoryJournal()
    saver = Saver(tmp_path, journal)
    tenancy = {"tenant_key": "tenant_id"}
    person_confirms(journal, saver.run({"path": "a.txt"}, member("tenant_id", "north"), request_id="req-1", tenancy=tenancy))
    again = saver.run({"path": "a.txt"}, member("tenant_id", "north"), request_id="req-1", tenancy=tenancy)
    assert len(saver.sent) == 1 and states(again) == [(S.REFUSED, "already_done")] and again.ok
    assert again.verification.entries[0].principal_id == "u1"           # what is stored about the caller is unchanged


def two_roots(tmp_path):
    one, two = tmp_path / "one", tmp_path / "two"
    one.mkdir()
    two.mkdir()
    return one, two


def test_the_same_tool_over_another_root_is_another_write(tmp_path):
    one, two = two_roots(tmp_path)
    journal = MemoryJournal()
    first, second = Saver(one, journal), Saver(two, journal)
    person_confirms(journal, first.run({"path": "a.txt"}, request_id="req-1"))
    other = second.run({"path": "a.txt"}, request_id="req-1")           # one request id is for one thing
    assert second.sent == [] and states(other) == [(S.REFUSED, "request_conflict")] and not other.ok
    fresh = second.run({"path": "a.txt"})
    assert len(second.sent) == 1 and states(fresh) == [SENT]


def test_the_root_is_part_of_the_key_when_the_path_is_left_out(tmp_path):
    one, two = two_roots(tmp_path)

    def keys(root):
        tool = Tool("save", "write", {"note": Param("str", max_len=9), "path": Param("path", required=False, root=str(root))},
                    lambda note, path="out.txt": "saved")
        return one_call(tool, {"note": "n"}, MemoryJournal()).verification.entries[0].intent_key

    assert keys(one) != keys(two) and keys(one) == keys(one)


# ------------------------------------------------------------------------------------------- 9. what was left unsaid
def defaulted(handler, kind="float", **param):
    return Tool("save", "write", {"v": Param("str", max_len=9), "n": Param(kind, required=False, **param)}, handler)


def keyed(tool, arguments):
    return intent_key("u", "save", intent_arguments(tool, arguments))


def test_another_handler_default_is_another_write():
    before, after = defaulted(lambda v, n=0: ""), defaulted(lambda v, n=10: "")
    assert keyed(before, {"v": "a"}) != keyed(after, {"v": "a"})
    assert keyed(before, {"v": "a"}) == keyed(before, {"v": "a", "n": 0})
    assert keyed(after, {"v": "a"}) == keyed(after, {"v": "a", "n": 10.0}) == keyed(before, {"v": "a", "n": 10})


def test_a_default_that_appears_or_goes_changes_the_key():
    none, some = defaulted(lambda v, n=None: "", "str", max_len=9), defaulted(lambda v, n="x": "", "str", max_len=9)
    assert keyed(none, {"v": "a"}) != keyed(some, {"v": "a"})


def test_another_default_path_is_another_write_and_is_not_the_spelled_out_one(tmp_path):
    params = {"v": Param("str", max_len=9), "p": Param("path", required=False, root=str(tmp_path))}
    one = Tool("save", "write", params, lambda v, p="a.txt": "")
    two = Tool("save", "write", params, lambda v, p="b.txt": "")
    assert keyed(one, {"v": "a"}) != keyed(two, {"v": "a"})
    assert keyed(one, {"v": "a"}) != keyed(one, {"v": "a", "p": "a.txt"})     # the handler is not given the same thing


@pytest.mark.parametrize("usual", [float("inf"), float("-inf"), float("nan"), BIG + 1])
def test_a_default_that_json_has_no_number_for_does_not_stop_the_write(usual):
    tool = defaulted(lambda v, n=usual: "")
    assert keyed(tool, {"v": "a"}) == keyed(tool, {"v": "a"}) != keyed(defaulted(lambda v, n=1.0: ""), {"v": "a"})


def test_the_declared_target_is_the_same_with_the_default_left_out(tmp_path):
    sent, journal = [], MemoryJournal()
    tool = defaulted(lambda v, n=5: sent.append(n) or "saved")
    found = [one_call(tool, arguments, journal, resources=lambda a: ("item:" + a["v"] + ":" + str(a["n"]),))
             .verification.entries[0].intent_key for arguments in ({"v": "a"}, {"v": "a", "n": 5})]
    assert found[0] == found[1] and len(sent) == 1          # one intent: the open write is not sent again


# -------------------------------------------------------------------------- 10. a write of the request that was never sent
STEPS_AB = plan(step_fixed("s1", "put", key="a", text="hello"), step_fixed("s2", "put", key="b", text="hello"))
STEPS_A = plan(step_fixed("s1", "put", key="a", text="hello"))
NOT_DONE = "Not carried out: “note a” (approval was refused)."


def refused_once(store, journal):
    result = App(STEPS_A, DONE, planned=True, gate=True, approver=ScriptedApprover(False), store=store,
                 journal=journal).run(request_id="req-1")
    assert store.puts == [] and result.completion == Completion.FAILED
    return result


@pytest.mark.parametrize("mode", ["enforce", "report"])
def test_a_retry_that_asks_for_nothing_is_not_ok_while_a_write_was_never_sent(mode):
    store, journal = Store(), MemoryJournal()
    refused_once(store, journal)
    for _ in range(2):
        again = App(DONE, store=store, journal=journal, mode=mode).run(request_id="req-1")
        assert again.completion == Completion.FAILED and not again.ok and store.puts == []
        assert again.text == NOT_DONE


def test_a_retry_of_only_part_of_a_request_is_not_ok_while_the_rest_was_never_sent():
    store, journal, answers = Store(), MemoryJournal(), iter([True, False])
    App(STEPS_AB, DONE, planned=True, gate=True, approver=lambda p, r: next(answers, False), store=store,
        journal=journal).run(request_id="req-1")
    again = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    assert len(store.puts) == 1 and again.completion == Completion.FAILED and not again.ok
    assert "Not carried out: “note b”" in again.text


def test_once_a_later_run_has_carried_it_out_nothing_is_left_over():
    store, journal = Store(), MemoryJournal()
    refused_once(store, journal)
    done = App(STEPS_A, DONE, planned=True, gate=True, store=store, journal=journal).run(request_id="req-1")
    after = App(DONE, store=store, journal=journal).run(request_id="req-1")
    assert len(store.puts) == 1 and done.completion == Completion.COMPLETED
    assert after.completion == Completion.NO_WRITE and after.ok


def test_a_write_that_was_turned_down_as_a_conflict_stays_not_carried_out():
    store, journal = Store(), MemoryJournal()
    App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    App(use(put("z", "other")), DONE, store=store, journal=journal).run(request_id="req-1")
    again = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    assert again.completion == Completion.FAILED and not again.ok and len(store.puts) == 1
    assert "Not carried out: “note z” (request conflict)." in again.text


def test_a_write_another_run_has_asked_for_and_not_yet_sent_is_not_called_not_done():
    journal = MemoryJournal()
    for run_id in ("first", "retry"):
        journal.open_run(run_id, principal_id="u")
    asked = journal.request(intent_key="k", run_id="first", principal_id="u", tool_name="put", operation="update",
                            target="note a", request_key="r")
    seen, = journal.carried("retry", "r")
    assert seen.current_state == S.RECONCILIATION_REQUIRED                   # it may yet be sent
    assert journal.get(asked.action_id).current_state == S.REQUESTED         # nothing on record changes
    journal.close_run("first", stop=Stop.DONE)
    left, = journal.carried("retry", "r")
    assert left.current_state == S.REQUESTED
    assert journal.close_run("retry", stop=Stop.DONE, request_key="r").completion == Completion.FAILED


def test_a_write_never_sent_under_one_request_does_not_follow_to_another():
    store, journal = Store(), MemoryJournal()
    refused_once(store, journal)
    for request_id in ("req-2", ""):
        other = App(DONE, store=store, journal=journal).run(request_id=request_id)
        assert other.completion == Completion.NO_WRITE and other.ok


# ------------------------------------------------------------------------------------- 11. narrower guards
def test_a_journal_without_the_request_methods_is_refused():
    class Old:
        open_run = close_run = request = dispatch = settle = claim = open_actions = entries = staticmethod(len)

    with pytest.raises(ValueError):
        VerificationPolicy(journal=Old())


def test_resources_is_asked_about_the_name_under_the_root_and_about_a_left_out_path(tmp_path):
    seen = []

    def names(arguments):
        seen.append((arguments["path"], arguments["copy"]))
        return ("file:" + arguments["path"],)

    tool = Tool("save", "write", {"path": Param("path", root=str(tmp_path)),
                                  "copy": Param("path", required=False, root=str(tmp_path))},
                lambda path, copy="copy.txt": "saved")
    one_call(tool, {"path": "./a.txt"}, MemoryJournal(), resources=names)
    assert ("a.txt", "copy.txt") in seen


def test_the_key_version_is_part_of_the_key(monkeypatch):
    before = intent_key("u", "put", {})
    monkeypatch.setattr("hermes_agent.journal.INTENT_VERSION", "intent/next")
    assert intent_key("u", "put", {}) != before


def test_a_write_this_retry_finds_in_place_is_not_also_reported_as_never_carried_out():
    store, journal = Store(), MemoryJournal()
    refused_once(store, journal)
    store.how_put, store.how_get = "ack_lost", "crash"
    App(use(put()), DONE, store=store, journal=journal).run()                # no id: written, and not known
    store.how_put, store.how_get = "ok", "ok"
    again = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    assert states(again) == [(S.REFUSED, "in_place")] and again.completion == Completion.UNCONFIRMED
    assert "Not carried out" not in again.text


def test_another_intent_is_a_conflict_before_anything_of_it_is_looked_at():
    store, journal = Store(), MemoryJournal()
    App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    store.how_put, store.how_get = "ack_lost", "crash"
    other = App(use(put("b")), DONE, store=store, journal=journal).run()     # an open write of somebody else's
    store.how_get, reads = "ok", len(store.gets)
    again = App(use(put("b")), DONE, store=store, journal=journal).run(request_id="req-1")
    assert states(again) == [(S.REFUSED, "request_conflict")] and len(store.gets) == reads
    assert journal.get(other.verification.entries[0].action_id).current_state == S.UNKNOWN_WRITE


def test_a_retry_overtaken_between_its_check_and_its_send_reports_the_write_done():
    class Raced(MemoryJournal):
        meanwhile = None

        def dispatch(self, action_id, **kwargs):
            run, self.meanwhile = self.meanwhile, None
            if run:
                run()
            return super().dispatch(action_id, **kwargs)

    store, journal = Store(), Raced()
    journal.meanwhile = lambda: App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    result = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    assert len(store.puts) == 1 and states(result) == [(S.REFUSED, "already_done")] and result.ok


def test_a_retry_leaves_a_call_that_may_still_be_running_as_it_is():
    journal, seen = MemoryJournal(), {}

    class Running(Store):
        def put(self, key, text):
            if not seen:                          # this call is on its way: the same request comes in again meanwhile
                seen["running"] = current_action()[0]
                seen["retry"] = App(use(put()), DONE, store=self, journal=journal).run(request_id="req-1")
                seen["state"], seen["reads"] = journal.get(seen["running"]).current_state, list(self.gets)
            return super().put(key, text)

    store = Running()
    first = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    assert store.puts == [("a", "hello")] and seen["reads"] == [] and seen["state"] == S.DISPATCHED
    assert states(seen["retry"]) == [(S.RECONCILIATION_REQUIRED, "reconciliation_required")]         # seen as the same write
    assert seen["retry"].completion == Completion.UNKNOWN and not seen["retry"].ok and first.completion == Completion.COMPLETED


def test_a_retry_whose_run_can_not_be_recorded_is_not_known_rather_than_nothing_written():
    class Down(MemoryJournal):
        def open_run(self, *args, **kwargs):
            raise OSError("disk")

    again = App(DONE, journal=Down()).run(request_id="req-1")
    assert again.completion == Completion.UNKNOWN and not again.ok


# ------------------------------------------------------------------------ 12. a conflict is never turned into a success
def rows(result):
    return [(e.target, e.current_state, e.error_class) for e in result.verification.entries]


@pytest.mark.parametrize("mode", ["enforce", "report"])
def test_a_conflict_is_still_reported_by_every_later_run(mode):
    store, journal = Store(), MemoryJournal()

    def run(*turns):
        return App(*turns, store=store, journal=journal, mode=mode).run(request_id="req-1")

    first = run(use(put()), DONE)
    assert first.completion == Completion.COMPLETED and first.ok
    conflicting = run(use(put("b")), DONE)
    assert rows(conflicting) == [("note b", S.REFUSED, "request_conflict")]
    right, nothing = run(use(put()), DONE), run(DONE)
    assert rows(right) == [("note a", S.REFUSED, "already_done")] and rows(nothing) == []
    for result in (conflicting, right, nothing):
        assert result.completion == Completion.FAILED and not result.ok
        assert "Not carried out: “note b” (request conflict)." in result.text
    assert store.puts == [("a", "hello")]


def test_a_conflict_after_a_cut_off_first_run_survives_a_restart(tmp_path):
    file, store = tmp_path / "journal.json", Store()

    def run(*turns, **kwargs):
        with FileJournal(file) as journal:                                  # a new process every time
            return App(*turns, store=store, journal=journal, **kwargs).run(request_id="req-1")

    assert run(use(put()), DONE, limits=Limits(max_steps=1)).completion == Completion.STOPPED
    for turns in ((use(put("b")), DONE), (use(put()), DONE), (DONE,)):
        result = run(*turns)
        assert result.completion == Completion.FAILED and not result.ok
    assert store.puts == [("a", "hello")]


def _cancelled_as_it_asks():
    asked = []

    def ask(*_):
        asked.append(True)
        return use(put("b"))

    return (ask, DONE), {}, {"cancel": lambda: bool(asked)}, S.CANCELLED


# a write of another intent that something else would turn down as well: (turns, app, run, the state it is left in)
ALSO_REFUSED = {
    "tool_limit": lambda: ((use(put()), use(put("b")), DONE), {"limits": Limits(max_tool_calls=1)}, {}, S.REFUSED),
    "cancelled": _cancelled_as_it_asks,
    "approval_denied": lambda: ((plan(step_fixed("s1", "put", key="b", text="hello")), DONE),
                                {"planned": True, "gate": True, "approver": ScriptedApprover(False)}, {}, S.REFUSED),
    "failed_check": lambda: ((use(put("b")), DONE), {"put_needs_a_read": True}, {}, S.REFUSED),
    "bad_arguments": lambda: ((use(put("b", "x" * 300)), DONE), {}, {}, S.REFUSED),
}


@pytest.mark.parametrize("also", sorted(ALSO_REFUSED))
def test_a_changed_intent_is_recorded_as_a_conflict_whatever_else_refuses_it(also):
    store, journal = Store(), MemoryJournal()
    App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    turns, app, run, state = ALSO_REFUSED[also]()
    result = App(*turns, store=store, journal=journal, **app).run(request_id="req-1", **run)
    assert [row for row in rows(result) if row[0] == "note b"] == [("note b", state, "request_conflict")]
    assert result.completion == Completion.FAILED and not result.ok and store.puts == [("a", "hello")]
    later = App(DONE, store=store, journal=journal).run(request_id="req-1")
    assert later.completion == Completion.FAILED and not later.ok


def test_without_a_conflict_the_reason_of_a_refusal_is_what_it_was():
    store, journal = Store(), MemoryJournal()
    assert rows(refused_once(store, journal)) == [("note a", S.REFUSED, "denied")]


def test_the_first_run_keeps_its_result_when_another_run_hits_a_conflict():
    journal, seen = MemoryJournal(), {}

    class Meanwhile(Store):
        def put(self, key, text):
            if not seen:                          # the first run's write is on its way: another intent comes in
                seen["other"] = App(use(put("b")), DONE, store=self, journal=journal).run(request_id="req-1")
            return super().put(key, text)

    store = Meanwhile()
    first = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    other = seen["other"]
    assert rows(other) == [("note b", S.REFUSED, "request_conflict")]
    assert other.completion == Completion.UNKNOWN and not other.ok          # the first write was still in flight
    assert first.completion == Completion.COMPLETED and first.ok            # it answers for what it asked for
    later = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    assert later.completion == Completion.FAILED and not later.ok and store.puts == [("a", "hello")]


def test_a_malformed_attempt_in_a_later_run_holds_the_request_id():
    store, journal = Store(), MemoryJournal()
    App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    mixed = App(use(put("a", "x" * 300)), use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    assert rows(mixed) == [("note a", S.REFUSED, "request_conflict"), ("note a", S.REFUSED, "already_done")]
    after = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    for result in (mixed, after):
        assert result.completion == Completion.FAILED and not result.ok
    assert store.puts == [("a", "hello")]


def test_a_cut_off_retry_of_a_verified_write_is_stopped_not_completed():
    store, journal = Store(), MemoryJournal()
    App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    cut = App(use(put()), DONE, store=store, journal=journal, limits=Limits(max_steps=1)).run(request_id="req-1")
    assert rows(cut) == [("note a", S.REFUSED, "already_done")]
    assert cut.completion == Completion.STOPPED and not cut.ok
    full = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    assert full.completion == Completion.COMPLETED and full.ok and store.puts == [("a", "hello")]


def test_no_write_only_when_nothing_was_asked_for_and_nothing_is_left_over():
    def ask_nothing(store, journal, *turns, **kwargs):
        return App(*(turns or (DONE,)), store=store, journal=journal, **kwargs).run(request_id="req-1")

    def model_fails(*_):
        raise RuntimeError("model")

    for turns in ((DONE,), (use(call("get", key="a")), DONE)):              # nothing asked, or only a read
        clean = ask_nothing(Store(), MemoryJournal(), *turns)
        assert clean.completion == Completion.NO_WRITE and clean.ok
    broken = ask_nothing(Store(), MemoryJournal(), model_fails)
    assert broken.completion == Completion.NO_WRITE and not broken.ok       # no write, and no success either

    for first, expected in (({}, Completion.NO_WRITE), ({"put": "ack_lost", "get": "crash"}, Completion.UNKNOWN),
                            ({"put": "rejects"}, Completion.FAILED)):       # done, not known, not done
        store, journal = Store(**first), MemoryJournal()
        ask_nothing(store, journal, use(put()), DONE)
        assert ask_nothing(store, journal).completion == expected

    journal, seen = MemoryJournal(), {}

    class Pending(Store):
        def put(self, key, text):
            if not seen:
                seen["while"] = ask_nothing(self, journal)
            return super().put(key, text)

    ask_nothing(Pending(), journal, use(put()), DONE)
    assert seen["while"].completion == Completion.UNKNOWN and not seen["while"].ok

    store, journal = Store(), MemoryJournal()       # the journal knows only what a run asked for: cut off before the rest
    ask_nothing(store, journal, use(put()), DONE, limits=Limits(max_steps=1))
    assert ask_nothing(store, journal).completion == Completion.NO_WRITE


def test_a_conflict_holds_only_its_own_request():
    store, journal = Store(), MemoryJournal()

    def run(request_id, *turns):
        return App(*turns, store=store, journal=journal).run(request_id=request_id)

    run("req-1", use(put()), DONE)
    assert run("req-1", use(put("b")), DONE).completion == Completion.FAILED
    assert run("req-2", use(put("c")), DONE).completion == Completion.COMPLETED
    again = run("req-2", use(put("c")), DONE)
    assert again.completion == Completion.COMPLETED and again.ok and "note b" not in again.text
    for request_id in ("req-2", "req-3", ""):                               # nobody else's writes, done or not
        other = run(request_id, DONE)
        assert other.completion == Completion.NO_WRITE and other.ok
    assert run("", use(put("d")), DONE).completion == Completion.COMPLETED
    assert run("req-1", use(put()), DONE).completion == Completion.FAILED


# ------------------------------------------------------------------------------ 13. the write is reserved before a person is asked
def one_write(key="a", text="hello"):
    return plan(step_fixed("s1", "put", key=key, text=text))


TWO_WRITES = plan(step_fixed("s1", "put", key="a", text="hello"), step_fixed("s2", "put", key="b", text="hello"))


def planned(store, journal, turns, approver=None):
    """A planned run whose writes a person has to approve."""
    return App(turns, DONE, planned=True, gate=True, approver=approver, store=store, journal=journal)


def shown(result):
    return sorted(n.outcome for n in result.verification.notices if n.subject == "call")


def replace_put(app, store):
    """What an approver was asked about is no longer what would run."""
    params = {"key": Param("str", max_len=40), "text": Param("str", max_len=200)}
    app.agent.runner.registry._tools["put"] = Tool("put", "write", params, store.put)


def _verified(store, journal):
    App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")


def _failed(store, journal):
    store.how_put = "rejects"
    _verified(store, journal)
    store.how_put = "ok"


def _denied(store, journal):
    planned(store, journal, one_write(), ScriptedApprover(False)).run(request_id="req-1")


def _cancelled(store, journal):
    asked = []

    def approve(*_):
        asked.append(True)
        return True

    planned(store, journal, one_write(), approve).run(request_id="req-1", cancel=lambda: bool(asked))


@pytest.mark.parametrize("prior", [_verified, _failed, _denied, _cancelled])
def test_a_changed_intent_with_nothing_unsettled_asks_nobody_and_fails(prior):
    store, journal = Store(), MemoryJournal()
    prior(store, journal)
    sent, approver = list(store.puts), ScriptedApprover(True)
    app = planned(store, journal, one_write("b"), approver)
    again = app.run(request_id="req-1")
    assert approver.seen == [] and app.sink.of_type("APPROVAL_REQUESTED") == [] and store.puts == sent
    assert rows(again) == [("note b", S.REFUSED, "request_conflict")]
    assert again.completion == Completion.FAILED and not again.ok


@pytest.mark.parametrize("how_put,how_get,first_state", [
    ("ack_lost", "crash", S.UNKNOWN_WRITE),
    ("ok", "crash", S.ACKNOWLEDGED_UNVERIFIED),
    ("silent", "ok", S.RECONCILIATION_REQUIRED),
    ("partial", "ok", S.PARTIALLY_COMPLETED),
])
def test_a_changed_intent_beside_an_unsettled_write_asks_nobody_and_is_unknown(how_put, how_get, first_state):
    store, journal = Store(put=how_put, get=how_get), MemoryJournal()
    final = first_state != S.RECONCILIATION_REQUIRED
    first = App(use(put()), DONE, store=store, journal=journal, final=final).run(request_id="req-1")
    entry = first.verification.entries[0]
    assert entry.current_state == first_state
    store.how_put, store.how_get, approver = "ok", "ok", ScriptedApprover(True)
    again = planned(store, journal, one_write("b"), approver).run(request_id="req-1")
    assert approver.seen == [] and len(store.puts) == 1
    assert rows(again) == [("note b", S.REFUSED, "request_conflict")]
    assert shown(again) == [S.RECONCILIATION_REQUIRED, S.REFUSED]
    assert again.completion == Completion.UNKNOWN and not again.ok
    assert journal.get(entry.action_id).current_state == first_state              # how it is shown, not what is stored
    later = App(DONE, store=store, journal=journal).run(request_id="req-1")
    assert later.completion == Completion.UNKNOWN and not later.ok


def test_a_changed_intent_while_the_first_write_is_in_flight_asks_nobody_and_is_unknown():
    journal, approver, seen = MemoryJournal(), ScriptedApprover(True), {}

    class Flying(Store):
        def put(self, key, text):
            if not seen:
                seen["other"] = planned(self, journal, one_write("b"), approver).run(request_id="req-1")
            return super().put(key, text)

    store = Flying()
    first = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    other = seen["other"]
    assert approver.seen == [] and store.puts == [("a", "hello")]
    assert rows(other) == [("note b", S.REFUSED, "request_conflict")] and other.completion == Completion.UNKNOWN
    assert shown(other) == [S.RECONCILIATION_REQUIRED, S.REFUSED] and first.completion == Completion.COMPLETED


def test_the_same_verified_intent_is_reused_and_nobody_is_asked_again():
    store, journal, approver = Store(), MemoryJournal(), ScriptedApprover(True)
    planned(store, journal, one_write()).run(request_id="req-1")
    again = planned(store, journal, one_write(), approver).run(request_id="req-1")
    assert len(approver.seen) == 0 and len(store.puts) == 1
    assert states(again) == [(S.REFUSED, "already_done")] and again.completion == Completion.COMPLETED and again.ok


@pytest.mark.parametrize("how_put,how_get", [("ack_lost", "crash"), ("ok", "crash")])
def test_an_unsettled_write_of_the_same_intent_is_put_to_nobody_and_not_sent(how_put, how_get):
    store, journal, approver = Store(put=how_put, get=how_get), MemoryJournal(), ScriptedApprover(True)
    planned(store, journal, one_write()).run(request_id="req-1")
    store.how_put, store.how_get = "ok", "ok"
    again = planned(store, journal, one_write(), approver).run(request_id="req-1")
    assert len(approver.seen) == 0 and len(store.puts) == 1
    assert states(again) == [(S.RECONCILIATION_REQUIRED, "reconciliation_required")]
    assert again.completion == Completion.UNKNOWN and not again.ok


def test_a_refused_conflict_is_never_counted_as_a_write():
    class Closing(MemoryJournal):
        """Another run of the request ends while the conflict is on record and not yet settled."""
        third = None

        def settle(self, action_id, state, **what):
            if self.third is None and self.get(action_id).target == "note b":
                self.third = App(DONE, store=self.store, journal=self).run(request_id="req-1")
            return super().settle(action_id, state, **what)

    store, journal = Store(), Closing()
    journal.store = store
    App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    conflicting = planned(store, journal, one_write("b")).run(request_id="req-1")
    entry = conflicting.verification.entries[0]
    assert entry.dispatched_at is None and entry.approval_state == "not_asked" and not entry.reconciliation_required
    assert journal.third.completion == Completion.FAILED                          # not "unknown": it can never be sent
    later = App(use(put("b")), DONE, store=store, journal=journal).run(request_id="req-1")
    assert rows(later) == [("note b", S.REFUSED, "request_conflict")] and later.completion == Completion.FAILED
    assert store.puts == [("a", "hello")] and journal.open_actions(entry.intent_key) == ()


@pytest.mark.parametrize("asks,expected", [(None, Completion.UNKNOWN), ("b", Completion.FAILED)])
def test_a_retry_during_the_approval_wait_is_never_a_success(asks, expected):
    store, journal, seen, other = Store(), MemoryJournal(), {}, ScriptedApprover(True)

    def approve(*_):
        app = App(DONE, store=store, journal=journal) if asks is None else planned(store, journal, one_write(asks), other)
        seen["retry"], seen["sent"] = app.run(request_id="req-1"), list(store.puts)
        return True

    first = planned(store, journal, one_write(), approve).run(request_id="req-1")
    retry = seen["retry"]
    assert retry.completion == expected and not retry.ok and other.seen == [] and seen["sent"] == []
    assert first.completion == Completion.COMPLETED and first.ok and store.puts == [("a", "hello")]
    if asks:
        assert rows(retry) == [("note b", S.REFUSED, "request_conflict")] and "note a" not in retry.text


@pytest.mark.parametrize("how", ["denied", "stale", "no_approver"])
def test_a_write_turned_down_after_it_was_written_down_keeps_one_entry(how):
    store, journal = Store(), MemoryJournal()
    app = planned(store, journal, one_write(), ScriptedApprover(False))
    if how == "no_approver":
        app.agent.approver = None
    if how == "stale":
        app.agent.approver = lambda *_: replace_put(app, store) or True
    result = app.run(request_id="req-1")
    assert [(e["current_state"], e["approval_state"], e["call_n"]) for e in journal.snapshot()] == [(S.REFUSED, how, 1)]
    assert result.completion == Completion.FAILED and store.puts == []


class Died(BaseException):
    """The process ends: nothing after this runs."""


@pytest.mark.parametrize("then,asked,sends,expected", [("a", 1, 1, Completion.COMPLETED), ("b", 0, 0, Completion.FAILED),
                                                       (None, 0, 0, Completion.FAILED)])
def test_a_process_that_dies_during_approval_leaves_the_id_tied_to_that_write(tmp_path, then, asked, sends, expected):
    file, store, approver = tmp_path / "journal.json", Store(), ScriptedApprover(True)

    def die(*_):
        raise Died

    with pytest.raises(Died), FileJournal(file) as journal:
        planned(store, journal, one_write(), die).run(request_id="req-1")
    with FileJournal(file) as journal:                                            # a new process
        assert [(e["current_state"], e["approval_state"]) for e in journal.snapshot()] == [(S.REQUESTED, "pending_approval")]
        app = App(DONE, store=store, journal=journal) if then is None else planned(store, journal, one_write(then), approver)
        result = app.run(request_id="req-1")
    assert len(approver.seen) == asked and len(store.puts) == sends and result.completion == expected


def test_without_a_request_id_nothing_is_written_down_before_approval():
    journal, seen = MemoryJournal(), []

    def approve(*_):
        seen.append(len(journal.snapshot()))
        return True

    result = planned(Store(), journal, one_write(), approve).run()
    assert seen == [0] and result.completion == Completion.COMPLETED


def test_a_second_run_during_a_two_write_plan_is_stopped_at_the_unrecorded_write():
    store, journal, seen, asked, second = Store(), MemoryJournal(), {}, [], ScriptedApprover(True)

    def approve(principal, request):
        asked.append(request.step_number)
        if len(asked) == 1:
            seen["second"] = planned(store, journal, TWO_WRITES, second).run(request_id="req-1")
        return True

    first = planned(store, journal, TWO_WRITES, approve).run(request_id="req-1")
    other = seen["second"]
    assert [why for _state, why in states(other)] == ["reconciliation_required", "request_conflict"]
    assert other.completion == Completion.UNKNOWN and not other.ok    # the first write is being approved: put to nobody else
    assert len(second.seen) == 0 and first.completion == Completion.COMPLETED
    later = planned(store, journal, TWO_WRITES).run(request_id="req-1")
    assert later.completion == Completion.COMPLETED and store.puts == [("a", "hello"), ("b", "hello")]


def test_a_write_waiting_for_approval_is_on_record_as_reserved():
    store, journal, seen, meanwhile = Store(), MemoryJournal(), [], {}

    def approve(principal, request):
        seen.append([(e["current_state"], e["approval_state"], e["dispatched_at"] is None) for e in journal.snapshot()])
        if request.step_number == 2:                                              # the first was turned down, the run goes on
            meanwhile["b"] = planned(store, journal, one_write("c")).run(request_id="req-1")
            meanwhile["nothing"] = App(DONE, store=store, journal=journal).run(request_id="req-1")
        return request.step_number == 2

    planned(store, journal, TWO_WRITES, approve).run(request_id="req-1")
    assert seen == [[(S.REQUESTED, "pending_approval", True)],
                    [(S.REQUESTED, "denied", True), (S.REQUESTED, "pending_approval", True)]]
    assert [(e["current_state"], e["approval_state"], e["call_n"]) for e in journal.snapshot()
            if e["target"] in ("note a", "note b")] == [                  # numbered after every call, the read-back included
        (S.REFUSED, "denied", 3), (S.VERIFIED, "approved", 1)]
    assert meanwhile["b"].completion == Completion.FAILED                         # "b" waits, "a" will never be sent
    assert meanwhile["nothing"].completion == Completion.UNKNOWN                  # "b" may still be sent


@pytest.mark.parametrize("ending,recorded", [("denied", "denied"), ("stale", "stale"), ("no_approver", "no_approver"),
                                             ("cancelled", "approved"), ("out_of_time", "approved")])
def test_a_reserved_request_id_is_not_released_by_how_the_first_run_ended(tmp_path, ending, recorded):
    file, store, approver = tmp_path / "journal.json", Store(), ScriptedApprover(True)
    with FileJournal(file) as journal:
        app, cancel, now = planned(store, journal, one_write(), ScriptedApprover(False)), None, [0.0]

        def later(*_):                                                            # yes, but too late
            now[0] = 10_000.0
            return True

        if ending == "no_approver":
            app.agent.approver = None
        elif ending == "stale":
            app.agent.approver = lambda *_: replace_put(app, store) or True
        elif ending == "cancelled":
            app.agent.approver, cancel = later, lambda: bool(now[0])
        elif ending == "out_of_time":
            app.agent.approver, app.agent.clock = later, lambda: now[0]
        app.run(request_id="req-1", cancel=cancel)
        (reserved,) = journal.snapshot()
        assert reserved["approval_state"] == recorded
        with pytest.raises(JournalError):                                         # a person's finding releases nothing
            journal.reconcile(reserved["action_id"], S.FAILED, by="someone")
    with FileJournal(file) as journal:                                            # nor does a new process
        again = planned(store, journal, one_write("b"), approver).run(request_id="req-1")
    assert approver.seen == [] and store.puts == [] and rows(again) == [("note b", S.REFUSED, "request_conflict")]
    assert again.completion == Completion.FAILED and not again.ok


def test_a_write_that_can_not_be_reserved_is_put_to_nobody_and_not_sent():
    class Full(MemoryJournal):
        def reserve(self, **what):
            raise OSError("disk")

    store, approver = Store(), ScriptedApprover(True)
    result = planned(store, Full(), one_write(), approver).run(request_id="req-1")
    assert approver.seen == [] and store.puts == [] and result.completion == Completion.FAILED and not result.ok


@pytest.mark.parametrize("missing", ["reserve", "answered"])
def test_a_journal_that_can_not_reserve_is_refused(missing):
    journal = MemoryJournal()
    setattr(journal, missing, None)
    with pytest.raises(ValueError):
        VerificationPolicy(journal=journal)


def test_a_write_approved_and_then_not_run_still_says_it_was_approved():
    # Before: the second step, the same write as the first, was put to the approver again after the first had been sent.
    # Now a write that was approved and sent is put to nobody again and is not sent again, so a person can not be led
    # into approving it a second time. What the test is named for is held with another write, "b", approved and then
    # given up: that approval stays on record.
    store, journal, approver = Store(), MemoryJournal(), ScriptedApprover(True)
    steps = plan(step_fixed("s1", "put", key="a", text="hello"), step_fixed("s2", "put", key="a", text="hello"),
                 step_fixed("s3", "put", key="b", text="hello"))
    result = App(steps, DONE, planned=True, gate=True, approver=approver, store=store, journal=journal).run(
        request_id="req-1", cancel=lambda: len(approver.seen) == 2)                     # given up once "b" is approved
    assert [asked.step_number for asked in approver.seen] == [1, 3]                     # step 2 was put to nobody
    assert result.stop == Stop.CANCELLED and [key for key, _text in store.puts] == ["a"]
    assert [(e["target"], e["current_state"], e["approval_state"]) for e in journal.snapshot()] == [
        ("note a", S.VERIFIED, "approved"), ("note a", S.REFUSED, "not_asked"), ("note b", S.CANCELLED, "approved")]


@pytest.mark.parametrize("request_id", ["req-1", ""])
def test_a_no_before_a_yes_for_the_same_write_is_still_reported(request_id):
    twice = plan(step_fixed("s1", "put", key="a", text="hello"), step_fixed("s2", "put", key="a", text="hello"))
    result = App(twice, DONE, planned=True, gate=True, approver=lambda principal, asked: asked.step_number == 2,
                 store=Store(), journal=MemoryJournal()).run(request_id=request_id)
    assert shown(result) == [S.REFUSED, S.VERIFIED] and result.completion == Completion.FAILED and not result.ok


def test_a_changed_intent_after_the_yes_and_before_the_send_is_unknown():
    other, seen = ScriptedApprover(True), {}

    class Window(MemoryJournal):
        def answered(self, action_id, approval_state):
            record = super().answered(action_id, approval_state)
            if not seen:
                seen["b"] = None
                seen["b"] = planned(store, self, one_write("b"), other).run(request_id="req-1")
                seen["sent"] = list(store.puts)
            return record

    store, journal = Store(), Window()
    first = planned(store, journal, one_write()).run(request_id="req-1")
    b = seen["b"]
    assert other.seen == [] and seen["sent"] == [] and rows(b) == [("note b", S.REFUSED, "request_conflict")]
    assert shown(b) == [S.RECONCILIATION_REQUIRED, S.REFUSED] and b.completion == Completion.UNKNOWN and not b.ok
    assert first.completion == Completion.COMPLETED and store.puts == [("a", "hello")]


def test_concurrent_runs_of_one_request_id_send_at_most_one_intent():
    for _ in range(20):
        store, journal, out, start = Store(), MemoryJournal(), [], threading.Barrier(6)

        def go(key):
            asked = []
            app = planned(store, journal, one_write(key), lambda *_: asked.append(True) or True)
            start.wait()
            out.append((key, asked, app.run(request_id="req-1")))

        threads = [threading.Thread(target=go, args=(key,)) for key in "aabbcc"]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        winner = journal.snapshot()[0]["target"]                    # who is written down first holds the id
        assert len(out) == 6 and len(store.puts) == 1 and winner == f"note {store.puts[0][0]}"
        for key, asked, result in out:
            if f"note {key}" != winner:
                assert not asked and not result.ok and result.completion in (Completion.FAILED, Completion.UNKNOWN)


def _run_and_be_killed(path, marks, where):
    """In its own process: a planned run that is killed at `where`, with nothing closed or cleaned up."""
    def die(at):
        if at == where:
            os._exit(9)

    class Killed(FileJournal):
        @staticmethod
        def _replace(source, target):
            reserving = b'"pending_approval"' in Path(source).read_bytes()
            if reserving:
                die("while-reserving")
            FileJournal._replace(source, target)
            if reserving:
                die("reserved")

        def answered(self, action_id, approval_state):
            record = super().answered(action_id, approval_state)
            die("approved")
            return record

    class Sending(Store):
        def put(self, key, text):
            die("sending")
            return super().put(key, text)

    def approve(*_):
        Path(marks).write_text("asked")
        die("asking")
        return True

    with Killed(path) as journal:
        planned(Sending(), journal, one_write(), approve).run(request_id="req-1")


@pytest.mark.parametrize("where,saved,asked,sent,expected", [
    # killed before the reservation was on disk: the first run asked nobody and sent nothing, so nothing holds the id
    ("while-reserving", [], 1, 1, Completion.COMPLETED),
    ("reserved", [(S.REQUESTED, "pending_approval")], 0, 0, Completion.FAILED),
    ("asking", [(S.REQUESTED, "pending_approval")], 0, 0, Completion.FAILED),
    ("approved", [(S.REQUESTED, "approved")], 0, 0, Completion.FAILED),
    ("sending", [(S.UNKNOWN_WRITE, "approved")], 0, 0, Completion.UNKNOWN),
])
def test_a_changed_intent_after_the_first_process_was_killed(tmp_path, where, saved, asked, sent, expected):
    file, marks = tmp_path / "journal.json", tmp_path / "asked"
    code = "import sys; from test_intent_identity import _run_and_be_killed as run; run(*sys.argv[1:])"
    env = dict(os.environ, PYTHONPATH=os.pathsep.join([str(Path(__file__).parent), *(p for p in sys.path if p)]))
    done = subprocess.run([sys.executable, "-B", "-c", code, str(file), str(marks), where], env=env, capture_output=True,
                          timeout=60)
    assert done.returncode == 9, done.stderr.decode(errors="replace")[-2000:]
    assert marks.exists() == (where not in ("while-reserving", "reserved"))
    store, approver = Store(), ScriptedApprover(True)
    with FileJournal(file) as journal:
        assert [(e["current_state"], e["approval_state"]) for e in journal.snapshot()] == saved
        result = planned(store, journal, one_write("b"), approver).run(request_id="req-1")
    assert (len(approver.seen), len(store.puts), result.completion) == (asked, sent, expected)
