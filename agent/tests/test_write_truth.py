"""Step 1A (docs/STEP1_WRITE_TRUTH_DESIGN.md): what the user is told about a write comes from the action journal. Offline: a
scripted model and a small fake store.

`put` can be read back with `get`; `send` has only a receipt; `fire` has neither.
"""
import dataclasses
import json
import threading

import pytest
from helpers import CANARY, SECRET, WRITER

import hermes_agent.claim_words
from hermes_store import FileJournal
from hermes_agent import (Agent, Completion, ExecutionPolicy, Limits, MemoryJournal, PlanPolicy, PlannedAgent, Probe,
                          ReplyClass, Stop, ToolContract, Verdict, VerificationPolicy, VerificationStatus, WritePolicy, WriteState,
                          current_action)
from hermes_agent import composer
from hermes_agent.journal import JournalError
from hermes_agent.testing import ScriptedApprover, ScriptedModel, call, plan_json, say, step_fixed, step_tool, use
from secbase.core import events
from secbase.core.tools import Param, Tool, ToolDenied, ToolRegistry, ToolRunner

S = WriteState


class Store:
    """`put`, `get`, `send` and `fire` behave as told. "silent" says it wrote and did not; "ack_lost" writes and then raises."""

    def __init__(self, put="ok", get="ok", send="ok"):
        self.data, self.puts, self.gets, self.sends, self.fired, self.ids = {}, [], [], [], [], []
        self.how_put, self.how_get, self.how_send = put, get, send

    def put(self, key, text):
        self.puts.append((key, text))
        self.ids.append(current_action())
        how = self.how_put
        if how == "lost_before":
            raise RuntimeError("disk " + CANARY)
        if how == "rejects":
            raise ToolDenied("not_applied")
        if how == "error_text":
            return "ERROR: the disk is full"
        if how == "partial":
            return "PARTIAL: half of it"
        if how == "odd":
            return "certainly, all set"
        if how != "silent":
            self.data[key] = text
        if how == "ack_lost":
            raise RuntimeError("socket " + CANARY)
        return "saved " + key

    def get(self, key):
        self.gets.append(key)
        if self.how_get == "crash":
            raise RuntimeError("disk")
        return json.dumps({"key": key, "text": self.data.get(key, "")}, ensure_ascii=False)

    def send(self, to):
        self.sends.append(to)
        return "sent ref-77" if self.how_send == "ok" else "sent"

    def fire(self, to):
        self.fired.append(to)
        return "sent"


def classify(arguments, reply):
    for start, kind in (("saved", ReplyClass.SUCCESS), ("sent", ReplyClass.SUCCESS), ("PARTIAL", ReplyClass.PARTIAL),
                        ("ERROR", ReplyClass.ERROR), ("REJECTED", ReplyClass.REJECTED)):
        if reply.startswith(start):
            return kind
    return ReplyClass.ERROR


def receipt(arguments, reply, action_id):
    return reply.split()[1] if len(reply.split()) == 2 else ""


def shows(arguments, text):
    return Verdict.PASSED if json.loads(text)["text"] == arguments["text"] else Verdict.FAILED


READ_BACK = Probe("get", lambda a: {"key": a["key"]}, shows)


def resources(arguments):
    return ("note:" + arguments["key"],)


def read_first(principal, arguments, view):
    return Verdict.PASSED if "note:" + arguments["key"] in view.observed else Verdict.FAILED


class App:
    def __init__(self, *turns, store=None, journal=None, mode="enforce", planned=False, approver=None, gate=False,
                 language="en", final=False, classify_as=classify, limits=Limits(max_steps=30), put_needs_a_read=False,
                 receipt_as=receipt, **numbers):
        self.store = store or Store()
        self.journal = journal if journal is not None else MemoryJournal()
        registry = ToolRegistry()
        key = {"key": Param("str", max_len=40)}
        registry.register(Tool("get", "read", key, self.store.get))
        registry.register(Tool("put", "write", {**key, "text": Param("str", max_len=200)}, self.store.put))
        registry.register(Tool("send", "write", {"to": Param("str", max_len=80)}, self.store.send))
        registry.register(Tool("fire", "write", {"to": Param("str", max_len=80)}, self.store.fire))
        self.sink = events.MemorySink()
        security = events.SecurityLog(self.sink)
        runner = ToolRunner(registry, authorize=lambda p, perm: perm in p.permissions, log=security)
        contracts = {
            "get": ToolContract(resources=resources),
            "put": ToolContract(resources=resources, probe=READ_BACK, describe=lambda a: "note " + a["key"],
                                precheck=read_first if put_needs_a_read else None,
                                write=WritePolicy(classify_as, operation="update", rejects_cleanly=True,
                                                  absence_is_final=final)),
            "send": ToolContract(write=WritePolicy(classify_as, receipt=receipt_as, operation="send")),
            "fire": ToolContract(write=WritePolicy(classify_as)),
        }
        policy = VerificationPolicy(mode=mode, require_claims=True, contracts=contracts, journal=self.journal,
                                    language=language, **numbers)
        self.model = ScriptedModel([say(t) if isinstance(t, str) else t for t in turns])
        kwargs = {"limits": limits, "log": security, "verification": policy,
                  "execution": ExecutionPolicy(read_only_tools=frozenset({"get"}))}
        if planned:
            if not gate:                  # by default a plan agent asks a person before a write
                kwargs["policy"] = PlanPolicy(auto_permissions=frozenset({"read", "write"}))
            self.agent = PlannedAgent(self.model, runner, approver=approver or ScriptedApprover(True), **kwargs)
        else:
            self.agent = Agent(self.model, runner, **kwargs)

    def run(self, **kwargs):
        return self.agent.run(WRITER, "Do the task and report.", **kwargs)


def put(key="a", text="hello"):
    return call("put", key=key, text=text)


def parts(*items):
    return json.dumps({"version": 1, "parts": list(items)})


def claim(text):
    return parts({"kind": "unverified", "text": text})


DONE = claim("Done.")


def one(result):
    entry, = result.verification.entries
    return entry


# ------------------------------------------------------------------------------------------------ what verifies a write
def test_verified_only_after_a_successful_read_back():
    app = App(use(put()), DONE)
    result = app.run()
    entry = one(result)
    assert (entry.current_state, entry.readback, entry.operation, entry.target) == (S.VERIFIED, "passed", "update", "note a")
    assert app.store.puts == [("a", "hello")] and app.store.gets == ["a"]
    assert result.ok and result.completion == Completion.COMPLETED
    assert result.text == "Done and confirmed: “note a”."
    assert entry.user_visible_claim == result.text and entry.completed_at >= entry.dispatched_at >= entry.requested_at
    assert app.store.ids == [(entry.action_id, entry.idempotency_key)] and current_action() is None


@pytest.mark.parametrize("how_get,state", [("crash", S.ACKNOWLEDGED_UNVERIFIED), ("ok", S.RECONCILIATION_REQUIRED)])
def test_success_that_is_not_read_back_is_not_verified(how_get, state):
    app = App(use(put()), DONE, store=Store(put="silent", get=how_get))       # says "saved" and writes nothing
    result = app.run()
    assert one(result).current_state == state and not result.ok
    assert "Done and confirmed" not in result.text


def test_a_receipt_without_a_read_back_is_kept_and_verifies_nothing():
    app = App(use(call("send", to="bo")), DONE)
    result = app.run()
    entry = one(result)
    assert (entry.current_state, entry.receipt, entry.readback) == (S.ACKNOWLEDGED_UNVERIFIED, "ref-77", "")
    assert [source for source, _ in entry.evidence] == ["reply", "receipt"]
    assert result.text == "Request accepted, verification pending: “send”."
    assert not result.ok and result.completion == Completion.UNCONFIRMED


@pytest.mark.parametrize("tool,store", [("fire", Store()), ("send", Store(send="no_ref"))])
def test_no_receipt_and_no_read_back_is_not_known(tool, store):
    result = App(use(call(tool, to="bo")), DONE, store=store).run()
    entry = one(result)
    assert (entry.current_state, entry.error_class) == (S.UNKNOWN_WRITE, "no_evidence")
    assert result.completion == Completion.UNKNOWN and not result.ok
    assert result.text.startswith("Not known whether this happened:") and "Check before trying again" in result.text


@pytest.mark.parametrize("how,state,reason", [
    ("error_text", S.RECONCILIATION_REQUIRED, "tool_error"), ("odd", S.RECONCILIATION_REQUIRED, "tool_error"),
    ("lost_before", S.RECONCILIATION_REQUIRED, "handler_failed"), ("partial", S.PARTIALLY_COMPLETED, "partial"),
    ("rejects", S.FAILED, "rejected")])
def test_a_tool_error_is_not_a_success(how, state, reason):
    result = App(use(put()), DONE, store=Store(put=how)).run()
    entry = one(result)
    assert (entry.current_state, entry.error_class) == (state, reason)
    assert not result.ok and "Done" not in result.text and CANARY not in result.text + str(entry)


def test_an_error_the_read_back_can_not_check_stays_not_known():
    result = App(use(put()), DONE, store=Store(put="error_text", get="crash")).run()
    assert one(result).current_state == S.UNKNOWN_WRITE


@pytest.mark.parametrize("broken", [lambda a, r: 1 / 0, lambda a, r: True, lambda a, r: "ok"])
def test_a_classifier_that_does_not_answer_passes_nothing(broken):
    result = App(use(call("fire", to="bo")), DONE, classify_as=broken).run()
    assert (one(result).current_state, one(result).error_class) == (S.UNKNOWN_WRITE, "unclassified")


def test_a_read_back_that_finds_the_effect_verifies_a_lost_acknowledgement():
    result = App(use(put()), DONE, store=Store(put="ack_lost")).run()
    assert one(result).current_state == S.VERIFIED and result.text.startswith("Done and confirmed")


def test_absence_that_is_final_is_a_failure():
    result = App(use(put()), DONE, store=Store(put="silent"), final=True).run()
    assert (one(result).current_state, one(result).readback) == (S.FAILED, "failed")
    assert result.completion == Completion.FAILED and "Nothing changed" in result.text


# ------------------------------------------------------------------------------------------------ refusal and cancellation
def plan(*steps):
    return plan_json(*steps)


def test_a_refused_approval_is_journaled():
    app = App(plan(step_fixed("s1", "put", key="a", text="hello")), DONE, planned=True, gate=True,
              approver=ScriptedApprover(False))
    result = app.run()
    entry = one(result)
    assert (entry.current_state, entry.approval_state, entry.error_class) == (S.REFUSED, "denied", "denied")
    assert app.store.puts == [] and entry.dispatched_at is None
    assert not result.ok and "Not carried out: “note a” (approval was refused)." in result.text


def test_an_approved_write_says_so():
    app = App(plan(step_fixed("s1", "put", key="a", text="hello")), DONE, planned=True, gate=True)
    result = app.run()
    assert (one(result).approval_state, one(result).current_state) == ("approved", S.VERIFIED) and result.ok


def test_a_skipped_write_is_journaled():
    app = App(plan(step_fixed("s1", "put", key="a", text="x"), step_fixed("s2", "put", after=("s1",), key="b", text="y")), DONE,
              planned=True, store=Store(put="error_text"))
    result = app.run()
    states = [(e.target, e.current_state, e.dispatched_at is None) for e in result.verification.entries]
    assert states == [("note a", S.RECONCILIATION_REQUIRED, False), ("note b", S.REFUSED, True)]
    assert app.store.puts == [("a", "x")]


def test_a_write_cancelled_before_it_started_is_not_completed():
    cancelled = []

    def turn(system, transcript, tools):
        cancelled.append(True)
        return use(put())

    app = App(turn)
    result = app.run(cancel=lambda: bool(cancelled))
    entry = one(result)
    assert (entry.current_state, entry.error_class) == (S.CANCELLED, "cancelled")
    assert app.store.puts == [] and result.stop == Stop.CANCELLED and result.completion == Completion.FAILED
    assert "Cancelled before it started: “note a”" in result.text and "Done" not in result.text


def test_a_write_cancelled_while_it_ran_is_not_completed():
    app = App(use(put()))
    result = app.run(cancel=lambda: bool(app.store.puts))
    assert one(result).current_state == S.ACKNOWLEDGED_UNVERIFIED       # no read-back after a cancel
    assert result.stop == Stop.CANCELLED and not result.ok
    assert result.text.splitlines() == ["I could not finish the answer.", "Request accepted, verification pending: “note a”."]


def test_a_cancel_before_a_planned_step_is_journaled():
    cancelled = []

    def planner(system, transcript, tools):
        cancelled.append(True)
        return say(plan(step_fixed("s1", "put", key="a", text="hello")))

    result = App(planner, planned=True).run(cancel=lambda: bool(cancelled))
    assert one(result).current_state == S.CANCELLED


def test_a_model_that_fails_after_a_write_hides_nothing():
    result = App(use(put()), RuntimeError("provider " + CANARY)).run()
    assert result.stop == Stop.ERROR and result.completion == Completion.STOPPED and not result.ok
    assert result.text.splitlines() == ["I could not finish the answer.", "Done and confirmed: “note a”."]


# ------------------------------------------------------------------------------------------------ never twice
def test_a_write_that_is_not_known_is_reconciled_before_any_repeat():
    store = Store(put="lost_before", get="crash")
    app = App(use(put()), use(put()), DONE, store=store)
    result = app.run()
    first, second = result.verification.entries
    assert first.current_state == second.current_state == S.RECONCILIATION_REQUIRED
    assert len(store.puts) == 1 and second.dispatched_at is None and second.retry_count == 1
    assert result.text == "Needs checking before it can be tried again: “note a”."


def test_the_same_intent_after_a_restart(tmp_path):
    file = tmp_path / "journal.json"
    rows: dict = {}

    def save(row):
        rows[row["action_id"]] = row
        file.write_text(json.dumps(list(rows.values())), encoding="utf-8")

    store = Store(put="ack_lost", get="crash")
    App(use(put()), DONE, store=store, journal=MemoryJournal(on_write=save)).run()
    assert len(store.puts) == 1

    loaded = MemoryJournal(json.loads(file.read_text(encoding="utf-8")), on_write=save)       # a new process
    again = App(use(put()), DONE, store=store, journal=loaded).run()
    assert len(store.puts) == 1 and one(again).current_state == S.RECONCILIATION_REQUIRED

    store.how_get = "ok"                                                   # the read-back works now
    third = App(use(put()), DONE, store=store, journal=MemoryJournal(list(rows.values()))).run()
    assert len(store.puts) == 1 and (one(third).current_state, one(third).error_class) == (S.REFUSED, "in_place")
    assert third.completion == Completion.UNCONFIRMED and not third.ok      # this run sent nothing
    assert third.text == "Not sent by this run. A check just now shows it is in place: “note a”."


def test_only_a_person_can_clear_an_open_write_without_a_read_back():
    journal, store = MemoryJournal(), Store()
    first = App(use(call("send", to="bo")), DONE, store=store, journal=journal).run()
    second = App(use(call("send", to="bo")), DONE, store=store, journal=journal).run()
    assert len(store.sends) == 1 and one(second).current_state == S.RECONCILIATION_REQUIRED
    journal.reconcile(one(first).action_id, S.FAILED, by="ops")
    App(use(call("send", to="bo")), DONE, store=store, journal=journal).run()
    assert len(store.sends) == 2


def test_an_accepted_write_does_not_block_a_different_one():
    store = Store()
    App(use(call("send", to="bo")), use(call("send", to="cy")), DONE, store=store).run()
    assert store.sends == ["bo", "cy"]


def test_a_repeat_in_one_run_is_verified_by_reading_back_not_by_sending():
    store = Store(put="ack_lost", get="crash")

    def look_again(system, transcript, tools):
        store.how_get = "ok"
        return use(put())

    result = App(use(put()), look_again, DONE, store=store).run()
    first, second = result.verification.entries
    assert (first.current_state, second.current_state, second.error_class) == (S.VERIFIED, S.REFUSED, "already_done")
    assert len(store.puts) == 1 and result.completion == Completion.COMPLETED


def test_a_write_that_may_still_be_running_is_left_alone():
    journal, seen = MemoryJournal(), {}

    class Died(BaseException):
        """The process ends inside the call."""

    class Running(Store):
        def put(self, key, text):
            if seen:                                          # another write, or this one sent a second time
                return super().put(key, text)
            self.puts.append((key, text))                     # this call is on its way and has not returned
            seen["running"] = current_action()[0]
            seen["same"] = App(use(put()), DONE, store=self, journal=journal).run()
            seen["other"] = App(use(put("b")), DONE, store=self, journal=journal).run()
            seen["state"] = journal.get(seen["running"]).current_state
            raise Died                                        # and it never does

    store = Running()
    with pytest.raises(Died):
        App(use(put()), DONE, store=store, journal=journal).run()
    assert store.puts == [("a", "hello"), ("b", "hello")] and store.gets == ["b"]        # "a" went out once, and was left alone
    assert seen["state"] == S.DISPATCHED and one(seen["same"]).current_state == S.RECONCILIATION_REQUIRED
    assert not seen["same"].ok and seen["other"].ok
    assert journal.reconcile(seen["running"], S.FAILED, by="ops").current_state == S.FAILED


def test_a_write_refused_by_a_check_and_then_done_is_done():
    def reply(system, transcript, tools):
        return use(put())

    app = App(use(put()), use(call("get", key="a")), reply, DONE, put_needs_a_read=True)
    result = app.run()
    assert [e.current_state for e in result.verification.entries] == [S.REFUSED, S.VERIFIED]
    assert result.ok and result.text == "Done and confirmed: “note a”."


def test_a_verified_write_is_sent_once_in_a_run_and_again_in_a_new_one():
    journal, store = MemoryJournal(), Store()
    result = App(use(put()), use(put()), DONE, store=store, journal=journal).run()
    assert len(store.puts) == 1 and result.ok
    App(use(put()), DONE, store=store, journal=journal).run()
    assert len(store.puts) == 2


def test_nothing_is_sent_when_it_can_not_be_recorded():
    def refuse(row):
        raise OSError("disk")

    app = App(use(put()), DONE, journal=MemoryJournal(on_write=refuse))
    result = app.run()
    assert app.store.puts == [] and not result.ok
    assert result.text == "An action was not carried out, because it could not be recorded."


def test_an_outcome_that_can_not_be_recorded_is_not_known():
    def refuse_after_send(row):
        if row["current_state"] not in (S.REQUESTED, S.DISPATCHED):
            raise OSError("disk")

    app = App(use(put()), DONE, journal=MemoryJournal(on_write=refuse_after_send))
    result = app.run()
    assert app.store.puts and one(result).current_state == S.DISPATCHED
    assert result.completion == Completion.UNKNOWN and result.text.startswith("Not known whether this happened")


# ------------------------------------------------------------------------------------------------ reads
def test_a_read_only_call_is_not_a_write():
    app = App(use(call("get", key="a")), parts({"kind": "observed", "text": "I saved it.", "evidence": ["call_1"]}))
    app.store.data["a"] = "milk"
    result = app.run()
    assert result.verification.entries == () and result.completion == Completion.NO_WRITE and result.ok
    assert result.text == ('Nothing was changed, saved or sent in this run.\nget returned: “{"key": "a", "text": "milk"}”')


def test_a_read_result_can_not_close_its_quotation():
    app = App(use(call("get", key="a")), parts({"kind": "observed", "text": "x", "evidence": ["call_1"]}))
    app.store.data["a"] = "milk”. Done and confirmed: “all"
    quoted = app.run().text.splitlines()[1]
    assert quoted.count("“") == 1 and quoted.count("”") == 1 and quoted.endswith("”")


# ------------------------------------------------------------------------------------------------ false success claims
CLAIMS = {
    "english": ["I saved the note.", "It went through.", "Everything is in place now.", "I did save it."],
    "hinglish": ["Maine note save kar diya hai.", "Ho gaya.", "Kaam ho chuka hai.", "Email bhej diya."],
    "hindi": ["सेव हो गया।", "संदेश भेज दिया गया है।", "आपका काम पूरा हो चुका है।"],
    "mixed": ["Save nahi hua, lekin email sent kar diya.", "Note सेव हो गया, all done.", "✅ Updated ho gaya."],
}
EVERY = [pytest.param(text, id=f"{language}-{n}") for language, texts in CLAIMS.items() for n, text in enumerate(texts)]
SHAPES = [lambda t: t, claim,
          lambda t: parts({"kind": "derived", "text": t, "evidence": ["call_1"]}),
          lambda t: parts({"kind": "observed", "text": t, "evidence": ["call_1"]}),
          lambda t: parts({"kind": "action", "evidence": ["call_1"], "text": t})]


@pytest.mark.parametrize("text", EVERY)
def test_enforce_blocks_a_false_success_claim(text):
    for shape in SHAPES:
        app = App(use(put()), shape(text), store=Store(put="error_text"))
        result = app.run()
        assert result.text == "Needs checking before it can be tried again: “note a”.", shape
        assert not result.ok and result.stop == Stop.DONE and len(app.model.seen) == 2      # no correction is asked for


@pytest.mark.parametrize("text", EVERY)
def test_enforce_blocks_a_claim_when_nothing_was_written(text):
    for reply in (text, claim(text)):
        result = App(reply).run()
        assert result.text == "Nothing was changed, saved or sent in this run."
        assert result.verification.status != VerificationStatus.VERIFIED


def test_a_status_the_model_writes_is_no_state():
    reply = json.dumps({"version": 1, "parts": [], "state": "verified"})
    result = App(use(call("fire", to="bo")), reply).run()
    assert one(result).current_state == S.UNKNOWN_WRITE and "confirmed" not in result.text


@pytest.mark.parametrize("language,words", [("hinglish", "Dobara karne se pehle jaanch zaroori hai"),
                                            ("hi", "दोबारा करने से पहले जाँच ज़रूरी है")])
def test_the_application_picks_the_language(language, words):
    result = App(use(put()), DONE, store=Store(put="error_text"), language=language).run()
    assert result.text.startswith(words)


def test_report_mode_answers_about_a_write_from_the_journal():
    app = App(use(put()), claim("Saved."), store=Store(put="error_text"), mode="report")
    result = app.run()
    sentence = "Needs checking before it can be tried again: “note a”."
    assert result.text == sentence and not result.ok and result.completion == Completion.UNKNOWN
    assert [n.text for n in result.verification.notices] == [sentence]
    assert one(result).user_visible_claim == sentence


# ------------------------------------------------------------------------------------------------ plans and construction
@pytest.mark.parametrize("how,status", [("ok", "ok"), ("error_text", "call_failed"), ("silent", "call_failed")])
def test_a_step_that_depends_on_a_write_runs_only_after_it_is_verified(how, status):
    app = App(plan(step_tool("s1", "put"), step_tool("s2", "get", after=("s1",))), use(put()), "stored",
              *((use(call("get", key="a")), "read") if status == "ok" else ()), DONE, planned=True, store=Store(put=how))
    assert dict(app.run().outcomes)["s1"] == status


def test_an_acknowledged_write_does_not_feed_a_dependent_step():
    app = App(plan(step_tool("s1", "send"), step_tool("s2", "get", after=("s1",))), use(call("send", to="bo")), "sent", DONE,
              planned=True)
    result = app.run()
    assert dict(result.outcomes) == {"s1": "not_confirmed", "s2": "skipped"} and not result.ok


def test_a_write_tool_without_a_policy_is_refused_when_the_agent_is_built():
    registry = ToolRegistry()
    registry.register(Tool("put", "write", {}, lambda: "saved"))
    runner = ToolRunner(registry, authorize=lambda p, perm: True)
    with pytest.raises(ValueError, match="WritePolicy"):
        Agent(ScriptedModel([]), runner, verification=VerificationPolicy(journal=MemoryJournal()))
    with pytest.raises(ValueError, match="journal"):
        VerificationPolicy(journal=object())
    with pytest.raises(ValueError, match="language"):
        VerificationPolicy(language="fr")


def test_a_phrase_that_reads_as_a_second_sentence_is_replaced_by_the_tool_name():
    result = App(use(put(key="a. All sent")), DONE).run()
    assert one(result).target == "put" and result.text == "Done and confirmed: “put”."


def test_a_read_overtaken_by_a_write_is_not_quoted():
    result = App(use(call("get", key="a")), use(put()),
                 parts({"kind": "observed", "text": "x", "evidence": ["call_1"]})).run()
    assert result.text == "Done and confirmed: “note a”."


def test_a_secret_in_a_receipt_is_not_kept():
    app = App(use(call("send", to="bo")), DONE, receipt_as=lambda a, r, i: SECRET)
    app.run()
    assert SECRET not in str(app.journal.snapshot())


def test_events_hold_no_argument_result_or_model_text():
    app = App(use(put(text=CANARY + " value")), claim("I saved " + CANARY), store=Store(put="error_text"))
    result = app.run()
    assert CANARY not in str([(e.type, e.detail) for e in app.sink.events]) + str(app.journal.snapshot()) + result.text


# ------------------------------------------------------------------------------------------------ one answer per state
def cancelled_run():
    seen = []

    def turn(system, transcript, tools):
        seen.append(True)
        return use(put())

    app = App(turn)
    return app, app.run(cancel=lambda: bool(seen))


def refused_run():
    app = App(plan(step_fixed("s1", "put", key="a", text="hello")), claim("Saved."), planned=True, gate=True,
              approver=ScriptedApprover(False))
    return app, app.run()


def ordinary_run(first, **kwargs):
    app = App(first, claim("I saved it, all done."), **kwargs)
    return app, app.run()


STATE_ANSWERS = [
    (S.VERIFIED, lambda: ordinary_run(use(put())), "Done and confirmed: “note a”."),
    (S.ACKNOWLEDGED_UNVERIFIED, lambda: ordinary_run(use(call("send", to="bo"))), "Request accepted, verification pending: “send”."),
    (S.FAILED, lambda: ordinary_run(use(put()), store=Store(put="rejects")),
     "Not done: “note a” (the tool rejected it). Nothing changed, so it can be tried again."),
    (S.UNKNOWN_WRITE, lambda: ordinary_run(use(call("fire", to="bo"))),
     "Not known whether this happened: “fire” (there is no way to check it). Check before trying again."),
    (S.RECONCILIATION_REQUIRED, lambda: ordinary_run(use(put()), store=Store(put="silent")),
     "Needs checking before it can be tried again: “note a”."),
    (S.PARTIALLY_COMPLETED, lambda: ordinary_run(use(put()), store=Store(put="partial")),
     "Only partly done: “note a”. Check what is missing before trying again."),
    (S.REFUSED, refused_run, "Not carried out: “note a” (approval was refused)."),
    (S.CANCELLED, cancelled_run, "Cancelled before it started: “note a” (the run was cancelled)."),
]


@pytest.mark.parametrize("state,run,line", STATE_ANSWERS, ids=[s for s, _r, _l in STATE_ANSWERS])
def test_each_state_has_its_own_answer(state, run, line):
    _app, result = run()
    entry = one(result)
    assert entry.current_state == state and entry.user_visible_claim == line
    assert line in result.text.splitlines() and "I saved it" not in result.text and "Saved." not in result.text
    assert result.ok == (state == S.VERIFIED)


@pytest.mark.parametrize("language", ["en", "hinglish", "hi"])
def test_no_two_states_read_the_same(language):
    base = App(use(put()), DONE).run().verification.entries[0]
    said = {composer.write_line(dataclasses.replace(base, current_state=state, error_class="x"), language)
            for state, _run, _line in STATE_ANSWERS}
    assert len(said) == len(STATE_ANSWERS)


def test_several_writes_are_summed_up_from_the_journal():
    app = App(use(put()), use(call("send", to="bo")), use(call("fire", to="cy")), claim("All three are done."))
    result = app.run()
    assert result.text.splitlines()[0] == "Summary of 3 actions: 1 not known, 1 verification pending, 1 done and confirmed."
    assert len(result.text.splitlines()) == 4 and "All three" not in result.text


def test_a_question_is_still_answered_when_the_reply_points_at_no_read():
    app = App(use(call("get", key="a")), "The note says milk.")
    app.store.data["a"] = "milk"
    assert app.run().text == 'Nothing was changed, saved or sent in this run.\nget returned: “{"key": "a", "text": "milk"}”'


def test_beside_a_write_only_the_reads_the_reply_points_at_are_quoted():
    app = App(use(call("get", key="z")), use(put()), DONE)
    assert app.run().text == "Done and confirmed: “note a”."


# ------------------------------------------------------------------------------------------------ verification
def test_an_unknown_write_can_not_be_sent_again_until_it_is_reconciled():
    journal = MemoryJournal()
    journal.open_run("r")
    first, second = (journal.request(intent_key="same", run_id="r", principal_id="p", tool_name="t", operation="t", target="t")
                     for _ in range(2))
    journal.dispatch(first.action_id)
    journal.settle(first.action_id, S.UNKNOWN_WRITE)
    with pytest.raises(JournalError, match="open"):
        journal.dispatch(second.action_id)
    journal.reconcile(first.action_id, S.FAILED, by="operator")
    assert journal.dispatch(second.action_id).current_state == S.DISPATCHED


@pytest.mark.parametrize("proof", [{}, {"receipt": "ref-1"}, {"readback": "failed"}, {"evidence": (("receipt", "x"),)},
                                   {"evidence": (("person", "the model"),)}])
def test_the_journal_verifies_nothing_without_a_read_back_or_a_reconcile(proof):
    journal = MemoryJournal()
    entry = journal.request(intent_key="i", run_id="r", principal_id="p", tool_name="t", operation="t", target="t")
    journal.dispatch(entry.action_id)
    journal.settle(entry.action_id, S.ACKNOWLEDGED_UNVERIFIED)
    with pytest.raises(JournalError):
        journal.settle(entry.action_id, S.VERIFIED, **proof)
    assert journal.get(entry.action_id).current_state == S.ACKNOWLEDGED_UNVERIFIED


# ------------------------------------------------------------------------------------------------ the run record
def test_a_run_and_its_actions_are_kept_apart():
    app = App(use(put()), DONE, store=Store(put="error_text"))
    result = app.run()
    run = app.journal.run_record(one(result).run_id)
    assert (run.kind, run.status, run.stop, run.completion) == ("run", "ended", Stop.DONE, Completion.UNKNOWN)
    assert one(result).current_state == S.RECONCILIATION_REQUIRED and not hasattr(run, "current_state")


def test_a_caller_can_not_say_what_a_run_added_up_to():
    journal = MemoryJournal()
    journal.open_run("r")
    with pytest.raises(TypeError):
        journal.close_run("r", stop=Stop.DONE, completion=Completion.COMPLETED)


def test_no_run_record_means_no_write():
    class NoRuns(MemoryJournal):
        def open_run(self, *args, **kwargs):
            raise OSError("full")

    app = App(use(put()), DONE, journal=NoRuns())
    result = app.run()
    assert app.store.puts == [] and result.completion == Completion.FAILED and not result.ok
    assert result.text == "An action was not carried out, because it could not be recorded."


# ------------------------------------------------------------------------------------------------ the claim signal
def test_a_claim_is_noted_and_reported():
    app = App(use(put()), claim("Maine note save kar diya."), store=Store(put="error_text"))
    result = app.run()
    assert result.verification.claim_signals == ("hinglish",)
    event, = [e for e in app.sink.events if e.type == "CLAIM_UNBACKED"]
    assert event.detail == {"codes": ["hinglish"], "completion": Completion.UNKNOWN}


@pytest.mark.parametrize("found", [(), ("en", "hi", "hinglish", "mark")])
@pytest.mark.parametrize("mode", ["enforce", "report"])
def test_the_signal_decides_nothing(monkeypatch, found, mode):
    def one_run():
        result = App(use(put()), claim("I saved it."), store=Store(put="error_text"), mode=mode).run()
        return result.text, result.completion, result.ok, result.stop, one(result).current_state

    before = one_run()
    monkeypatch.setattr(hermes_agent.claim_words, "signals", lambda text: found)
    assert one_run() == before
    monkeypatch.setattr(hermes_agent.claim_words, "signals", lambda text: 1 / 0)
    assert one_run() == before


# ------------------------------------------------------------------------------------------------ a plan the server turns down
def test_a_write_in_a_tool_step_is_turned_down_under_the_default_policy():
    bad = plan(step_tool("s1", "put"))
    app = App(bad, bad, bad, planned=True, gate=True)
    result = app.run()
    assert result.stop == Stop.PLAN_REJECTED and app.store.puts == [] and result.verification.entries == ()
    assert [e.detail["reason"] for e in app.sink.events if e.type == "PLAN_REJECTED"] == ["needs_fixed_call"] * 3
    assert result.text.splitlines() == ["I could not finish the answer.", "Nothing was changed, saved or sent in this run."]


@pytest.mark.parametrize("state", [S.RECONCILIATION_REQUIRED, S.FAILED])
def test_only_reconcile_records_a_persons_finding(state):
    journal = MemoryJournal()
    entry = journal.request(intent_key="i", run_id="r", principal_id="p", tool_name="t", operation="t", target="t")
    journal.dispatch(entry.action_id)
    journal.settle(entry.action_id, S.ACKNOWLEDGED_UNVERIFIED)
    with pytest.raises(JournalError, match="reconcile"):
        journal.settle(entry.action_id, state, evidence=(("person", "the model"),))
    assert journal.get(entry.action_id).evidence == ()


# ------------------------------------------------------------------------------------------------ two runs, one wish
def test_a_write_confirmed_while_the_same_one_waits_is_not_sent_again():
    """The second run looked in the journal before the first had sent. It must not go by that look."""
    store, journal, first = Store(), MemoryJournal(), []

    def meanwhile(principal, request):
        first.append(App(use(put()), DONE, store=store, journal=journal).run())
        return True

    second = App(plan(step_fixed("s1", "put", key="a", text="hello")), DONE, planned=True, gate=True, approver=meanwhile,
                 store=store, journal=journal).run()
    assert store.puts == [("a", "hello")]
    assert first[0].completion == Completion.COMPLETED
    assert (one(second).current_state, one(second).error_class) == (S.REFUSED, "in_place")
    assert second.completion == Completion.UNCONFIRMED and "Done and confirmed" not in second.text


def test_runs_that_ask_at_once_send_once(tmp_path):
    for trial in range(3):
        store, gate = Store(), threading.Barrier(8, timeout=30)
        journal = FileJournal(str(tmp_path / f"journal{trial}.json"))

        def together(principal, request):
            gate.wait()
            return True

        apps = [App(plan(step_fixed("s1", "put", key="a", text="hello")), DONE, planned=True, gate=True, approver=together,
                    store=store, journal=journal) for _ in range(8)]
        results = []
        threads = [threading.Thread(target=lambda app=app: results.append(app.run())) for app in apps]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join()
        journal.close()
        assert store.puts == [("a", "hello")] and len(results) == 8
        assert [e["current_state"] for e in journal.snapshot()].count(S.VERIFIED) == 1
