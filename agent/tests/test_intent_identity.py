"""M1: what makes two writes the same one, and what an application's `request_id` adds.

Offline: the scripted model and fake tools. Without a `request_id` nothing here promises that a write happens only once, and
with one the promise stops at this journal: what a provider does with a second delivery is the provider's.
"""
import threading
import time
from dataclasses import dataclass

import pytest
from helpers import WRITER, Principal
from test_write_truth import DONE, App, Store, classify, plan, put

from hermes_agent import (Agent, Completion, ExecutionPolicy, MemoryJournal, Stop, ToolContract, VerificationPolicy,
                          WritePolicy, WriteState, current_action)
from hermes_agent.journal import intent_key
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


def one_call(tool, arguments, journal, principal=WRITER, resources=None, **kwargs):
    """A run of its own that asks for `tool` once."""
    registry = ToolRegistry()
    registry.register(tool)
    runner = ToolRunner(registry, authorize=lambda p, perm: perm in p.permissions)
    policy = VerificationPolicy(mode="enforce", require_claims=True, journal=journal,
                                contracts={tool.name: ToolContract(resources=resources, write=WritePolicy(classify))})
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
    app = App(steps, DONE, planned=True, gate=True, approver=ScriptedApprover(False), store=store, journal=journal,
              on_escalate=lambda principal, what: told.append(what))
    again = app.run(request_id="req-1")
    assert len(store.puts) == 1 and again.completion == Completion.UNKNOWN and not again.ok
    assert "Not carried out: “note a” (approval was refused)." in again.text
    assert "Not known whether this happened: “note a”" in again.text
    assert [state for _n, _tool, state in told[0].writes] == [S.REFUSED, S.UNKNOWN_WRITE]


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


@pytest.mark.parametrize("inner,sends,reason", [("req-2", 2, ""), ("req-1", 1, "already_done"), ("", 1, "in_place")])
def test_two_runs_that_overlap(inner, sends, reason):
    store, journal = Store(), MemoryJournal()
    outer = "req-1"

    def meanwhile(principal, request):
        App(use(put()), DONE, store=store, journal=journal).run(request_id=inner)
        return True

    app = App(plan(step_fixed("s1", "put", key="a", text="hello")), DONE, planned=True, gate=True, approver=meanwhile,
              store=store, journal=journal)
    result = app.run(request_id=outer)
    assert len(store.puts) == sends and [why for _state, why in states(result)] == [reason]


def test_the_same_request_id_of_another_principal_is_another_request():
    store, journal = Store(), MemoryJournal()
    App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    app = App(use(put("a", "other")), DONE, store=store, journal=journal)
    result = app.agent.run(Principal("someone", WRITER.permissions), "Do the task and report.", request_id="req-1")
    assert len(store.puts) == 2 and result.completion == Completion.COMPLETED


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


@pytest.mark.parametrize("request_id", ["req-1", ""])
@pytest.mark.parametrize("tenant_field", ["tenant_id", "org_id"])
def test_the_same_user_id_in_another_tenant_is_another_caller(tmp_path, tenant_field, request_id):
    journal = MemoryJournal()
    saver = Saver(tmp_path, journal)
    person_confirms(journal, saver.run({"path": "a.txt"}, member(tenant_field, "north"), request_id=request_id))
    other = saver.run({"path": "a.txt"}, member(tenant_field, "south"), request_id=request_id)
    assert len(saver.sent) == 2 and states(other) == [SENT]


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
    person_confirms(journal, saver.run({"path": "a.txt"}, member("tenant_id", "north"), request_id="req-1"))
    again = saver.run({"path": "a.txt"}, member("tenant_id", "north"), request_id="req-1")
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


def test_a_write_that_was_turned_down_as_a_conflict_is_not_left_over():
    store, journal = Store(), MemoryJournal()
    App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    App(use(put("z", "other")), DONE, store=store, journal=journal).run(request_id="req-1")
    again = App(use(put()), DONE, store=store, journal=journal).run(request_id="req-1")
    assert again.completion == Completion.COMPLETED and again.ok and len(store.puts) == 1


def test_a_write_another_run_has_asked_for_and_not_yet_sent_is_not_called_not_done():
    journal = MemoryJournal()
    for run_id in ("first", "retry"):
        journal.open_run(run_id)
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
