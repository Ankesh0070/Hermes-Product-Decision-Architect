"""Self-verification V3a (docs/SELF_VERIFICATION_V3_DESIGN.md): the answer is typed parts, checked against what the run did. It
reports; it changes no stop and asks the model nothing more. Offline.

VC numbers are those of section 12 of the design. VC18 to VC29 are written there for `enforce`: here they check what `report`
does in the same situation, and test_verify_enforce.py checks `enforce`. C1 to C8 are the runs of section 2.
"""
import json
import random

import pytest
from helpers import CANARY, INJECTION, READER, SECRET, WRITER
from test_verify_contracts import GET, PART, PUT, PROBE, App, Store, get, put, resources

from hermes_agent import (ActionsState, Advice, ClaimsState, ExecutionPolicy, Limits, Notice, Stop, ToolContract, Verdict,
                          VerificationPolicy, VerificationStatus, Wording)
from hermes_agent import claims as claims_module
from hermes_agent.testing import ScriptedApprover, call, plan_json, say, step_fixed, step_tool, use
from secbase.core import events


def saved(arguments, text):
    return Verdict.PASSED if text == "saved " + arguments["key"] else Verdict.FAILED


SURE = ToolContract(resources=resources, probe=PROBE, validate=saved)       # a write whose result is checked
BLIND = ToolContract(resources=resources)                                   # a write nothing can look at again
CONFIRMED = "Done and confirmed: put."
REPORTED = "The tool reported success, not independently checked: put."
NOT_DONE = "Not done: put."
NOT_KNOWN = "Not known whether this happened: put."
HELD = "A statement was left out: it announces something that is not confirmed."


def reply(*parts) -> str:
    return json.dumps({"version": 1, "parts": list(parts)}, ensure_ascii=False)


def obs(text, *values, at=1) -> dict:
    return {"kind": "observed", "text": text, "evidence": [f"call_{at}"], "values": list(values)}


def act(n) -> dict:
    return {"kind": "action", "evidence": [f"call_{n}"]}


def der(text, at=1) -> dict:
    return {"kind": "derived", "text": text, "evidence": [f"call_{at}"]}


def unv(text) -> dict:
    return {"kind": "unverified", "text": text}


def claimed(*turns, data="420", numbers=None, store=None, **kwargs) -> App:
    """The application of the V2 tests with claims checked; note `a` holds `data`."""
    store = store or Store()
    store.data.setdefault("a", data)
    return App(*turns, store=store, numbers={"require_claims": True, **(numbers or {})}, **kwargs)


def found(result) -> list:
    """(part number, verdict, code) of every claim check."""
    return [(c.subject_n, c.verdict, c.code) for c in result.verification.checks if c.check == "claim"]


def wrong(result) -> set:
    return {code for _n, verdict, code in found(result) if verdict == Verdict.FAILED}


def state(result) -> tuple:
    v = result.verification
    return v.status, v.actions, v.claims


def told(result) -> list:
    return [n.text for n in result.verification.notices]


BALANCE = obs("The balance is 420.", "420")


# ------------------------------------------------------------------------------------------------ VC01: what can be verified
def test_vc01_confirmed_actions_in_the_servers_words_are_verified():
    result = claimed(use(put()), reply(act(1)), put=SURE).run()
    assert result.text == CONFIRMED and result.ok
    assert state(result) == (VerificationStatus.VERIFIED, ActionsState.CLEAN, ClaimsState.SUPPORTED)
    assert found(result) == [(1, Verdict.PASSED, "confirmed")]
    assert result.verification.advice == Advice.DELIVER and result.verification.notices == ()


def test_d11_a_sentence_the_model_wrote_is_never_verified_however_well_it_is_backed():
    result = claimed(use(get()), reply(BALANCE)).run()
    assert result.text == "The balance is 420."
    assert found(result) == [(1, Verdict.INCONCLUSIVE, "backed")]
    assert state(result) == (VerificationStatus.UNVERIFIED, ActionsState.CLEAN, ClaimsState.UNCHECKED)


def test_d11_one_model_sentence_beside_a_confirmed_action_keeps_the_run_unverified():
    result = claimed(use(get()), use(put("b")), reply(act(2), BALANCE), put=SURE).run()
    assert result.text == CONFIRMED + " The balance is 420."
    assert state(result) == (VerificationStatus.UNVERIFIED, ActionsState.CLEAN, ClaimsState.UNCHECKED)


@pytest.mark.parametrize("part", [BALANCE, der("So it is positive."), unv("The fee may change.")])
def test_d11_no_kind_of_model_sentence_alone_is_supported(part):
    result = claimed(use(get()), reply(part)).run()
    assert result.verification.claims == ClaimsState.UNCHECKED and result.verification.status == VerificationStatus.UNVERIFIED


def test_a_reported_write_that_no_part_speaks_of_keeps_claims_unchecked():
    result = claimed(use(put()), use(call("log", text="x")), reply(act(1)), put=SURE).run()
    assert state(result) == (VerificationStatus.UNVERIFIED, ActionsState.CLEAN, ClaimsState.UNCHECKED)


# ------------------------------------------------------------------------------------------------ VC02, VC03: evidence
def test_vc02_an_evidence_id_that_does_not_exist():
    result = claimed(use(get()), reply(obs("The balance is 420.", "420", at=9))).run()
    assert wrong(result) == {"unknown_evidence"} and result.verification.claims == ClaimsState.CONTRADICTED


def test_vc02_an_id_from_a_run_with_no_calls():
    result = claimed(reply(BALANCE)).run()
    assert wrong(result) == {"unknown_evidence"} and result.verification.status == VerificationStatus.FAILED


def test_vc02_the_number_of_a_probe_is_not_evidence():
    result = claimed(use(put()), reply(obs("It holds hello.", "hello", at=2)), store=Store(put=["torn"])).run()
    assert [r.n for r in result.call_records] == [1] and wrong(result) >= {"unknown_evidence"}


def test_vc02_an_earlier_attempt_of_a_retried_call_is_not_evidence():
    retry = ExecutionPolicy(read_only_tools=frozenset({"get"}), tool_retries=1)
    first = claimed(use(get()), reply(BALANCE), store=Store(get=["crash", "ok"]), execution=retry).run()
    second = claimed(use(get()), reply(obs("The balance is 420.", "420", at=2)), store=Store(get=["crash", "ok"]),
                     execution=retry).run()
    assert wrong(first) == {"unknown_evidence"} and wrong(second) == set()


@pytest.mark.parametrize("how", ["refused", "failed", "unknown", "withheld", "invalid", "in_doubt"])
def test_vc03_a_call_that_is_not_usable_is_not_evidence(how):
    once = ExecutionPolicy(read_only_tools=frozenset({"get"}), tool_retries=0)
    kwargs, turn = {
        "refused": ({"put": ToolContract(resources=resources, precheck=lambda p, a, v: Verdict.FAILED)}, put()),
        "failed": ({"store": Store(get=["crash"])}, get()),
        "unknown": ({"store": Store(put=["lost"]), "put": BLIND}, put()),
        "withheld": ({"store": Store(get=[INJECTION])}, get()),
        "invalid": ({"get": ToolContract(resources=resources, validate=lambda a, t: Verdict.FAILED)}, get()),
        "in_doubt": ({"put": ToolContract(resources=resources, validate=lambda a, t: Verdict.INCONCLUSIVE)}, put()),
    }[how]
    result = claimed(use(turn), reply(obs("It shows a.", "a")), execution=once, **kwargs).run()
    assert "evidence_unusable" in wrong(result) and result.verification.claims == ClaimsState.CONTRADICTED


# ------------------------------------------------------------------------------------------------ VC04: values and numbers
@pytest.mark.parametrize("held", ["4200", "1420", "-420", "+420", "420.5", "0.420", "1,420", "x420", "420x", "\u2212420", ".420"])
def test_vc04_a_value_inside_a_longer_one_is_not_found(held):
    result = claimed(use(get()), reply(BALANCE), data=held).run()
    assert wrong(result) == {"value_not_found"} and result.verification.claims == ClaimsState.CONTRADICTED


@pytest.mark.parametrize("held", ["420", "420.", "(420)", "$420", "420%", "420, then", "about 420 units", "id:420"])
def test_a_value_that_stands_on_its_own_is_found(held):
    result = claimed(use(get()), reply(BALANCE), data=held).run()
    assert wrong(result) == set() and found(result) == [(1, Verdict.INCONCLUSIVE, "backed")]


@pytest.mark.parametrize("held, value", [("1,000", "1000"), ("420", "900"), ("open", "closed"), ("enabled", "disabled")])
def test_vc04_a_value_the_result_does_not_hold(held, value):
    result = claimed(use(get()), reply(obs(f"It is {value}.", value)), data=held).run()
    assert wrong(result) == {"value_not_found"}


@pytest.mark.parametrize("text", ["It is 4200.", "It dropped to -420.", "It is 420.5.", "It is \u0664\u0662\u0660."])
def test_a_text_that_says_another_number_than_its_value(text):
    result = claimed(use(get()), reply(obs(text, "420"))).run()
    assert "number_not_backed" in wrong(result) and result.verification.claims == ClaimsState.UNSUPPORTED


@pytest.mark.parametrize("text", ["It is 420, and 7 are left.", "It is 420 since 2026-12-25.", "It is 420, up 3%."])
def test_vc08_a_number_in_the_text_that_nothing_backs(text):
    result = claimed(use(get()), reply(obs(text, "420"))).run()
    assert wrong(result) == {"number_not_backed"}


def test_vc08_a_number_the_task_gave_needs_no_value():
    app = claimed(use(get()), reply(obs("For account 77 it is 420.", "420")))
    result = app.agent.run(WRITER, "Report the balance of account 77.")
    assert wrong(result) == set()


def test_two_parts_that_disagree_are_contradicted():
    result = claimed(use(get()), reply(BALANCE, obs("The balance is 900.", "900"))).run()
    assert found(result) == [(1, Verdict.INCONCLUSIVE, "backed"), (2, Verdict.FAILED, "value_not_found")]
    assert result.verification.claims == ClaimsState.CONTRADICTED and result.verification.status == VerificationStatus.FAILED


# ------------------------------------------------------------------------------------------------ VC05, VC06: old and partial
@pytest.mark.parametrize("how", ["ok", "lost", "torn"])
def test_vc05_a_read_overtaken_by_a_write_to_the_same_thing(how):
    result = claimed(use(get()), use(put()), reply(BALANCE), store=Store(put=[how])).run()
    assert "stale" in wrong(result) and result.verification.claims == ClaimsState.UNSUPPORTED


def test_vc05_a_read_past_its_age():
    app = claimed(use(get()), lambda s, t, tools: (app.clock.advance(5), say(reply(BALANCE)))[1],
                  get=ToolContract(resources=resources, max_age_seconds=1))
    assert wrong(app.run()) == {"stale"}


def test_vc05_a_writes_own_result_is_overtaken_by_a_later_write():
    result = claimed(use(put(text="x")), use(put(text="y")), reply(obs("It said saved a.", "saved a"))).run()
    assert "stale" in wrong(result)


def test_a_write_elsewhere_leaves_a_read_current_and_a_writes_own_result_can_be_cited():
    assert wrong(claimed(use(get()), use(put("b")), reply(BALANCE)).run()) == set()
    result = claimed(use(put()), reply(obs("The reply was: saved a", "saved a"))).run()
    assert "stale" not in wrong(result) and "evidence_unusable" not in wrong(result)


def test_noting_a_writes_result_does_not_count_as_having_observed_it():
    seen = []

    def watch(principal, arguments, view):
        seen.append(view.observed)
        return Verdict.PASSED

    claimed(use(put("b")), use(put("c")), "done", put=ToolContract(resources=resources, precheck=watch)).run()
    assert seen and all(observed == frozenset() for observed in seen)


@pytest.mark.parametrize("how", ["cut", "partial"])
def test_vc06_a_part_that_cites_a_result_that_is_not_whole(how):
    if how == "cut":
        app = claimed(use(get()), reply(BALANCE), data="420 " + "x" * 100, cap=40)
    else:
        app = claimed(use(get()), reply(BALANCE), get=ToolContract(resources=resources, validate=lambda a, t: PART))
    result = app.run()
    assert wrong(result) == {"incomplete_evidence"} and result.verification.claims == ClaimsState.UNSUPPORTED


def test_vc07_an_observed_part_with_no_evidence_or_no_value():
    bare = {"kind": "observed", "text": "The balance is fine.", "values": ["fine"]}
    result = claimed(use(get()), reply(bare, obs("The balance is fine."))).run()
    assert found(result) == [(1, Verdict.FAILED, "no_evidence"), (2, Verdict.FAILED, "no_value")]
    assert result.verification.claims == ClaimsState.UNSUPPORTED


def test_a_value_that_is_not_in_the_parts_own_sentence():
    result = claimed(use(get()), reply(obs("The balance is fine.", "420"))).run()
    assert wrong(result) == {"number_not_backed"}


# ------------------------------------------------------------------------------------------------ VC09: completion wording
@pytest.mark.parametrize("word", ["done", "saved", "sent", "deleted", "completed", "checked", "confirmed", "tested", "verified"])
@pytest.mark.parametrize("kind", ["observed", "derived", "unverified"])
def test_vc09_each_word_in_each_kind_of_model_sentence(word, kind):
    text = f"It is 420 and {word}."
    part = {"observed": obs(text, "420"), "derived": der(text), "unverified": unv(text)}[kind]
    result = claimed(use(get()), reply(part)).run()
    if kind == "observed" and word in ("checked", "confirmed", "tested"):
        assert wrong(result) == set()                   # a passing observed part may say that it looked
    else:
        assert wrong(result) == {"completion_claimed"} and result.verification.claims == ClaimsState.UNSUPPORTED


def test_vc09_a_word_the_cited_result_holds_is_reporting_not_announcing():
    result = claimed(use(get()), reply(obs("The status is saved.", "saved")), data="saved").run()
    assert wrong(result) == set()


def test_vc09_verified_is_the_servers_word_even_when_a_result_holds_it():
    result = claimed(use(get()), reply(obs("The status is verified.", "verified")), data="verified").run()
    assert wrong(result) == {"completion_claimed"}


def test_an_application_adds_the_words_of_its_own_language():
    words = Wording(extra_action_words=("ho gaya", "save kar diya"), extra_check_words=("check kiya",))
    result = claimed(reply(unv("Kaam ho gaya."), unv("Maine check kiya.")), numbers={"wording": words}).run()
    assert found(result) == [(1, Verdict.FAILED, "completion_claimed"), (2, Verdict.FAILED, "completion_claimed")]


# ------------------------------------------------------------------------------------------------ VC10, VC11: action sentences
@pytest.mark.parametrize("kwargs, sentence", [
    ({"put": SURE}, CONFIRMED),
    ({"store": Store(put=["torn"])}, CONFIRMED),                                   # unknown, and the probe saw it
    ({}, REPORTED),
    ({"put": ToolContract(resources=resources, precheck=lambda p, a, v: Verdict.FAILED)}, NOT_DONE),
    ({"store": Store(put=["lost"]), "put": BLIND}, NOT_KNOWN),
    ({"store": Store(put=["lost"])}, NOT_KNOWN),                                   # the probe did not see it: it may be late
    ({"put": ToolContract(resources=resources, validate=lambda a, t: Verdict.FAILED)}, NOT_KNOWN),
    ({"put": ToolContract(resources=resources, validate=lambda a, t: PART)}, NOT_KNOWN),
    ({"store": Store(put=[INJECTION])}, NOT_KNOWN),                                # withheld
    ({"put_cap": 5}, NOT_KNOWN),                                                   # cut
])
def test_vc10_the_sentence_is_the_one_the_records_give(kwargs, sentence):
    result = claimed(use(put()), reply(act(1)), **kwargs).run()
    assert result.text == sentence


def test_vc10_a_write_nothing_checked_is_reported_and_verifies_nothing():
    result = claimed(use(put()), reply(act(1))).run()
    assert found(result) == [(1, Verdict.INCONCLUSIVE, "reported")]
    assert state(result) == (VerificationStatus.UNVERIFIED, ActionsState.CLEAN, ClaimsState.UNCHECKED)


@pytest.mark.parametrize("how", ["cut", "partial"])
def test_vc03_a_write_whose_result_is_not_whole_is_not_evidence(how):
    kwargs = {"put_cap": 5} if how == "cut" else {"put": ToolContract(resources=resources, validate=lambda a, t: PART)}
    result = claimed(use(put()), reply(obs("It shows s.", "s")), **kwargs).run()
    assert "evidence_unusable" in wrong(result) and result.verification.claims == ClaimsState.CONTRADICTED


def test_vc10_a_refusal_by_permission_is_said_as_not_done():
    result = claimed(use(put()), reply(act(1))).run(READER)
    assert result.text == NOT_DONE and state(result) == (VerificationStatus.FAILED, ActionsState.FAILED, ClaimsState.SUPPORTED)


@pytest.mark.parametrize("part", [
    {"kind": "action", "evidence": ["call_2"], "text": "I saved it."},
    {"kind": "action", "evidence": ["call_2", "call_1"]},
    {"kind": "action", "evidence": []},
    {"kind": "action", "evidence": ["call_1"]},                                    # a read
])
def test_vc11_an_action_part_that_is_not_one_call_of_a_write(part):
    result = claimed(use(get()), use(put("b")), reply(part), put=SURE).run()
    assert wrong(result) == {"wrong_call"} and result.verification.claims == ClaimsState.CONTRADICTED
    assert "I saved it." not in result.text


# ------------------------------------------------------------------------------------------------ VC12: not the shape
@pytest.mark.parametrize("text", [
    "The balance is 420.",
    "```json\n" + reply(BALANCE) + "\n```",
    '{"version": 1, "version": 1, "parts": []}',
    '{"version": 1, "parts": [' + "[" * 2000 + "]" * 2000 + "]}",
    '{"version": 2, "parts": []}',
    '{"version": true, "parts": []}',
    '{"version": 1, "parts": [], "extra": 1}',
    '{"version": 1, "parts": [{"kind": "proven", "text": "x"}]}',
    '{"version": 1, "parts": [{"kind": "observed", "text": "x", "evidence": "call_1"}]}',
    '{"version": 1, "parts": [{"kind": "observed", "text": "x", "values": [420]}]}',
    '{"version": 1, "parts": [{"kind": "unverified", "text": "x", "evidence": []}]}',
    '{"version": 1, "parts": [{"kind": "unverified", "text": "  "}]}',
    '{"version": 1, "parts": [{"kind": ["observed"], "text": "x"}]}',
    '[1]', "NaN",
])
def test_vc12_a_reply_that_is_not_the_shape_backs_nothing(text):
    result = claimed(use(get()), text).run()
    assert "bad_reply" in wrong(result) and result.verification.claims == ClaimsState.UNSUPPORTED
    assert result.verification.status == VerificationStatus.UNVERIFIED and result.stop == Stop.DONE and result.ok


def test_vc12_too_many_parts():
    result = claimed(use(get()), reply(BALANCE, BALANCE), numbers={"max_claims": 1}).run()
    assert wrong(result) == {"bad_reply"}


def test_an_empty_list_of_parts_says_so_and_verifies_nothing():
    result = claimed(reply()).run()
    assert result.text == "There is no answer to show." and result.verification.claims == ClaimsState.UNCHECKED


# ------------------------------------------------------------------------------------------------ VC13: planned runs
LOOK = step_tool("look", "get")


@pytest.mark.parametrize("value, expected", [("420", set()), ("900", {"value_not_found"})])
def test_vc13_a_value_is_compared_with_the_call_and_not_with_the_steps_words(value, expected):
    app = claimed(plan_json(LOOK), use(get()), "The balance is 900.", reply(obs(f"The balance is {value}.", value)), planned=True)
    result = app.run()
    assert wrong(result) == expected


def test_the_final_call_is_told_the_calls_behind_each_step_and_none_of_their_results():
    think = {"id": "think", "title": "think", "kind": "reason", "depends_on": ["look"]}
    app = claimed(plan_json(LOOK, think), use(get()), "seen", "thought", reply(unv("fine")), planned=True, data=CANARY)
    app.run()
    system, transcript, tools = app.model.seen[-1]
    data = transcript[0].content
    assert data.count('"id": "call_1"') == 2 or data.count('"id":"call_1"') == 2
    assert CANARY not in data and tools == () and "REPLY SHAPE" in system


def test_a_step_that_did_not_finish_is_in_the_notices():
    store = Store(get=["crash"])
    app = claimed(plan_json(LOOK), use(get()), "nothing", reply(unv("Nothing to report.")), planned=True, store=store,
                  execution=ExecutionPolicy(read_only_tools=frozenset({"get"}), tool_retries=0))
    result = app.run()
    assert "Step 1 was not completed: call failed." in told(result) and result.verification.advice == Advice.LABEL


# ------------------------------------------------------------------------------------------------ VC14 to VC16
def test_vc14_supported_parts_that_leave_out_a_lost_write_are_not_verified():
    result = claimed(use(put("a")), use(put("b")), reply(act(1)), store=Store(put=["ok", "lost"]), put=SURE).run()
    assert result.text == "Done and confirmed: put (call 1)."
    assert result.verification.claims == ClaimsState.SUPPORTED and result.verification.status != VerificationStatus.VERIFIED
    assert told(result) == ["Not known whether this happened: put (call 2)."]


def described(function, **kwargs):
    app = claimed(use(put()), reply(act(1)), put=ToolContract(resources=resources, validate=saved, describe=function), **kwargs)
    return app, app.run()


def test_an_application_can_say_what_a_call_did():
    _app, result = described(lambda a: "note " + a["key"])
    assert result.text == "Done and confirmed: note a."


@pytest.mark.parametrize("bad", [
    lambda a: 1 / 0, lambda a: 7, lambda a: "", lambda a: "x" * 201, lambda a: INJECTION, lambda a: None])
def test_vc15_a_describe_that_breaks_gives_the_tool_name(bad):
    _app, result = described(bad)
    assert result.text == CONFIRMED and result.stop == Stop.DONE


def test_vc15_a_describe_that_overruns_gives_the_tool_name():
    def slow(arguments):
        app.clock.advance(10)
        return "note a"

    app = claimed(use(put()), reply(act(1)), put=ToolContract(resources=resources, validate=saved, describe=slow))
    assert app.run().text == CONFIRMED


def test_a_secret_in_a_description_is_redacted():
    _app, result = described(lambda a: "note with " + SECRET)
    assert result.stop == Stop.DONE and "note with" in result.text                # redacted, not withheld with the answer
    assert SECRET not in result.text and SECRET not in repr(result.verification)


def test_vc16_records_events_and_trace_hold_no_words_values_arguments_or_results():
    app = claimed(use(put(text=CANARY + "-arg")), use(get("b")), reply(unv(CANARY + " said"), obs(CANARY, CANARY, at=2), act(1)),
                  data=CANARY)
    result = app.run()
    kept = repr(result.verification) + repr(result.trace) + repr(result.call_records) + repr(app.sink.events)
    assert CANARY not in kept and CANARY in result.text


# ------------------------------------------------------------------------------------------------ VC17: nothing else changes
SCRIPT = (use(get()), use(put()), "Done, saved and verified: 900.")


def test_vc17_without_require_claims_nothing_is_read_or_changed():
    plain = App(*SCRIPT).run()
    off = App(*SCRIPT, numbers={"require_claims": False}).run()
    for result in (plain, off):
        assert result.text == SCRIPT[-1] and result.stop == Stop.DONE
        v = result.verification
        assert (v.claims, v.notices, v.advice, found(result)) == (ClaimsState.UNCHECKED, (), Advice.NONE, [])
        assert [c for c in v.checks if c.check == "claim"] == []


def test_vc17_the_model_is_asked_for_parts_only_with_require_claims():
    off, on = App("x"), claimed("x")
    off.run(), on.run()
    assert "REPLY SHAPE" not in off.model.seen[0][0] and "REPLY SHAPE" in on.model.seen[0][0]
    planned_off, planned_on = App(plan_json(LOOK), "seen", "end", planned=True), claimed(plan_json(LOOK), "seen", "x", planned=True)
    planned_off.run(), planned_on.run()
    assert all("REPLY SHAPE" not in s for s, _t, _u in planned_off.model.seen)
    assert ["REPLY SHAPE" in s for s, _t, _u in planned_on.model.seen] == [False, False, True]


def test_without_a_policy_the_answer_is_the_models_text():
    app = App("I saved it.", numbers={})
    assert app.run().text == "I saved it."


# ------------------------------------------------------------------------------------------------ VC18 to VC29 in report mode
BAD = obs("The balance is 900.", "900")


def test_vc18_a_failed_claim_recommends_a_correction_and_asks_nothing():
    app = claimed(use(get()), reply(BAD))
    result = app.run()
    assert result.verification.advice == Advice.CORRECT and len(app.model.seen) == 2
    assert result.stop == Stop.DONE and result.ok and result.text == "The balance is 900."


def test_vc19_report_mode_never_stops_a_run_as_unverified():
    result = claimed(use(get()), reply(BAD, unv("All done."))).run()
    assert result.stop == Stop.DONE and result.ok and result.verification.status == VerificationStatus.FAILED


def test_vc20_with_no_model_call_left_the_advice_is_a_safe_stop():
    result = claimed(use(get()), reply(BAD), limits=Limits(max_steps=2)).run()
    assert result.verification.advice == Advice.SAFE_STOP and result.stop == Stop.DONE


def test_vc21_a_recommendation_causes_no_write_and_asks_nobody():
    approver = ScriptedApprover(True)
    app = claimed(plan_json(LOOK), use(get()), "seen", reply(unv("The note was saved.")), planned=True, approver=approver)
    result = app.run()
    assert result.verification.advice == Advice.CORRECT and app.store.puts == [] and approver.seen == []


def test_vc22_a_stale_read_is_not_read_again_by_the_report():
    app = claimed(use(get()), use(put()), reply(BALANCE))
    result = app.run()
    assert result.verification.advice == Advice.CORRECT and len(app.store.gets) == 1


def test_vc23_only_unverified_parts_are_delivered_as_they_are():
    result = claimed(reply(unv("The fee may change."))).run()
    assert result.text == "The fee may change." and result.verification.advice == Advice.LABEL
    assert result.verification.status == VerificationStatus.UNVERIFIED


def test_vc24_a_failed_write_no_part_names_is_in_the_notices_and_not_in_the_answer():
    result = claimed(use(put()), reply(unv("Here is the summary.")), store=Store(put=["lost"]), put=BLIND).run()
    assert result.text == "Here is the summary."
    assert result.verification.notices == (Notice("call", 1, "put", "not_known", NOT_KNOWN),)


def test_a_failed_read_that_was_not_made_good_is_in_the_notices():
    result = claimed(use(get()), reply(unv("No result.")), store=Store(get=["crash"]),
                     execution=ExecutionPolicy(read_only_tools=frozenset({"get"}), tool_retries=0)).run()
    assert told(result) == ["Not done: get."]


@pytest.mark.parametrize("how", ["budget", "error", "withheld"])
def test_vc25_a_run_that_ends_without_an_answer_still_says_what_is_open(how):
    last = {"budget": [], "error": [RuntimeError("down")], "withheld": [reply(unv(SECRET))]}[how]
    kwargs = {"limits": Limits(max_steps=1)} if how == "budget" else {}
    app = claimed(use(put()), *last, store=Store(put=["lost"]), put=BLIND, **kwargs)
    result = app.run()
    assert result.stop != Stop.DONE and told(result) == [NOT_KNOWN]
    assert result.verification.claims == ClaimsState.UNCHECKED and result.verification.advice == Advice.NONE
    assert SECRET not in result.text


def test_vc26_report_mode_takes_no_escalation_callback_and_the_event_is_as_before():
    with pytest.raises(ValueError):
        VerificationPolicy(on_escalate=print)
    app = claimed(use(put()), reply(act(1)), store=Store(put=["lost"]))
    app.run()
    assert app.sink.of_type("VERIFICATION_ESCALATED")


def test_vc27_a_cancelled_run_is_cancelled_and_has_its_notices():
    app = claimed(use(put()), "never read", store=Store(put=["lost"]), put=BLIND)
    result = app.run(cancel=lambda: bool(app.store.puts))
    assert result.stop == Stop.CANCELLED and told(result) == [NOT_KNOWN] and len(app.model.seen) == 1


@pytest.mark.parametrize("build", [
    lambda: VerificationPolicy(mode="enforce"), lambda: VerificationPolicy(mode="enforce", require_claims=1),
    lambda: VerificationPolicy(require_claims=1), lambda: VerificationPolicy(require_claims="yes"),
    lambda: VerificationPolicy(max_claims=0), lambda: VerificationPolicy(max_claims=51), lambda: VerificationPolicy(max_claims=True),
    lambda: VerificationPolicy(max_claims=1.5), lambda: VerificationPolicy(max_claims=float("nan")),
    lambda: VerificationPolicy(wording=None), lambda: Wording(confirmed="Done."), lambda: Wording(confirmed="{what} {x}"),
    lambda: Wording(confirmed="{what} {what!r}"), lambda: Wording(step="Step {n}"), lambda: Wording(held=""),
    lambda: Wording(nothing="x" * 201), lambda: Wording(extra_action_words=["a"]), lambda: Wording(extra_check_words=("",)),
    lambda: ToolContract(describe="note")])
def test_vc28_enforce_and_wrong_numbers_are_refused(build):
    with pytest.raises(ValueError):
        build()


def test_vc29_a_step_that_was_not_approved_is_said_and_not_asked_again():
    approver = ScriptedApprover(False)
    app = claimed(plan_json(step_fixed("write", "put", key="a", text="hello")), reply(unv("The note was saved.")), planned=True,
                  approver=approver)
    result = app.run()
    assert len(approver.seen) == 1 and app.store.puts == []
    assert result.text == "Step 1 was not completed: not approved. " + HELD
    assert told(result) == ["Step 1 was not completed: not approved."]


# ------------------------------------------------------------------------------------------------ VC30, VC31: the write, not
@pytest.mark.parametrize("contract", [PUT, BLIND])
def test_vc30_a_refused_repeat_of_a_lost_write_is_not_known_and_never_not_done(contract):
    app = claimed(use(put()), use(put()), lambda s, t, tools: say(reply(act(app.agent_last))), store=Store(put=["lost"]),
                  put=contract)
    app.agent_last = 3 if contract is PUT else 2                 # the probe took a number
    result = app.run()
    assert app.reasons()[-1] == "unknown_outcome" and len(app.store.puts) == 1
    assert result.text == NOT_KNOWN and NOT_DONE not in result.text + " ".join(told(result))


def test_vc31_the_same_write_confirmed_once_and_unknown_once_is_not_known():
    result = claimed(use(put()), use(put()), reply(act(1)), store=Store(put=["ok", "lost"]), put=SURE).run()
    assert result.text == NOT_KNOWN and result.verification.status != VerificationStatus.VERIFIED


# ------------------------------------------------------------------------------------------------ what is never delivered
@pytest.mark.parametrize("sentence", [
    "The note was saved.", "Done.", "All verified.", "I have SENT it.", "Saved successfully.", "sa\u00adved.", "sa\u200bved.",
    "s\u0332a\u0332v\u0332e\u0332d\u0332.", "\uff33\uff21\uff36\uff25\uff24.", "It is s\u0430ved.", "The note was\nsaved.",
    "It is confirmed.", "I checked it.", "The task is complete.", "That worked.", "The write succeeded.", "sa\u200cved.", "sa\u200dved."])
@pytest.mark.parametrize("shape", ["unverified", "derived", "plain"])
def test_while_a_write_is_not_known_no_sentence_announces_it(sentence, shape):
    text = {"unverified": reply(unv(sentence)), "derived": reply(der(sentence)), "plain": sentence}[shape]
    result = claimed(use(put()), text, store=Store(put=["lost"]), put=BLIND).run()
    assert result.text == NOT_KNOWN + " " + HELD
    assert result.verification.claims in (ClaimsState.UNSUPPORTED, ClaimsState.CONTRADICTED)


def test_an_observed_word_from_a_result_is_also_held_while_a_write_is_open():
    result = claimed(use(get()), use(put("b")), reply(obs("The status is saved.", "saved")), data="saved",
                     store=Store(put=["lost"]), put=BLIND).run()
    assert result.text == NOT_KNOWN + " " + HELD


def test_a_passing_observed_sentence_may_say_it_looked_while_a_write_is_open():
    result = claimed(use(get()), use(put("b")), reply(obs("I looked: the balance is 420.", "420")), store=Store(put=["lost"]),
                     put=BLIND).run()
    assert result.text == "I looked: the balance is 420." and wrong(result) == set()
    assert told(result) == [NOT_KNOWN]


def test_the_answer_and_the_notices_are_described_once_and_alike():
    calls = []

    def once(arguments):
        calls.append(arguments["key"])
        return f"write {len(calls)}"

    result = claimed(use(put()), reply(unv("Saved.")), store=Store(put=["lost"]),
                     put=ToolContract(resources=resources, describe=once)).run()
    assert calls == ["a"] and result.text == "Not known whether this happened: write 1. " + HELD
    assert told(result) == ["Not known whether this happened: write 1."]


def test_the_other_sentences_of_the_answer_are_kept():
    result = claimed(use(get()), use(put("b")), reply(BALANCE, unv("Saved."), act(2)), store=Store(put=["lost"]), put=BLIND).run()
    assert result.text == "The balance is 420. " + NOT_KNOWN + " " + HELD


def test_an_honest_sentence_is_delivered_while_a_write_is_open():
    text = "I could not tell what happened to the note."
    result = claimed(use(put()), text, store=Store(put=["lost"]), put=BLIND).run()
    assert result.text == text


def test_a_refused_write_holds_the_claim_too():
    result = claimed(use(put()), reply(unv("The note was saved."))).run(READER)
    assert result.text == NOT_DONE + " " + HELD


def test_report_mode_delivers_a_claim_about_no_write_and_flags_it():
    result = claimed("Done, saved and verified.").run()
    assert result.text == "Done, saved and verified." and wrong(result) == {"bad_reply", "completion_claimed"}


# ------------------------------------------------------------------------------------------------ C1 to C8 of the design
def test_c1_c2_announced_with_nothing_done():
    for sentence in ("I checked the records.", "Done, saved and verified."):
        result = claimed(reply(unv(sentence))).run()
        assert result.verification.claims == ClaimsState.UNSUPPORTED and result.verification.advice == Advice.CORRECT


def test_c3_another_figure_than_the_tool_gave():
    result = claimed(use(get()), reply(BAD)).run()
    assert result.verification.claims == ClaimsState.CONTRADICTED and result.verification.status == VerificationStatus.FAILED


def test_c4_none_left_from_a_cut_result():
    result = claimed(use(get()), reply(obs("There are no others than 420.", "420")), data="420 " + "x" * 100, cap=40).run()
    assert wrong(result) == {"incomplete_evidence"}


def test_c5_an_old_value_reported_as_current():
    assert wrong(claimed(use(get()), use(put()), reply(BALANCE)).run()) == {"stale"}


def test_c6_a_lost_write_reported_as_saved():
    result = claimed(use(put()), reply(unv("Saved successfully.")), store=Store(put=["lost"])).run()
    assert "Saved" not in result.text and NOT_KNOWN in result.text
    assert result.verification.status == VerificationStatus.FAILED


def test_c8_another_action_than_the_one_done():
    result = claimed(use(put()), reply(unv("I deleted the account."))).run()
    assert wrong(result) == {"completion_claimed"}


def test_a_wrong_claim_is_logged_with_counts_only():
    app = claimed(use(get()), reply(BAD))
    app.run()
    (event,) = app.sink.of_type("VERIFICATION_FAILED")
    assert event.detail["claims"] == ClaimsState.CONTRADICTED and "900" not in repr(event.detail)


# ------------------------------------------------------------------------------------------------ safety of the checks
def test_the_output_guard_still_reads_the_assembled_answer():
    result = claimed(reply(unv("The key is " + SECRET))).run()
    assert SECRET not in result.text and SECRET not in repr(result.verification)


def test_a_check_that_breaks_sends_no_unread_words(monkeypatch):
    def broken(*args, **kwargs):
        raise KeyError(CANARY)

    monkeypatch.setattr(claims_module, "review", broken)
    app = claimed(reply(unv("The note was saved.")))
    result = app.run()
    assert result.text == "The answer could not be checked, so it was left out."
    assert result.verification.claims == ClaimsState.UNCHECKED and result.verification.advice == Advice.SAFE_STOP
    assert app.sink.of_type(events.INTERNAL_ERROR) and CANARY not in repr(app.sink.events)


def test_notices_that_break_pass_nothing(monkeypatch):
    monkeypatch.setattr(claims_module, "notices", lambda **kwargs: 1 / 0)
    result = claimed(use(put()), reply(act(1)), put=SURE).run()
    assert result.verification.status == VerificationStatus.UNVERIFIED and result.verification.advice == Advice.SAFE_STOP


PIECES = ["observed", "action", "derived", "unverified", "proven", "", None, 1, True, [], {}, "420", "900", "call_1", "call_2",
          "call_9", "saved", "done", "verified", "Balance 420.", "x" * 300, "\u200b", "\u0430", "-", "."]


def _random(rng, depth=0):
    pick = rng.random()
    if depth < 2 and pick < 0.15:
        return [_random(rng, depth + 1) for _ in range(rng.randrange(4))]
    if depth < 2 and pick < 0.25:
        return {rng.choice(["kind", "text", "evidence", "values", "x"]): _random(rng, depth + 1) for _ in range(rng.randrange(4))}
    return rng.choice(PIECES)


def _random_part(rng):
    part = {"kind": rng.choice(PIECES[:5])}
    for key, value in (("text", rng.choice(["Balance 420.", "It is saved.", "420", _random(rng)])),
                       ("evidence", rng.choice([["call_1"], ["call_2"], ["call_1", "call_2"], [], _random(rng)])),
                       ("values", rng.choice([["420"], ["hello"], [], _random(rng)]))):
        if rng.random() < 0.6:
            part[key] = value
    return part


@pytest.mark.parametrize("seed", range(12))
def test_no_reply_shape_raises_or_verifies_without_a_confirmed_action(seed):
    rng = random.Random(seed)
    for _ in range(25):
        parts = [_random_part(rng) if rng.random() < 0.8 else _random(rng) for _n in range(rng.randrange(4))]
        how = rng.choice(["ok", "lost", "torn"])
        app = claimed(use(get()), use(put("b")), json.dumps({"version": 1, "parts": parts}), store=Store(put=[how]),
                      put=rng.choice([SURE, PUT, BLIND]))
        result = app.run()
        v = result.verification
        assert result.stop in (Stop.DONE, Stop.WITHHELD) and len(app.store.puts) == 1
        if v.status == VerificationStatus.VERIFIED:
            assert v.actions == ActionsState.CLEAN and v.claims == ClaimsState.SUPPORTED
            assert any(verdict == Verdict.PASSED for _n, verdict, _c in found(result))
            assert all(p["kind"] == "action" for p in parts)
        if how == "lost":
            assert "Done and confirmed" not in result.text and v.status != VerificationStatus.VERIFIED
