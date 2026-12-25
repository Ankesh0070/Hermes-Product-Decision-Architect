"""Self-verification V3b (docs/V3B_ENFORCE_DESIGN.md): `enforce` does not deliver an answer that fails a check. Offline: a
scripted model, an in-memory store, no network.

VC numbers are the cases of the V3 design, here in their `enforce` column; E numbers are the new cases of section 11.
"""
import json
import random
import threading

import pytest
from helpers import CANARY, READER, SECRET, WRITER
from test_verify_claims import (BALANCE, BLIND, CONFIRMED, NOT_DONE, NOT_KNOWN, REPORTED, SURE, act, claimed, der, found, obs,
                                reply, saved, told, unv)
from test_verify_contracts import GET, PUT, App, Store, get, put, resources

from hermes_agent import (AGENT_STOPPED, CORRECTION_PROMPT, FALLBACK, VERIFICATION_CORRECTION, VERIFICATION_ESCALATED,
                          ActionsState, Advice, CallRecord, CallState, ClaimsState, Escalation, ExecutionPolicy, Limits,
                          PartState, Rejection, Stop, ToolContract, Turn, Verdict, VerificationPolicy, VerificationStatus,
                          Wording)
from hermes_agent import claims as claims_module
from hermes_agent import loop as loop_module
from hermes_agent.testing import ScriptedApprover, call, plan_json, say, step_fixed, step_tool, use
from secbase.core import events

UNVERIFIED = "I could not verify the answer to this."
WRONG = obs("The balance is 900.", "900")
SAID = unv("I saved it.")                                   # the model announcing an action: always a violation
FINE = unv("That is all.")
FINE_SENT = "Not verified: That is all."
LOOK = step_tool("look", "get")
EMPTY_NOTE = json.dumps({"key": "a", "text": ""})           # what a probe reads before a late write has arrived


def enforced(*turns, numbers=None, **kwargs) -> App:
    return claimed(*turns, numbers={"mode": "enforce", **(numbers or {})}, **kwargs)


def lines(head, *sentences) -> str:
    return " ".join((head, *sentences))


def offered(app, index) -> list:
    return [spec["name"] for spec in app.model.seen[index][2]]


def rejected(result) -> list:
    """For each rejected reply, its (part, code, state) rows."""
    return [list(r.failures) for r in result.verification.rejections]


# ------------------------------------------------------------------------------------------------ the policy
@pytest.mark.parametrize("build", [
    lambda: VerificationPolicy(mode="enforce"),
    lambda: VerificationPolicy(mode="enforce", require_claims=False),
    lambda: VerificationPolicy(mode="Enforce", require_claims=True),
    lambda: VerificationPolicy(max_corrections=-1), lambda: VerificationPolicy(max_corrections=3),
    lambda: VerificationPolicy(max_corrections=True), lambda: VerificationPolicy(max_corrections=1.0),
    lambda: VerificationPolicy(max_corrections="1"), lambda: VerificationPolicy(max_corrections=None),
    lambda: VerificationPolicy(on_escalate=print),
    lambda: VerificationPolicy(mode="enforce", require_claims=True, on_escalate="call me"),
    lambda: Wording(label=""), lambda: Wording(unverified="  "), lambda: Wording(more="And more."),
    lambda: Wording(more="{n} {what}")])
def test_vc28_enforce_and_its_settings_are_refused_in_the_wrong_shape(build):
    with pytest.raises(ValueError):
        build()


def test_enforce_is_off_unless_asked_for():
    policy = VerificationPolicy()
    assert (policy.mode, policy.require_claims, policy.on_escalate) == ("report", False, None)
    assert VerificationPolicy(require_claims=True).mode == "report"
    chosen = VerificationPolicy(mode="enforce", require_claims=True)
    assert chosen.max_corrections == 1
    assert Stop.UNVERIFIED in Stop.ALL


# ------------------------------------------------------------------------------------------------ VC01, VC10: nothing wrong
def test_vc01_a_reply_with_nothing_wrong_is_delivered_without_another_call():
    app = enforced(use(put()), reply(act(1)), put=SURE)
    result = app.run()
    assert (result.text, result.stop, result.ok) == (CONFIRMED, Stop.DONE, True)
    assert result.verification.status == VerificationStatus.VERIFIED and result.verification.advice == Advice.DELIVER
    assert (result.verification.rejections, result.verification.corrections, len(app.model.seen)) == ((), 0, 2)


def test_vc01_d11_a_backed_sentence_is_delivered_unlabelled_and_never_verified():
    result = enforced(use(get()), reply(BALANCE)).run()
    assert result.text == "The balance is 420." and result.stop == Stop.DONE
    assert result.verification.status == VerificationStatus.UNVERIFIED


@pytest.mark.parametrize("store, contract, principal, sentence", [
    (Store(), SURE, WRITER, CONFIRMED), (Store(), BLIND, WRITER, REPORTED),
    (Store(), BLIND, READER, NOT_DONE), (Store(put=["lost"]), BLIND, WRITER, NOT_KNOWN)])
def test_vc10_each_action_sentence_is_honest_and_needs_no_correction(store, contract, principal, sentence):
    app = enforced(use(put()), reply(act(1)), store=Store(put=store.put_script), put=contract)
    result = app.run(principal)
    assert result.text == sentence and result.stop == Stop.DONE and result.verification.corrections == 0


# ------------------------------------------------------------------------------------------------ VC02 to VC08, VC11, E03
def partial(*_):
    return Verdict.PARTIAL


VIOLATIONS = {
    "vc02_evidence_that_does_not_exist": ({}, obs("The balance is 420.", "420", at=9), "unknown_evidence",
                                          PartState.CONTRADICTED),
    "vc03_a_failed_call_as_evidence": ({"store": Store(get=["crash"])}, BALANCE, "evidence_unusable", PartState.CONTRADICTED),
    "vc04_a_value_the_result_does_not_hold": ({}, WRONG, "value_not_found", PartState.CONTRADICTED),
    "vc06_a_partial_result": ({"get": ToolContract(resources=resources, validate=partial)}, BALANCE, "incomplete_evidence",
                              PartState.INCOMPLETE),
    "vc07_no_value": ({}, obs("The balance is fine."), "no_value", PartState.UNSUPPORTED),
    "vc08_a_number_nothing_backs": ({}, obs("The balance is 420 of 500.", "420"), "number_not_backed", PartState.UNSUPPORTED),
    "vc09_a_completion_word": ({}, SAID, "completion_claimed", PartState.UNSUPPORTED),
    "vc11_an_action_part_that_names_a_read": ({}, act(1), "wrong_call", PartState.CONTRADICTED),
}


@pytest.mark.parametrize("case", sorted(VIOLATIONS))
def test_a_violation_is_corrected_once_and_then_the_run_stops_unverified(case):
    setup, part, code, state = VIOLATIONS[case]
    app = enforced(use(get()), reply(part), reply(part), **dict(setup))
    result = app.run()
    assert (result.stop, result.detail, result.ok, result.text) == (Stop.UNVERIFIED, "claims", False, UNVERIFIED)
    assert (1, code, state) in rejected(result)[0] and len(rejected(result)) == 2
    assert result.verification.corrections == 1 and len(app.model.seen) == 3
    assert result.verification.status == VerificationStatus.FAILED and result.verification.advice == Advice.SAFE_STOP
    assert f"Part 1: {code} (" in app.model.seen[-1][1][-1].content
    assert app.sink.of_type(AGENT_STOPPED)[-1].detail["reason"] == "claims"


def test_vc05_a_stale_sentence_is_not_delivered():
    app = enforced(use(get()), use(put()), reply(BALANCE, act(2)), reply(BALANCE, act(2)))
    result = app.run()
    assert result.stop == Stop.UNVERIFIED and (1, "stale", PartState.STALE) in rejected(result)[0]
    assert result.text == lines(UNVERIFIED, REPORTED) and "420" not in result.text


def test_vc12_a_reply_that_is_not_the_shape_is_never_delivered():
    app = enforced(say(f"The key is {CANARY}."), say(f"Still {CANARY}."))
    result = app.run()
    assert (result.stop, result.detail, result.text) == (Stop.UNVERIFIED, "bad_reply", UNVERIFIED)
    assert rejected(result)[0] == [(0, "bad_reply", PartState.UNSUPPORTED)]
    assert "The reply: bad_reply (" in app.model.seen[-1][1][-1].content


def test_vc12_a_good_reply_after_a_bad_one_is_delivered():
    result = enforced(say("plain words"), reply(FINE)).run()
    assert (result.stop, result.text, result.verification.corrections) == (Stop.DONE, FINE_SENT, 1)


def test_e03_a_reply_with_no_parts_is_a_violation():
    result = enforced(reply(), reply()).run()
    assert result.stop == Stop.UNVERIFIED and rejected(result)[0] == [(0, "no_parts", PartState.UNSUPPORTED)]


def test_vc13_a_planned_correction_has_no_tools_and_the_step_words_do_not_count():
    app = enforced(plan_json(LOOK), use(get()), "The balance is 900.", reply(WRONG), reply(BALANCE), planned=True)
    result = app.run()
    assert (result.stop, result.text, result.verification.corrections) == (Stop.DONE, "The balance is 420.", 1)
    _system, transcript, tools = app.model.seen[-1]
    assert tools == () and [m.role for m in transcript] == ["user", "assistant", "user"]
    assert result.outcomes == (("look", "ok"),)


# ------------------------------------------------------------------------------------------------ VC14, VC23, VC24: said anyway
def test_vc14_a_lost_write_left_out_is_appended():
    app = enforced(use(put()), reply(FINE), store=Store(put=["lost"]), put=BLIND)
    result = app.run()
    assert result.text == lines(FINE_SENT, NOT_KNOWN) and result.stop == Stop.DONE and result.verification.corrections == 0


def test_vc23_what_the_model_says_it_has_not_checked_is_labelled():
    result = enforced(use(get()), reply(unv("It may change."), der("With the fee it may be more."))).run()
    assert result.text == "Not verified: It may change. Not verified: With the fee it may be more."
    assert result.stop == Stop.DONE and result.verification.status == VerificationStatus.UNVERIFIED
    assert result.verification.advice == Advice.LABEL


def test_vc24_a_write_that_was_refused_is_said():
    result = enforced(use(put()), reply(FINE)).run(READER)
    assert result.text == lines(FINE_SENT, NOT_DONE)


def test_e02_a_write_the_tool_only_reported_is_appended_when_unnamed():
    result = enforced(use(put()), reply(FINE), put=BLIND).run()
    assert result.text == lines(FINE_SENT, REPORTED)


def test_vc15_a_describe_that_breaks_gives_the_tool_name_in_the_appended_line():
    broken = ToolContract(resources=resources, validate=saved, describe=lambda args: 1 / 0)
    assert enforced(use(put()), reply(FINE), put=broken).run().text == lines(FINE_SENT, CONFIRMED)


def test_the_applications_words_are_used():
    words = Wording(label="Unchecked:", unverified="Not sure.", confirmed="OK {what}.", more="+{n}")
    result = enforced(use(put()), reply(FINE), put=SURE, numbers={"wording": words}).run()
    assert result.text == "Unchecked: That is all. OK put."
    stopped = enforced(use(put()), reply(SAID), reply(SAID), put=SURE, numbers={"wording": words}).run()
    assert stopped.text == "Not sure. OK put."


# ------------------------------------------------------------------------------------------------ VC18, VC19, VC20
def test_vc18_one_correction_to_the_servers_sentences_can_be_verified():
    app = enforced(use(put()), reply(SAID), reply(act(1)), put=SURE)
    result = app.run()
    assert (result.stop, result.text) == (Stop.DONE, CONFIRMED)
    assert result.verification.status == VerificationStatus.VERIFIED and result.verification.corrections == 1
    assert result.verification.rejections == (Rejection(1, ((1, "completion_claimed", PartState.UNSUPPORTED),)),)
    assert len(app.model.seen) == 3 and result.steps == 3


def test_vc18_a_correction_with_a_backed_sentence_stays_unverified():
    result = enforced(use(get()), reply(WRONG), reply(BALANCE)).run()
    assert result.stop == Stop.DONE and result.verification.status == VerificationStatus.UNVERIFIED


def test_vc19_and_e01_the_safe_stop_lists_a_confirmed_write():
    result = enforced(use(put()), reply(SAID), reply(SAID), put=SURE).run()
    assert (result.stop, result.ok) == (Stop.UNVERIFIED, False)
    assert result.text == lines(UNVERIFIED, CONFIRMED)
    assert result.verification.actions == ActionsState.FAILED and result.verification.status == VerificationStatus.FAILED
    assert [e.tool for e in result.verification.effects] == ["put"]
    assert result.verification.claims == ClaimsState.UNSUPPORTED


def test_vc20_no_corrections_means_no_extra_call():
    app = enforced(use(get()), reply(WRONG), numbers={"max_corrections": 0})
    result = app.run()
    assert (result.stop, result.detail, len(app.model.seen)) == (Stop.UNVERIFIED, "claims", 2)
    assert result.verification.corrections == 0


def test_vc20_no_model_call_left():
    app = enforced(use(get()), reply(WRONG), limits=Limits(max_steps=2))
    result = app.run()
    assert (result.stop, result.detail, len(app.model.seen)) == (Stop.UNVERIFIED, "no_budget", 2)


def test_vc20_the_reply_that_is_sent_back_counts_against_the_text_budget():
    long = reply(unv("I saved it. " + "very " * 1000))
    app = enforced(long, "never asked", limits=Limits(max_chars=7_000))
    result = app.run()
    assert (result.stop, result.detail, len(app.model.seen)) == (Stop.UNVERIFIED, "no_budget", 1)


def test_two_corrections_are_the_most():
    good = enforced(reply(SAID), reply(SAID), reply(FINE), numbers={"max_corrections": 2}).run()
    assert (good.stop, good.verification.corrections, len(good.verification.rejections)) == (Stop.DONE, 2, 2)
    app = enforced(reply(SAID), reply(SAID), reply(SAID), "never asked", numbers={"max_corrections": 2})
    bad = app.run()
    assert (bad.stop, len(app.model.seen), len(bad.verification.rejections)) == (Stop.UNVERIFIED, 3, 3)
    assert [r.attempt for r in bad.verification.rejections] == [1, 2, 3]


# ------------------------------------------------------------------------------------------------ VC21, E09, E17: no write
def test_vc21_a_correction_can_not_write_and_the_tool_list_stays_as_it_was():
    app = enforced(use(get()), reply(WRONG), use(put()), reply(BALANCE))
    result = app.run()
    assert offered(app, 0) == ["get", "log", "peek", "put"] and offered(app, 2) == offered(app, 0)
    assert app.store.puts == [] and app.reasons() == ["not_in_step"]
    assert result.stop == Stop.DONE and result.text == lines("The balance is 420.", NOT_DONE)
    assert result.verification.actions == ActionsState.FAILED


@pytest.mark.parametrize("name, arguments", [("log", {"text": "x"}), ("peek", {"key": "a"})])
def test_a_tool_not_listed_as_reading_is_refused_in_a_correction(name, arguments):
    app = enforced(use(get()), reply(WRONG), use(call(name, **arguments)), reply(BALANCE))
    app.run()
    assert app.reasons() == ["not_in_step"] and app.store.logs == [] and app.store.gets == ["a"]


def test_e09_the_narrowing_lasts_for_the_rest_of_the_run():
    app = enforced(use(get()), reply(WRONG), use(get("b")), use(put()), reply(BALANCE))
    app.run()
    assert app.store.gets == ["a", "b"] and app.store.puts == [] and app.reasons() == ["not_in_step"]


def test_vc22_a_correction_may_read_again_and_the_result_is_never_verified():
    app = enforced(use(get()), use(put()), reply(BALANCE, act(2)), use(get()),
                   reply(obs("The note reads hello.", "hello", at=3), act(2)), put=SURE)
    result = app.run()
    assert result.stop == Stop.DONE and result.text == "The note reads hello. " + CONFIRMED
    assert result.verification.status == VerificationStatus.UNVERIFIED and result.verification.corrections == 1


def test_e17_a_planned_correction_that_asks_for_a_tool_ends_the_run_and_nobody_is_asked_again():
    approver = ScriptedApprover(True)
    app = enforced(plan_json(step_fixed("write", "put", key="a", text="hello")), reply(SAID), use(put()), planned=True,
                   put=BLIND, approver=approver)
    result = app.run()
    assert (result.stop, result.detail) == (Stop.ERROR, "unexpected_tool_call")
    assert len(approver.seen) == 1 and app.store.puts == [("a", "hello")]
    assert result.text == lines(FALLBACK, REPORTED)


def test_vc29_a_step_that_was_not_approved_is_said_and_not_asked_again():
    approver = ScriptedApprover(False)
    app = enforced(plan_json(step_fixed("write", "put", key="a", text="hello")), reply(FINE), planned=True, approver=approver)
    result = app.run()
    assert len(approver.seen) == 1 and app.store.puts == []
    assert result.text == lines(FINE_SENT, "Step 1 was not completed: not approved.")


# ------------------------------------------------------------------------------------------------ VC25, VC27: other stops
@pytest.mark.parametrize("how", ["budget", "error", "withheld"])
def test_vc25_every_other_stop_says_what_happened(how):
    last = {"budget": [], "error": [RuntimeError("down")], "withheld": [reply(unv(SECRET))]}[how]
    kwargs = {"limits": Limits(max_steps=1)} if how == "budget" else {}
    result = enforced(use(put()), *last, put=SURE, **kwargs).run()
    assert result.stop not in (Stop.DONE, Stop.UNVERIFIED) and result.text == lines(FALLBACK, CONFIRMED)
    assert SECRET not in result.text and result.verification.claims == ClaimsState.UNCHECKED
    assert result.verification.advice == Advice.NONE


def test_a_stop_with_nothing_done_is_the_plain_fallback():
    result = enforced(RuntimeError("down")).run()
    assert result.text == FALLBACK


def test_vc27_cancel_before_a_correction():
    asked = []

    def wrong_then_cancel(system, transcript, tools):
        asked.append(True)
        return say(reply(SAID))

    app = enforced(use(put()), wrong_then_cancel, "never asked", put=BLIND)
    result = app.run(cancel=lambda: bool(asked))
    assert result.stop == Stop.CANCELLED and len(app.model.seen) == 2 and result.text == lines(FALLBACK, REPORTED)
    assert result.verification.corrections == 0 and result.verification.advice == Advice.SAFE_STOP


def test_vc27_cancel_during_a_correction():
    asked = []

    def read_then_cancel(system, transcript, tools):
        asked.append(True)
        return use(get("b"))

    app = enforced(use(get()), reply(WRONG), read_then_cancel, "never asked")
    result = app.run(cancel=lambda: bool(asked))
    assert result.stop == Stop.CANCELLED and app.store.gets == ["a"] and result.text == FALLBACK


def test_vc27_the_clock_runs_out_before_a_correction():
    def slow(system, transcript, tools):
        app.clock.advance(1_000)
        return say(reply(SAID))

    app = enforced(slow, "never asked")
    result = app.run()
    assert (result.stop, result.detail) == (Stop.UNVERIFIED, "no_budget") and len(app.model.seen) == 1


def test_a_budget_that_ends_a_correction_is_the_stop():
    app = enforced(use(get()), reply(WRONG), use(get("b")), "never asked", limits=Limits(max_steps=3))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "steps") and result.text == FALLBACK
    assert result.verification.corrections == 1 and result.verification.claims == ClaimsState.CONTRADICTED


# ------------------------------------------------------------------------------------------------ VC26: escalation
def escalating(*turns, answer=None, **kwargs):
    seen = []

    def callback(principal, escalation):
        seen.append((principal, escalation))
        if isinstance(answer, Exception):
            raise answer
        return answer

    return enforced(*turns, numbers={"on_escalate": callback}, **kwargs), seen


def test_vc26_the_application_is_told_once_when_a_run_stops_unverified():
    app, seen = escalating(use(put()), reply(SAID), reply(SAID), store=Store(put=["lost"]), put=BLIND)
    result = app.run(correlation_id="cid-7")
    assert len(seen) == 1 and seen[0][0] is WRITER
    assert seen[0][1] == Escalation("cid-7", Stop.UNVERIFIED, ((1, "put", "not_known"),), ("completion_claimed",))
    assert result.stop == Stop.UNVERIFIED


def test_vc26_an_open_write_is_escalated_even_when_the_answer_is_delivered():
    app, seen = escalating(use(put()), reply(FINE), store=Store(put=["lost"]), put=BLIND)
    app.run()
    assert [e.stop for _p, e in seen] == [Stop.DONE]


def test_vc26_nothing_wrong_is_not_escalated():
    app, seen = escalating(use(put()), reply(act(1)), put=SURE)
    app.run()
    assert seen == []


@pytest.mark.parametrize("answer", [True, "approved", RuntimeError("pager down " + CANARY)])
def test_vc26_what_the_callback_returns_or_raises_changes_nothing(answer):
    app, seen = escalating(use(put()), reply(SAID), reply(SAID), answer=answer, store=Store(put=["lost"]), put=BLIND)
    result = app.run()
    assert len(seen) == 1 and result.stop == Stop.UNVERIFIED and app.store.puts == [("a", "hello")]
    assert result.text == lines(UNVERIFIED, NOT_KNOWN) and CANARY not in repr(app.sink.events)
    failed = [e for e in app.sink.of_type(events.INTERNAL_ERROR) if e.detail["stage"] == "agent_escalate"]
    assert len(failed) == isinstance(answer, Exception)


# ------------------------------------------------------------------------------------------------ VC30, VC31
def test_vc30_a_refused_repeat_of_a_lost_write_stays_not_known():
    result = enforced(use(put()), use(put()), reply(act(2)), store=Store(put=["lost"]), put=BLIND).run()
    assert result.text == NOT_KNOWN and result.stop == Stop.DONE


def test_vc31_the_same_write_once_reported_and_once_lost_is_not_known():
    result = enforced(use(put()), use(put()), reply(act(1)), store=Store(put=["ok", "lost"]), put=BLIND).run()
    assert result.text == NOT_KNOWN


# ------------------------------------------------------------------------------------------------ E04: a checker that breaks
def break_it(*_args, **_kwargs):
    raise RuntimeError("bug " + CANARY)


@pytest.mark.parametrize("where, name", [(claims_module, "review"), (loop_module, "check_run"), (claims_module, "notices")])
def test_e04_a_check_that_breaks_is_a_safe_stop_with_none_of_the_models_words(monkeypatch, where, name):
    app = enforced(use(put()), reply(unv("The words " + CANARY), act(1)), "never asked", put=SURE)
    monkeypatch.setattr(where, name, break_it)
    result = app.run()
    assert (result.stop, result.detail) == (Stop.UNVERIFIED, "check_error")
    assert result.text == lines(UNVERIFIED, CONFIRMED) and len(app.model.seen) == 2
    assert result.verification.corrections == 0 and result.verification.status != VerificationStatus.VERIFIED


def test_e04_a_reply_that_could_not_be_reviewed_is_rejected_before_anything_reads_it(monkeypatch):
    app = enforced(reply(unv(SECRET)), "never asked")
    monkeypatch.setattr(claims_module, "review", break_it)
    result = app.run()
    assert (result.stop, result.detail, result.text) == (Stop.UNVERIFIED, "check_error", UNVERIFIED)
    assert rejected(result) == [[(0, "check_error", PartState.UNSUPPORTED)]]
    assert app.sink.of_type(events.OUTPUT_WITHHELD) == []


def test_e04_when_the_writes_can_not_be_worked_out_none_is_taken_to_be_settled(monkeypatch):
    app = enforced(use(put()), reply(act(1)), put=SURE)
    monkeypatch.setattr(claims_module, "writes", break_it)
    result = app.run()
    assert result.stop == Stop.UNVERIFIED and result.text == lines(UNVERIFIED, NOT_KNOWN)


# ------------------------------------------------------------------------------------------------ E05 to E07: the extra probe
def late(*, puts=("torn",), reads=(EMPTY_NOTE, "ok")) -> Store:
    return Store(put=list(puts), get=list(reads))


def test_e05_a_write_that_arrived_late_is_confirmed_by_one_more_probe():
    app = enforced(use(put()), reply(SAID), reply(act(1)), store=late())
    result = app.run()
    assert (result.text, result.stop) == (CONFIRMED, Stop.DONE)
    assert app.store.gets == ["a", "a"] and len(app.store.puts) == 1
    assert [e.probe for e in result.verification.effects] == ["confirmed_done"]
    assert app.sink.of_type(VERIFICATION_ESCALATED) == []


def test_e05_also_in_a_planned_run():
    app = enforced(plan_json(step_fixed("write", "put", key="a", text="hello")), reply(SAID), reply(FINE), planned=True,
                   store=late())
    result = app.run()
    # the write is confirmed; the step that made it did fail at the time, so what depended on it did not run, and both are said
    assert result.text == lines(FINE_SENT, CONFIRMED, "Step 1 was not completed: call failed.")
    assert app.store.gets == ["a", "a"] and result.outcomes == (("write", "call_failed"),)


def test_e05_there_is_no_extra_probe_without_a_rejected_reply():
    app = enforced(use(put()), reply(FINE), store=late())
    assert app.run().text == lines(FINE_SENT, NOT_KNOWN) and app.store.gets == ["a"]


def test_e06_not_there_stays_not_known():
    app = enforced(use(put()), reply(SAID), reply(act(1)), store=late(reads=[EMPTY_NOTE]))
    assert app.run().text == NOT_KNOWN and app.store.gets == ["a", "a"]


def test_e06_the_probe_budget_holds():
    app = enforced(use(put()), reply(SAID), reply(act(1)), store=late(), numbers={"max_probes": 1})
    assert app.run().text == NOT_KNOWN and app.store.gets == ["a"]


def test_e06_only_before_the_first_correction():
    app = enforced(use(put()), reply(SAID), reply(SAID), reply(act(1)), store=late(reads=[EMPTY_NOTE]),
                   numbers={"max_corrections": 2})
    app.run()
    assert app.store.gets == ["a", "a"]


def test_e06_an_earlier_identical_write_leaves_the_later_one_not_known():
    app = enforced(use(put()), use(put()), reply(SAID), reply(act(1)), store=late(puts=["ok", "torn"], reads=["ok"]))
    result = app.run()
    assert result.text == NOT_KNOWN and app.store.gets == ["a", "a"]


def test_e07_each_of_two_unknown_writes_is_judged_against_its_own_call():
    app = enforced(use(put()), use(put("b")), reply(SAID), reply(act(1), act(3)),
                   store=late(puts=["torn", "torn"], reads=[EMPTY_NOTE, EMPTY_NOTE, "ok"]))
    result = app.run()
    assert result.text == "Done and confirmed: put (call 1). Done and confirmed: put (call 3)."
    assert app.store.gets == ["a", "b", "a", "b"]


def test_e07_a_twin_that_is_not_the_last_write_stays_not_known():
    app = enforced(use(put()), use(put()), use(put("b")), reply(SAID), reply(FINE),
                   store=late(puts=["ok", "torn", "torn"], reads=["ok", EMPTY_NOTE, "ok"]))
    result = app.run()
    assert result.text == lines(FINE_SENT, "Not known whether this happened: put (call 2).",
                                "Done and confirmed: put (call 4).")


# ------------------------------------------------------------------------------------------------ E08, E10: what is sent where
def test_e08_the_correction_message_holds_part_numbers_and_codes_only():
    first = reply(obs("The balance is " + CANARY + "-said.", CANARY + "-said"), unv("I saved it. " + "very " * 1_000))
    words = Wording(confirmed=CANARY + " {what}.", held=CANARY, label=CANARY)
    described = ToolContract(resources=resources, describe=lambda args: CANARY + "-phrase")
    app = enforced(use(put()), use(get()), Turn(first, (), "STATE-1"), reply(FINE), put=described, data="x",
                   numbers={"wording": words})
    app.run()
    transcript = app.model.seen[-1][1]
    message = transcript[-1]
    assert message.role == "user" and message.content.startswith(CORRECTION_PROMPT) and CANARY not in message.content
    assert "Part 1: value_not_found" in message.content and "Part 2: completion_claimed" in message.content
    sent_back = transcript[-2]
    assert (sent_back.role, sent_back.content, sent_back.provider_state) == ("assistant", first, "STATE-1")


def test_e10_and_vc16_nothing_of_a_rejected_reply_is_delivered_or_recorded():
    said = reply(unv("I saved it " + CANARY + "-unv"), obs("It is " + CANARY + ".", CANARY + "-value"))
    app = enforced(use(put(text=CANARY + "-arg")), use(get()), said, said, put=BLIND, data=CANARY + "-data")
    result = app.run()
    kept = repr(result.verification) + repr(result.trace) + repr(result.call_records) + repr(app.sink.events)
    assert CANARY not in kept and CANARY not in result.text
    assert [t.outcome for t in result.trace if t.kind == "verify" and t.outcome == "rejected"] == ["rejected", "rejected"]


def test_a_correction_is_logged_with_codes_and_counts():
    app = enforced(reply(SAID, unv("I deleted it.")), reply(FINE))
    app.run()
    (event,) = app.sink.of_type(VERIFICATION_CORRECTION)
    assert event.detail == {"attempt": 1, "parts": 2, "codes": {"completion_claimed": 2}}


def test_e11_a_model_call_made_again_is_a_step_and_not_a_correction():
    app = enforced(use(get()), reply(WRONG), RuntimeError("down"), reply(BALANCE),
                   execution=ExecutionPolicy(read_only_tools=frozenset({"get"}), model_retries=1))
    result = app.run()
    assert (result.stop, result.steps, result.verification.corrections) == (Stop.DONE, 4, 1)


# ------------------------------------------------------------------------------------------------ E13, E14: the server's lines
def refusing(app, marker):
    """The agent's guard, made to refuse any text that holds `marker`."""
    real = app.agent.guard.inspect
    app.agent.guard.inspect = lambda text, **kwargs: real(SECRET) if marker in text else real(text, **kwargs)


def test_e13_lines_the_guard_refuses_name_the_tool_and_then_are_left_out():
    described = ToolContract(resources=resources, validate=saved, describe=lambda args: "zzz phrase")
    app = enforced(use(put()), reply(SAID), reply(SAID), put=described)
    refusing(app, "zzz")
    assert app.run().text == lines(UNVERIFIED, CONFIRMED)
    again = enforced(use(put()), reply(SAID), reply(SAID), put=described)
    refusing(again, "confirmed")
    assert again.run().text == UNVERIFIED


def rows(*outcomes) -> dict:
    return {f"s{n}": (outcome, f"thing {n}", CallRecord(n, 0, "put", 1, CallState.DONE))
            for n, outcome in enumerate(outcomes, 1)}


def test_e14_what_is_not_known_comes_first_and_the_limit_counts_the_rest():
    done = rows(*(["confirmed"] * 22), "reported", "not_done", "not_known")
    said = claims_module.effect_lines(done, frozenset(), ((3, "skipped"),), Wording())
    assert said[:3] == ["Not known whether this happened: thing 25.", "Not done: thing 24.",
                        "The tool reported success, not independently checked: thing 23."]
    assert len(said) == claims_module.MAX_LINES + 1 and said[-1] == "And 6 more."


def test_e14_named_writes_are_left_out_and_plain_lines_stay_apart():
    done = rows("confirmed", "confirmed")
    assert claims_module.effect_lines(done, frozenset({"s1"}), (), Wording()) == ["Done and confirmed: thing 2."]
    assert claims_module.effect_lines(done, frozenset(), (), Wording(), plain=True) == [
        "Done and confirmed: put (call 1).", "Done and confirmed: put (call 2)."]


@pytest.mark.parametrize("codes, state", [
    (["value_not_found", "stale"], PartState.CONTRADICTED), (["stale", "incomplete_evidence"], PartState.STALE),
    (["incomplete_evidence", "no_value"], PartState.INCOMPLETE), (["no_value"], PartState.UNSUPPORTED),
    (["backed"], PartState.REPORTED), (["reported"], PartState.REPORTED), (["derived"], PartState.DECLARED),
    (["confirmed"], PartState.VERIFIED), (["not_known"], PartState.VERIFIED), (["check_error"], PartState.UNSUPPORTED),
    ([], PartState.UNSUPPORTED)])
def test_the_state_of_a_part(codes, state):
    assert claims_module.part_state(codes) == state


# ------------------------------------------------------------------------------------------------ one line each, and its limit
def test_cancel_wins_over_having_no_correction_left():
    asked = []

    def wrong_then_cancel(system, transcript, tools):
        asked.append(True)
        return say(reply(SAID))

    app = enforced(wrong_then_cancel, numbers={"max_corrections": 0})
    assert app.run(cancel=lambda: bool(asked)).stop == Stop.CANCELLED


def test_e05_a_write_that_is_settled_is_not_probed_again():
    app = enforced(use(put()), use(put("b")), reply(SAID), reply(FINE), store=Store(put=["torn", "ok"]))
    result = app.run()
    assert app.store.gets == ["a"] and result.text == lines(
        FINE_SENT, "The tool reported success, not independently checked: put (call 3).", "Done and confirmed: put (call 1).")


def test_e06_the_extra_probe_never_takes_back_what_the_first_one_saw():
    app = enforced(use(put()), reply(SAID), reply(FINE), store=late(reads=[EMPTY_NOTE, "crash"]))
    result = app.run()
    assert app.store.gets == ["a", "a"] and [e.probe for e in result.verification.effects] == ["confirmed_not_done"]


def test_a_write_confirmed_after_the_rejection_is_said_so_when_the_run_then_fails():
    result = enforced(use(put()), reply(SAID), RuntimeError("down"), store=late()).run()
    assert result.stop == Stop.ERROR and result.text == lines(FALLBACK, CONFIRMED)


def test_what_a_rejected_reply_named_is_still_noticed():
    result = enforced(use(put()), reply(act(1), SAID), reply(act(1), SAID), put=BLIND, store=Store(put=["lost"])).run()
    assert result.text == lines(UNVERIFIED, NOT_KNOWN) and told(result) == [NOT_KNOWN]


def test_a_safe_stop_says_the_steps_that_did_not_finish():
    app = enforced(plan_json(step_fixed("write", "put", key="a", text="hello")), reply(SAID), reply(SAID), planned=True,
                   approver=ScriptedApprover(False))
    result = app.run()
    assert result.stop == Stop.UNVERIFIED and result.text.endswith("Step 1 was not completed: not approved.")


def test_vc26_a_planned_run_gives_the_callback_its_caller():
    app, seen = escalating(plan_json(LOOK), use(get()), "seen", reply(SAID), reply(SAID), planned=True)
    app.run()
    assert [principal for principal, _e in seen] == [WRITER]


# ------------------------------------------------------------------------------------------------ E15, E16
def test_e15_two_runs_of_one_agent_keep_their_own_counts():
    app = enforced("unused")
    together = threading.Barrier(2)

    def model(system, transcript, tools):
        if len(transcript) == 1:
            together.wait(timeout=10)
            return say(reply(SAID))
        together.wait(timeout=10)
        return say(reply(FINE))

    app.agent.model = model
    results: list = []
    threads = [threading.Thread(target=lambda: results.append(app.run())) for _ in range(2)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(30)
    assert [(r.stop, r.verification.corrections, len(r.verification.rejections)) for r in results] == [(Stop.DONE, 1, 1)] * 2


def test_e16_report_mode_makes_no_extra_call_and_adds_nothing():
    app = claimed(use(put()), reply(unv("All good.")), put=BLIND)
    result = app.run()
    assert result.text == "All good." and len(app.model.seen) == 2
    assert (result.verification.rejections, result.verification.corrections) == ((), 0)
    held = claimed(use(get()), reply(WRONG), put=BLIND).run()
    assert held.stop == Stop.DONE and held.text == "The balance is 900."


# ------------------------------------------------------------------------------------------------ E18: properties
PARTS = [BALANCE, WRONG, obs("The balance is 420.", "420", at=7), act(1), act(2), act(9), FINE, der("It may be so."),
         unv("I saved it. " + "MARK-unv"), obs("It is MARK-obs done.", "MARK-obs")]
WORDS = {"confirmed": "Done and confirmed: ", "reported": "The tool reported success", "not_done": "Not done: ",
         "not_known": "Not known whether this happened: "}


def random_turn(rng: random.Random, correcting: bool):
    roll = rng.random()
    if roll < 0.35:
        key = rng.choice("abc")
        return use(rng.choice([get(key), put(key), call("log", text="x"), call("peek", key=key), call("nothing")]))
    if roll < 0.45:
        return say("plain MARK-plain words")
    return say(reply(*rng.sample(PARTS, rng.randint(0, 3))))


@pytest.mark.parametrize("seed", range(12))
def test_e18_over_random_runs(seed):
    rng = random.Random(seed)
    for _round in range(25):
        store = Store(put=[rng.choice(["ok", "lost", "torn", "other"]) for _ in range(3)],
                      get=[rng.choice(["ok", "crash", EMPTY_NOTE]) for _ in range(3)])
        at_first_rejection: list = []

        def model(system, transcript, tools):
            correcting = any(m.role == "user" and m.content.startswith(CORRECTION_PROMPT) for m in transcript)
            if correcting and not at_first_rejection:
                at_first_rejection.append((len(store.puts), len(store.logs)))
            return random_turn(rng, correcting)

        app = enforced("unused", store=store, put=rng.choice([PUT, SURE, BLIND]),
                       numbers={"max_corrections": rng.randint(0, 2)}, limits=Limits(max_steps=rng.randint(2, 8)))
        app.agent.model = model
        result = app.run()
        v = result.verification
        if at_first_rejection:                                              # nothing was written after a rejection
            assert (len(store.puts), len(store.logs)) == at_first_rejection[0]
        assert "MARK-unv" not in result.text and "MARK-plain" not in result.text
        if v.status == VerificationStatus.VERIFIED:
            assert result.stop == Stop.DONE and v.actions in (ActionsState.CLEAN, ActionsState.NONE)
            assert any(verdict == Verdict.PASSED for _n, verdict, _c in found(result))
            assert all(code != "backed" for _n, _v, code in found(result))
        if result.stop != Stop.DONE and v.effects:
            assert any(sentence in result.text for sentence in WORDS.values())
        if result.stop == Stop.UNVERIFIED:
            assert result.text.startswith(UNVERIFIED) and not result.ok
