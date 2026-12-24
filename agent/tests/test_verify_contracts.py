"""Self-verification V2 (docs/SELF_VERIFICATION_DESIGN.md): tool contracts, stale reads and probes of unknown writes. Offline.

The application here is a small store of notes: `get` reads one, `put` writes one, `log` writes and has no contract. VF numbers
are those of section 12 of the design.
"""
import dataclasses
import json
import math

import pytest
from helpers import CANARY, INJECTION, READER, SECRET, WRITER, Clock, Principal

from hermes_agent import (DENIED_TEXT, UNKNOWN_TEXT, VERIFICATION_ESCALATED, ActionsState, Agent, ExecutionPolicy, Limits,
                          PlanPolicy, PlannedAgent, Probe, ProbeOutcome, RunView, Stop, ToolContract, Verdict,
                          VerificationPolicy, VerificationStatus)
from hermes_agent.testing import ScriptedApprover, ScriptedModel, call, plan_json, say, step_fixed, step_tool, use
from secbase.core import events
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner

PASS, FAIL, UNSURE, PART = Verdict.PASSED, Verdict.FAILED, Verdict.INCONCLUSIVE, Verdict.PARTIAL


def resources(args):
    return ("note:" + args["key"],)


def shows_the_text(args, text):
    return PASS if json.loads(text)["text"] == args["text"] else FAIL


PROBE = Probe("get", lambda args: {"key": args["key"]}, shows_the_text)
GET = ToolContract(resources=resources)
PUT = ToolContract(resources=resources, probe=PROBE)


class Store:
    """`put` and `get` take their next behaviour from a list; the last one repeats. "torn" stores and then breaks, "lost" breaks
    before storing: both leave the caller not knowing."""

    def __init__(self, put=("ok",), get=("ok",)):
        self.data: dict = {}
        self.puts: list = []
        self.gets: list = []
        self.logs: list = []
        self.put_script, self.get_script = list(put), list(get)

    def _next(self, script, done):
        return script[min(done, len(script)) - 1]

    def put(self, key, text):
        self.puts.append((key, text))
        how = self._next(self.put_script, len(self.puts))
        if how == "lost":
            raise RuntimeError("disk " + CANARY)
        self.data[key] = text
        if how == "torn":
            raise RuntimeError("disk " + CANARY)
        return "saved " + key if how == "ok" else how

    def get(self, key):
        self.gets.append(key)
        how = self._next(self.get_script, len(self.gets))
        if how == "crash":
            raise RuntimeError("disk")
        if how != "ok":
            return how
        return json.dumps({"key": key, "text": self.data.get(key, "")})

    def log(self, text):
        self.logs.append(text)
        return "logged"


class App:
    def __init__(self, *turns, planned=False, store=None, get=GET, put=PUT, log=None, numbers=None, limits=Limits(max_steps=30),
                 execution=None, approver=None, clock=None, cap=8000, authorize=None, contracts=None, plan_policy=None, put_cap=8000):
        self.store = store or Store()
        self.clock = clock or Clock()
        self.registry = ToolRegistry()
        self.registry.register(Tool("get", "read", {"key": Param("str", max_len=40)}, self.store.get, max_result_chars=cap))
        self.registry.register(Tool("put", "write", {"key": Param("str", max_len=40), "text": Param("str", max_len=200)},
                                    self.store.put, max_result_chars=put_cap))
        self.registry.register(Tool("peek", "read", {"key": Param("str", max_len=40)}, self.store.get))
        self.registry.register(Tool("log", "write", {"text": Param("str", max_len=200)}, self.store.log))
        self.sink = events.MemorySink()
        security = events.SecurityLog(self.sink)
        self.runner = ToolRunner(self.registry, authorize=authorize or (lambda p, perm: perm in p.permissions), log=security)
        self.model = ScriptedModel([say(t) if isinstance(t, str) else t for t in turns])
        if contracts is None:
            contracts = {name: c for name, c in (("get", get), ("put", put), ("log", log)) if c is not None}
        self.policy = VerificationPolicy(contracts=contracts, **(numbers or {}))
        kwargs = {"limits": limits, "log": security, "clock": self.clock, "verification": self.policy,
                  "execution": execution or ExecutionPolicy(read_only_tools=frozenset({"get"}))}
        if planned:
            self.approver = approver or ScriptedApprover(True)
            if plan_policy:
                kwargs["policy"] = plan_policy
            self.agent = PlannedAgent(self.model, self.runner, approver=self.approver, **kwargs)
        else:
            self.agent = Agent(self.model, self.runner, **kwargs)

    def run(self, principal=WRITER, **kwargs):
        return self.agent.run(principal, "Do the task and report.", **kwargs)

    def told(self) -> str:
        return "\n".join(m.content for _s, transcript, _t in self.model.seen for m in transcript if m.role == "tool")

    def reasons(self) -> list:
        return [e.detail["reason"] for e in self.sink.of_type(events.TOOL_DENIED)]


def get(key="a"):
    return call("get", key=key)


def put(key="a", text="hello"):
    return call("put", key=key, text=text)


def of(result, check) -> list:
    """(call or step number, verdict, code) of every record of one check."""
    return [(c.subject_n, c.verdict, c.code) for c in result.verification.checks if c.check == check]


def actions(result) -> str:
    return result.verification.actions


def probes(result) -> list:
    return [(e.tool, e.state, e.probe) for e in result.verification.effects]


def kinds(app) -> list:
    return [e.type for e in app.sink.events]


# ------------------------------------------------------------------------------------------------ stale reads
def test_vf10_a_read_is_stale_after_a_write_to_what_it_read():
    result = App(use(get()), use(put()), "Done.").run()
    assert of(result, "fresh") == [(1, FAIL, "moved")]
    assert actions(result) == ActionsState.CLEAN and result.ok      # evidence only: the report changes nothing about the run


def test_a_write_elsewhere_leaves_a_read_current_and_so_does_a_read_after_the_write():
    assert of(App(use(get("a")), use(put("b")), "Done.").run(), "fresh") == [(1, PASS, "")]
    assert of(App(use(put()), use(get()), "Done.").run(), "fresh") == [(2, PASS, "")]


def test_vf11_a_write_whose_outcome_is_not_known_makes_earlier_reads_stale():
    result = App(use(get()), use(put()), "Done.", store=Store(put=["lost"]), put=ToolContract(resources=resources)).run()
    assert of(result, "fresh") == [(1, FAIL, "moved")]


def test_a_refused_write_overtakes_nothing():
    refuse = ToolContract(resources=resources, precheck=lambda p, a, v: FAIL)
    result = App(use(get()), use(put()), "Done.", put=refuse).run()
    assert of(result, "fresh") == [(1, PASS, "")]


def test_a_write_with_no_declared_resources_overtakes_every_read():
    result = App(use(get("zzz")), use(call("log", text="x")), "Done.").run()
    assert of(result, "fresh") == [(1, FAIL, "moved")]


def test_a_read_with_no_declared_resources_is_overtaken_by_any_write():
    result = App(use(get()), use(put("b")), "Done.", get=None).run()
    assert of(result, "fresh") == [(1, FAIL, "moved")]


def test_a_resources_function_that_breaks_is_taken_to_touch_anything():
    def broken(args):
        raise KeyError(CANARY)

    result = App(use(get("zzz")), use(put()), "Done.", put=ToolContract(resources=broken)).run()
    assert of(result, "fresh") == [(1, FAIL, "moved")] and result.stop == Stop.DONE


@pytest.mark.parametrize("answer", ["note:zzz", [], {}, None, [1], [""], ["x" * 201], ["n"] * 33, 7])
def test_resources_in_a_shape_not_accepted_are_not_taken_as_declared(answer):
    result = App(use(get("zzz")), use(put()), "Done.", put=ToolContract(resources=lambda a: answer)).run()
    assert of(result, "fresh") == [(1, FAIL, "moved")]


@pytest.mark.parametrize("seconds,expected", [(0, (1, PASS, "")), (30, (1, PASS, "")), (30.5, (1, FAIL, "aged"))])
def test_vf12_a_read_older_than_its_age_is_stale(seconds, expected):
    clock = Clock()

    def later(system, transcript, tools):
        clock.advance(seconds)
        return say("Done.")

    result = App(use(get()), later, clock=clock, get=ToolContract(resources=resources, max_age_seconds=30)).run()
    assert of(result, "fresh") == [expected]


def test_without_any_contract_the_report_is_the_one_of_v1():
    result = App(use(get()), use(put()), "Done.", contracts={}).run()
    assert {c.check for c in result.verification.checks} == {"finished", "made_good"}
    assert probes(result) == [("put", "done", "")]


# ------------------------------------------------------------------------------------------------ results that are not all of it
def test_vf13_a_cut_result_is_recorded_as_incomplete_and_nothing_is_verified():
    store = Store(get=["row " * 100])
    result = App(use(get()), "There are no others.", store=store, cap=50).run()
    assert of(result, "complete") == [(1, FAIL, "cut")]
    assert result.verification.status == VerificationStatus.UNVERIFIED and result.verification.claims == "unchecked"


def test_a_contract_can_say_that_a_result_is_only_a_part():
    result = App(use(get()), "Done.", get=ToolContract(resources=resources, validate=lambda a, t: PART)).run()
    assert of(result, "valid") == [(1, PASS, "")] and of(result, "complete") == [(1, FAIL, "partial")]
    assert actions(result) == ActionsState.CLEAN


def test_a_whole_result_has_no_incomplete_record():
    result = App(use(get()), "Done.").run()
    assert of(result, "complete") == []


def test_a_write_that_was_only_partly_done_is_not_called_clean():
    result = App(use(put()), "Done.", put=ToolContract(validate=lambda a, t: PART)).run()
    assert of(result, "post_check") == [(1, UNSURE, "partial")]
    assert actions(result) == ActionsState.UNRESOLVED


# ------------------------------------------------------------------------------------------------ output contracts
def answers_the_key(args, text):
    return PASS if json.loads(text)["key"] == args["key"] else FAIL


def test_a_result_that_passes_its_contract_is_recorded_as_valid():
    result = App(use(get()), "Done.", get=ToolContract(resources=resources, validate=answers_the_key)).run()
    assert of(result, "valid") == [(1, PASS, "")] and actions(result) == ActionsState.CLEAN


def test_a_read_that_fails_its_contract_was_not_made_good():
    store = Store(get=['{"key": "other", "text": ""}'])
    result = App(use(get()), "Done.", store=store, get=ToolContract(validate=answers_the_key)).run()
    assert of(result, "valid") == [(1, FAIL, "invalid")] and of(result, "made_good") == [(1, FAIL, "invalid")]
    assert result.verification.status == VerificationStatus.FAILED
    assert result.ok and '{\\"key\\": \\"other\\"' in app_told_of(store, get=ToolContract(validate=answers_the_key))


def app_told_of(store, **kwargs) -> str:
    """In report mode the model is given the result as it is."""
    app = App(use(get()), "Done.", store=Store(get=store.get_script), **kwargs)
    app.run()
    return app.told()


def test_a_later_good_read_of_the_same_thing_makes_a_bad_one_good():
    store = Store(get=['{"key": "other", "text": ""}', "ok"])
    result = App(use(get()), use(get()), "Done.", store=store,
                 get=ToolContract(resources=resources, validate=answers_the_key)).run()
    assert actions(result) == ActionsState.CLEAN
    assert of(result, "valid") == [(1, FAIL, "invalid"), (2, PASS, "")]


def test_a_bad_read_is_not_evidence_that_can_go_stale():
    result = App(use(get()), use(put()), "Done.", get=ToolContract(resources=resources, validate=lambda a, t: FAIL)).run()
    assert of(result, "fresh") == []


def test_a_write_that_fails_its_post_check_is_not_repaired_by_a_later_one():
    store = Store(put=["saved nothing", "ok"])
    check = ToolContract(resources=resources, validate=lambda a, t: PASS if t == "saved " + a["key"] else FAIL)
    result = App(use(put(text="one")), use(put(text="two")), "Done.", store=store, put=check).run()
    assert of(result, "post_check") == [(1, FAIL, "invalid")]
    assert actions(result) == ActionsState.FAILED


def raises(*_):
    raise RuntimeError(CANARY)


@pytest.mark.parametrize("answer", [True, None, "PASSED", "yes", 1, (PASS,)])
def test_vf14_only_the_word_passed_passes(answer):
    result = App(use(get()), "Done.", get=ToolContract(validate=lambda a, t: answer)).run()
    assert of(result, "valid") == [(1, UNSURE, "unchecked")]
    assert actions(result) == ActionsState.UNRESOLVED


def test_vf14_a_check_that_raises_has_passed_nothing_and_says_nothing():
    app = App(use(get()), use(put()), "Done.", get=ToolContract(validate=raises),
              put=ToolContract(validate=raises))
    result = app.run()
    assert of(result, "made_good") == [(1, UNSURE, "unchecked")]        # the write has no `passed` of any kind
    assert of(result, "post_check") == [(2, UNSURE, "unchecked")]
    assert result.stop == Stop.DONE and CANARY not in repr(result) + repr([e.as_dict() for e in app.sink.events])


@pytest.mark.parametrize("seconds,verdict", [(5.0, PASS), (5.5, UNSURE)])
def test_vf15_the_verdict_of_a_check_that_overran_is_discarded(seconds, verdict):
    clock = Clock()

    def slow(args, text):
        clock.advance(seconds)
        return PASS

    result = App(use(get()), "Done.", clock=clock, get=ToolContract(validate=slow)).run()
    assert [v for _n, v, _c in of(result, "valid")] == [verdict]


def test_a_check_reads_the_redacted_text_the_model_was_sent():
    seen = []

    def keep(args, text):
        seen.append(text)
        return PASS

    App(use(get()), "Done.", store=Store(get=["the key is " + SECRET]), get=ToolContract(validate=keep)).run()
    assert seen and SECRET not in seen[0]


def test_a_withheld_result_is_not_validated():
    seen = []
    result = App(use(get()), "Done.", store=Store(get=[INJECTION]),
                 get=ToolContract(validate=lambda a, t: seen.append(t) or PASS)).run()
    assert seen == [] and of(result, "made_good") == [(1, FAIL, "withheld")]


def test_a_check_can_not_change_what_is_run_or_judged():
    def meddle(args, *_):
        args["text"] = "changed"
        args["key"] = "changed"
        return PASS

    store = Store()
    contract = ToolContract(resources=lambda a: meddle(a) and ("note:x",), validate=meddle,
                            precheck=lambda p, a, v: meddle(a))
    App(use(put()), "Done.", store=store, put=contract).run()
    assert store.puts == [("a", "hello")]


# ------------------------------------------------------------------------------------------------ prechecks
def test_vf16_a_precheck_that_refuses_stops_the_call():
    app = App(use(put()), "Done.", put=ToolContract(precheck=lambda p, a, v: FAIL))
    result = app.run()
    assert app.store.puts == [] and app.reasons() == ["precheck"]
    assert DENIED_TEXT in app.told()
    assert of(result, "precheck") == [(1, FAIL, "precheck")] and of(result, "made_good") == [(1, FAIL, "refused")]
    assert probes(result) == []


def test_a_precheck_that_passes_lets_the_call_run():
    seen = []

    def check(principal, args, view):
        seen.append((principal, args, view))
        return PASS

    app = App(use(put()), "Done.", put=ToolContract(precheck=check))
    result = app.run()
    assert app.store.puts == [("a", "hello")] and of(result, "precheck") == []
    (principal, args, view), = seen
    assert principal is WRITER and args == {"key": "a", "text": "hello"} and isinstance(view, RunView)


@pytest.mark.parametrize("check", [raises, lambda p, a, v: True, lambda p, a, v: None, lambda p, a, v: UNSURE,
                                   lambda p, a, v: PART, lambda p, a, v: a["missing"]])
def test_a_precheck_that_could_not_say_passed_refuses(check):
    app = App(use(put()), "Done.", put=ToolContract(precheck=check))
    result = app.run()
    assert app.store.puts == [] and app.reasons() == ["precheck_inconclusive"]
    assert of(result, "precheck") == [(1, UNSURE, "precheck")]


def test_a_precheck_that_overran_refuses():
    clock = Clock()

    def slow(principal, args, view):
        clock.advance(6)
        return PASS

    app = App(use(put()), "Done.", clock=clock, put=ToolContract(precheck=slow))
    app.run()
    assert app.store.puts == [] and app.reasons() == ["precheck_inconclusive"]


def test_a_precheck_that_passes_does_not_give_a_permission():
    app = App(use(put()), "Done.", put=ToolContract(precheck=lambda p, a, v: PASS))
    app.run(READER)
    assert app.store.puts == [] and app.reasons() == ["not_authorised"]


def test_a_precheck_can_ask_for_a_current_read_first():
    def read_first(principal, args, view):
        return PASS if "note:" + args["key"] in view.observed else FAIL

    contract = ToolContract(resources=resources, precheck=read_first)
    app = App(use(put()), use(get()), use(put()), use(put(text="again")), "Done.", put=contract)
    result = app.run()
    assert app.store.puts == [("a", "hello")]                        # before the read, and after it was overtaken: refused
    assert [n for n, _v, _c in of(result, "precheck")] == [1, 4]


def test_a_precheck_is_asked_again_before_a_retry():
    answers = [PASS, FAIL]
    app = App(use(get()), "Done.", store=Store(get=["crash"]),
              get=ToolContract(precheck=lambda p, a, v: answers.pop(0)),
              execution=ExecutionPolicy(read_only_tools=frozenset({"get"}), tool_retries=1))
    app.run()
    assert app.store.gets == ["a"] and app.reasons()[-1] == "precheck"


def test_a_cancel_that_arrives_during_a_precheck_stops_the_run_before_the_call():
    stop = []

    def check(principal, args, view):
        stop.append(True)
        return PASS

    app = App(use(put()), put=ToolContract(precheck=check))
    result = app.run(cancel=lambda: bool(stop))
    assert result.stop == Stop.CANCELLED and app.store.puts == []


def test_vf29_a_passing_precheck_is_not_an_approval():
    asked_before = []

    def check(principal, args, view):
        asked_before.append(len(app.approver.seen))
        return PASS

    plan = plan_json(step_fixed("save", "put", key="a", text="hello"))
    app = App(plan, "Done.", planned=True, put=ToolContract(precheck=check))
    result = app.run()
    assert len(app.approver.seen) == 1 and app.store.puts == [("a", "hello")]
    assert asked_before == [0, 1]                                    # once before asking, once before the call
    assert result.outcomes == (("save", "ok"),)


def test_vf29_a_person_saying_no_is_not_overruled_by_a_precheck():
    plan = plan_json(step_fixed("save", "put", key="a", text="hello"))
    app = App(plan, "Done.", planned=True, approver=ScriptedApprover(False), put=ToolContract(precheck=lambda p, a, v: PASS))
    result = app.run()
    assert app.store.puts == [] and result.outcomes == (("save", "not_approved"),)


def test_nobody_is_asked_about_a_call_the_precheck_refuses():
    plan = plan_json(step_fixed("save", "put", key="a", text="hello"))
    app = App(plan, "Done.", planned=True, put=ToolContract(precheck=lambda p, a, v: FAIL))
    result = app.run()
    assert app.approver.seen == [] and app.store.puts == [] and app.reasons() == ["precheck"]
    assert actions(result) == ActionsState.FAILED


def test_a_precheck_that_changes_its_mind_after_the_approval_stops_the_call():
    answers = [PASS, FAIL]
    plan = plan_json(step_fixed("save", "put", key="a", text="hello"))
    app = App(plan, "Done.", planned=True, put=ToolContract(precheck=lambda p, a, v: answers.pop(0)))
    app.run()
    assert len(app.approver.seen) == 1 and app.store.puts == []


def test_a_cancel_during_the_precheck_of_a_fixed_call_asks_nobody():
    stop = []

    def check(principal, args, view):
        stop.append(True)
        return PASS

    plan = plan_json(step_fixed("save", "put", key="a", text="hello"))
    app = App(plan, planned=True, put=ToolContract(precheck=check))
    result = app.run(cancel=lambda: bool(stop))
    assert result.stop == Stop.CANCELLED and app.approver.seen == [] and app.store.puts == []


# ------------------------------------------------------------------------------------------------ probes of unknown writes
def test_vf17_a_probe_confirms_a_write_without_making_it_again():
    app = App(use(put()), "Saved.", store=Store(put=["torn"]))
    result = app.run()
    assert app.store.puts == [("a", "hello")] and app.store.gets == ["a"]
    assert probes(result) == [("put", "unknown", ProbeOutcome.CONFIRMED_DONE)]
    assert of(result, "effect_known") == [(1, PASS, "confirmed_done")]
    assert actions(result) == ActionsState.CLEAN and result.verification.status == VerificationStatus.UNVERIFIED
    assert result.tool_calls == 2                                    # the probe is a call, and counted
    assert [(r.tool, r.state) for r in result.call_records] == [("put", "unknown")]
    assert [(t.name, t.outcome) for t in result.trace if t.kind == "verify" and t.name] == [("get", "confirmed_done")]
    assert VERIFICATION_ESCALATED not in kinds(app)
    assert UNKNOWN_TEXT in app.told() and "saved" not in app.told()  # the model is told what the call itself told


def test_vf18_a_probe_that_says_not_done_is_recorded_and_escalated_and_nothing_is_made_again():
    app = App(use(put()), use(put()), "Saved.", store=Store(put=["lost"]))
    result = app.run()
    assert app.store.puts == [("a", "hello")] and app.reasons() == ["handler_failed", "unknown_outcome"]
    assert probes(result) == [("put", "unknown", ProbeOutcome.CONFIRMED_NOT_DONE)]
    assert of(result, "effect_known") == [(1, FAIL, "confirmed_not_done")]
    assert result.verification.status == VerificationStatus.FAILED
    escalated, = app.sink.of_type(VERIFICATION_ESCALATED)
    assert escalated.detail == {"confirmed_not_done": 1, "still_unknown": 0}


def test_a_write_is_not_retried_because_a_probe_says_it_did_not_happen():
    app = App(use(put()), "Done.", store=Store(put=["lost"]),
              execution=ExecutionPolicy(read_only_tools=frozenset({"get"}), tool_retries=3))
    app.run()
    assert len(app.store.puts) == 1


def test_a_probe_is_made_only_for_a_write_of_unknown_outcome():
    app = App(use(put()), "Done.")
    app.run()
    assert app.store.gets == []
    app = App(use(put()), "Done.", put=ToolContract(precheck=lambda p, a, v: FAIL, probe=PROBE))
    app.run()
    assert app.store.gets == []


def still_unknown(**kwargs):
    kwargs.setdefault("store", Store(put=["torn"]))
    app = App(use(put()), "Saved.", **kwargs)
    result = app.run()
    assert probes(result) == [("put", "unknown", ProbeOutcome.STILL_UNKNOWN)]
    assert of(result, "effect_known") == [(1, UNSURE, "unknown")]
    assert actions(result) == ActionsState.UNRESOLVED and len(app.store.puts) == 1
    assert app.sink.of_type(VERIFICATION_ESCALATED)[0].detail == {"confirmed_not_done": 0, "still_unknown": 1}
    return app, result


def probe_with(args_from=PROBE.args_from, expect=PROBE.expect):
    return ToolContract(resources=resources, probe=Probe("get", args_from, expect))


@pytest.mark.parametrize("get_result", ["crash", INJECTION, "not json"])
def test_a_probe_call_that_gives_nothing_usable_leaves_the_outcome_unknown(get_result):
    still_unknown(store=Store(put=["torn"], get=[get_result]))


@pytest.mark.parametrize("expect", [raises, lambda a, t: True, lambda a, t: UNSURE, lambda a, t: None])
def test_a_probe_that_can_not_judge_leaves_the_outcome_unknown(expect):
    still_unknown(put=probe_with(expect=expect))


@pytest.mark.parametrize("args_from", [raises, lambda a: None, lambda a: "a", lambda a: {1: "a"}, lambda a: {"key": math.nan},
                                       lambda a: {"key": "x" * 5000}, lambda a: {"key": object()}])
def test_probe_arguments_that_can_not_be_sent_are_not_sent(args_from):
    app, _result = still_unknown(put=probe_with(args_from=args_from))
    assert app.store.gets == []


def test_probe_arguments_go_through_the_runners_rules():
    app, _result = still_unknown(put=probe_with(args_from=lambda a: {"key": a["key"], "extra": 1}))
    assert app.store.gets == [] and "unknown_argument" in app.reasons()


def test_a_probe_has_only_the_permissions_of_the_caller():
    writer_only = Principal("w", frozenset({"write"}))
    app = App(use(put()), "Saved.", store=Store(put=["torn"]))
    result = app.run(writer_only)
    assert app.store.gets == [] and "not_authorised" in app.reasons()
    assert probes(result) == [("put", "unknown", ProbeOutcome.STILL_UNKNOWN)]


def test_absence_is_not_read_from_a_cut_result():
    store = Store(put=["lost"])
    still_unknown(store=store, cap=10, put=probe_with(expect=lambda a, t: FAIL))


def test_a_part_confirms_nothing_even_when_the_effect_seems_to_be_in_it():
    still_unknown(store=Store(put=["torn"], get=["x" * 100]), cap=10, put=probe_with(expect=lambda a, t: PASS))


@pytest.mark.parametrize("shape,how,expected", [
    (FAIL, "torn", ProbeOutcome.STILL_UNKNOWN), (UNSURE, "torn", ProbeOutcome.STILL_UNKNOWN),
    (PART, "torn", ProbeOutcome.STILL_UNKNOWN), (PART, "lost", ProbeOutcome.STILL_UNKNOWN),
    (PASS, "lost", ProbeOutcome.CONFIRMED_NOT_DONE)])
def test_a_probes_result_has_to_pass_the_probe_tools_own_check(shape, how, expected):
    app = App(use(put()), "Saved.", store=Store(put=[how]), get=ToolContract(validate=lambda a, t: shape))
    assert probes(app.run()) == [("put", "unknown", expected)]


def test_a_probe_tools_own_precheck_holds_for_the_probe():
    app, _result = still_unknown(get=ToolContract(precheck=lambda p, a, v: FAIL))
    assert app.store.gets == []


def test_probes_are_bounded():
    app = App(use(put("a")), use(put("b")), "Saved.", store=Store(put=["torn"]), numbers={"max_probes": 1})
    result = app.run()
    assert app.store.gets == ["a"]
    assert [p for _t, _s, p in probes(result)] == [ProbeOutcome.CONFIRMED_DONE, ProbeOutcome.STILL_UNKNOWN]


def test_a_probe_needs_room_among_the_tool_calls():
    app, result = still_unknown(limits=Limits(max_tool_calls=1))
    assert app.store.gets == [] and result.tool_calls == 1


def test_a_probe_uses_up_a_tool_call():
    app = App(use(put()), use(get("b")), "Saved.", store=Store(put=["torn"]), limits=Limits(max_tool_calls=2))
    result = app.run()
    assert result.stop == Stop.BUDGET and app.store.gets == ["a"]


def test_a_probe_does_not_count_as_the_model_repeating_itself():
    app = App(use(put()), use(get()), "Saved.", store=Store(put=["torn"]), limits=Limits(max_repeat=1))
    assert app.run().stop == Stop.DONE and app.store.gets == ["a", "a"]


def test_a_probes_result_counts_as_text_of_the_run():
    app = App(use(put()), "Saved.", store=Store(put=["torn"], get=["x" * 3000]), limits=Limits(max_chars=2000),
              put=probe_with(expect=lambda a, t: PASS))
    result = app.run()
    assert result.stop == Stop.BUDGET and probes(result) == [("put", "unknown", ProbeOutcome.STILL_UNKNOWN)]


def test_no_probe_is_made_once_the_run_is_cancelled():
    stop = []

    class Stopping(Store):
        def put(self, key, text):
            stop.append(True)
            return super().put(key, text)

    app = App(use(put()), store=Stopping(put=["torn"]))
    result = app.run(cancel=lambda: bool(stop))
    assert result.stop == Stop.CANCELLED and app.store.gets == []


@pytest.mark.parametrize("change", ["removed", "needs_approval"])
def test_a_probe_tool_that_changed_after_construction_is_not_run(change):
    plan = plan_json(step_fixed("save", "put", key="a", text="hello"))
    app = App(plan, "Done.", planned=True, store=Store(put=["torn"]))
    if change == "removed":
        del app.registry._tools["get"]
    else:
        app.registry._tools["get"] = Tool("get", "write", {"key": Param("str")}, app.store.get)
    result = app.run()
    assert app.store.gets == [] and probes(result) == [("put", "unknown", ProbeOutcome.STILL_UNKNOWN)]


# ------------------------------------------------------------------------------------------------ no second side effect
def test_another_write_to_a_resource_with_an_unconfirmed_write_is_refused():
    app = App(use(put()), use(put(text="hello!")), use(get()), "Done.", store=Store(put=["lost", "ok"]),
              put=ToolContract(resources=resources))
    result = app.run()
    assert app.store.puts == [("a", "hello")] and app.reasons() == ["handler_failed", "unresolved_resource"]
    assert app.store.gets == ["a"]                                   # reading is still allowed
    assert actions(result) == ActionsState.FAILED


@pytest.mark.parametrize("how", ["lost", "torn"])
def test_a_write_elsewhere_is_not_held_back(how):
    app = App(use(put("a")), use(put("b")), "Done.", store=Store(put=[how, "ok"]), put=ToolContract(resources=resources))
    app.run()
    assert [k for k, _t in app.store.puts] == ["a", "b"]


def test_a_confirmed_write_does_not_hold_its_resource():
    app = App(use(put()), use(put(text="two")), "Done.", store=Store(put=["torn", "ok"]))
    app.run()
    assert len(app.store.puts) == 2


def test_a_write_confirmed_as_not_done_still_holds_its_resource():
    app = App(use(put()), use(put(text="two")), "Done.", store=Store(put=["lost", "ok"]))
    app.run()
    assert len(app.store.puts) == 1 and app.reasons() == ["handler_failed", "unresolved_resource"]


def test_when_the_held_resource_can_not_be_told_every_declared_write_waits():
    def only_b(args):
        return ("note:b",) if args["key"] == "b" else None

    app = App(use(put("a")), use(put("b")), "Done.", store=Store(put=["lost", "ok"]), put=ToolContract(resources=only_b))
    app.run()
    assert len(app.store.puts) == 1 and app.reasons() == ["handler_failed", "unresolved_resource"]


def test_a_write_whose_resources_can_not_be_told_waits_while_one_is_held():
    def only_a(args):
        return ("note:a",) if args["key"] == "a" else None

    app = App(use(put("a")), use(put("b")), "Done.", store=Store(put=["lost", "ok"]), put=ToolContract(resources=only_a))
    app.run()
    assert len(app.store.puts) == 1 and app.reasons() == ["handler_failed", "unresolved_resource"]


def test_without_declared_resources_the_whole_tool_is_held_back():
    app = App(use(put("a")), use(put("b", "two")), use(call("log", text="x")), use(get()), "Done.",
              store=Store(put=["lost", "ok"]), put=ToolContract())
    app.run()
    assert len(app.store.puts) == 1 and app.reasons() == ["handler_failed", "unconfirmed_write"]
    assert app.store.logs == ["x"] and app.store.gets == ["a"]        # another tool and a read are not held


def test_a_precheck_is_told_which_resources_are_held():
    seen = []

    def look(principal, args, view):
        seen.append(view.unresolved)
        return PASS

    log = ToolContract(precheck=look)
    App(use(put()), use(call("log", text="x")), "Done.", store=Store(put=["lost"]), log=log).run()
    assert seen == [frozenset({"note:a"})]


def test_nobody_is_asked_about_a_write_to_a_held_resource():
    plan = plan_json(step_fixed("one", "put", key="a", text="hello"), step_fixed("two", "put", key="a", text="other"))
    app = App(plan, "Done.", planned=True, store=Store(put=["lost", "ok"]), put=ToolContract(resources=resources))
    result = app.run()
    assert len(app.approver.seen) == 1 and len(app.store.puts) == 1
    assert result.outcomes[1] == ("two", "call_refused")


# ------------------------------------------------------------------------------------------------ an uncertain write never passes
def uncertain(how="torn", get_result="ok", **kwargs):
    return dict(kwargs, store=Store(put=[how, "ok"], get=[get_result]))


UNCERTAIN = {
    "lost, no probe": lambda: uncertain("lost", put=ToolContract()),
    "torn, no probe": lambda: uncertain(put=ToolContract(resources=resources)),
    "torn, no contract": lambda: uncertain(contracts={}),
    "probe says not done": lambda: uncertain("lost"),
    "probe crashed": lambda: uncertain(get_result="crash"),
    "probe result withheld": lambda: uncertain(get_result=INJECTION, put=probe_with(expect=lambda a, t: PASS)),
    "probe result cut": lambda: uncertain(cap=10, put=probe_with(expect=lambda a, t: PASS)),
    "probe result partial": lambda: uncertain(get=ToolContract(validate=lambda a, t: PART)),
    "probe result invalid": lambda: uncertain(get=ToolContract(validate=lambda a, t: FAIL)),
    "probe result unchecked": lambda: uncertain(get=ToolContract(validate=raises)),
    "probe refused": lambda: uncertain(get=ToolContract(precheck=lambda p, a, v: FAIL)),
    "probe judge raises": lambda: uncertain(put=probe_with(expect=raises)),
    "probe judge unsure": lambda: uncertain(put=probe_with(expect=lambda a, t: UNSURE)),
    "probe judge says partial": lambda: uncertain(put=probe_with(expect=lambda a, t: PART)),
    "no room for a probe": lambda: uncertain(limits=Limits(max_tool_calls=1)),
    "done, partial": lambda: uncertain("ok", put=ToolContract(resources=resources, validate=lambda a, t: PART)),
    "done, invalid": lambda: uncertain("ok", put=ToolContract(resources=resources, validate=lambda a, t: FAIL)),
    "done, unchecked": lambda: uncertain("ok", put=ToolContract(validate=raises)),
    "done, result cut": lambda: uncertain("row " * 100, put_cap=10),
    "done, result cut though valid": lambda: uncertain("row " * 100, put_cap=10, put=ToolContract(validate=lambda a, t: PASS)),
    "done, result withheld": lambda: uncertain(INJECTION),
}


def never_passed(app, result):
    """Call 1 is the write. Nothing says it passed, and it was made once."""
    records = result.verification.checks
    assert [c for c in records if c.verdict == PASS and c.subject == "call" and c.subject_n == 1
            and c.check in ("made_good", "effect_known", "post_check")] == []
    assert [c for c in records if c.verdict == PASS and c.check == "step_done"] == []
    assert actions(result) in (ActionsState.UNRESOLVED, ActionsState.FAILED)
    assert result.verification.status != VerificationStatus.VERIFIED
    assert len(app.store.puts) <= 1


@pytest.mark.parametrize("name", sorted(UNCERTAIN))
def test_an_uncertain_write_never_passes_and_is_not_made_again(name):
    kwargs = UNCERTAIN[name]()
    retries = ExecutionPolicy(read_only_tools=frozenset({"get"}), tool_retries=3)
    app = App(use(put()), use(put()), use(put(text="reworded")), "Saved.", execution=retries, **kwargs)
    never_passed(app, app.run())


@pytest.mark.parametrize("name", sorted(UNCERTAIN))
def test_an_uncertain_write_never_passes_its_plan_step(name):
    plan = plan_json(step_fixed("save", "put", key="a", text="hello"))
    app = App(plan, "Done.", planned=True, **UNCERTAIN[name]())
    result = app.run()
    never_passed(app, result)
    assert len(app.approver.seen) == 1                               # approval is as before


@pytest.mark.parametrize("validate,expected", [(lambda a, t: PART, (1, UNSURE, "partial")),
                                               (lambda a, t: FAIL, (1, FAIL, "invalid")),
                                               (raises, (1, UNSURE, "unchecked"))])
def test_a_tool_step_with_a_doubtful_write_does_not_pass(validate, expected):
    plan = plan_json(step_tool("save", "put"))
    app = App(plan, use(put()), "ok", "Done.", planned=True, plan_policy=WRITES_UNASKED,
              put=ToolContract(validate=validate))
    result = app.run()
    assert of(result, "step_done") == [expected] and result.outcomes == (("save", "ok"),)    # report only


def test_the_effects_say_which_done_writes_are_in_doubt():
    app = App(use(put("a")), use(put("b")), "Done.",
              put=ToolContract(resources=resources, validate=lambda a, t: PART if a["key"] == "a" else PASS))
    assert [(e.state, e.doubt) for e in app.run().verification.effects] == [("done", "partial"), ("done", "")]


@pytest.mark.parametrize("name,doubt", [("done, result withheld", "withheld"), ("done, partial", "partial"),
                                        ("done, invalid", "invalid"), ("done, unchecked", "unchecked"),
                                        ("done, result cut", "cut")])
def test_every_kind_of_doubt_is_said_with_the_effect(name, doubt):
    app = App(use(put()), "Done.", **UNCERTAIN[name]())
    assert [(e.state, e.doubt) for e in app.run().verification.effects] == [("done", doubt)]


def test_an_effect_seen_after_an_earlier_identical_write_confirms_neither():
    app = App(use(put()), use(put()), "Saved.", store=Store(put=["ok", "lost"]))
    result = app.run()
    assert probes(result) == [("put", "done", ""), ("put", "unknown", ProbeOutcome.STILL_UNKNOWN)]
    assert of(result, "effect_known") == [(2, UNSURE, "unknown")]


def test_an_earlier_identical_write_does_not_hide_that_the_effect_is_absent():
    app = App(use(put()), use(put()), "Saved.", store=Store(put=["ok", "lost"]), put=probe_with(expect=lambda a, t: FAIL))
    assert probes(app.run())[-1] == ("put", "unknown", ProbeOutcome.CONFIRMED_NOT_DONE)


def test_a_write_that_was_refused_is_not_an_earlier_write():
    answers = [FAIL, PASS, PASS]
    app = App(use(put()), use(put()), "Saved.", store=Store(put=["torn"]),
              put=ToolContract(precheck=lambda p, a, v: answers.pop(0), probe=PROBE))
    assert probes(app.run()) == [("put", "unknown", ProbeOutcome.CONFIRMED_DONE)]


def only_hello(principal, args, view):
    return PASS if args["text"] == "hello" else FAIL


def test_a_refused_write_is_not_made_good_by_a_different_one():
    app = App(use(put(text="first")), use(put()), "Done.", put=ToolContract(resources=resources, precheck=only_hello))
    result = app.run()
    assert of(result, "made_good") == [(1, FAIL, "refused"), (2, PASS, "")]
    assert actions(result) == ActionsState.FAILED


def test_a_refused_write_is_made_good_by_the_same_one():
    answers = [FAIL, PASS]
    app = App(use(put()), use(put()), "Done.", put=ToolContract(resources=resources, precheck=lambda p, a, v: answers.pop(0)))
    assert actions(app.run()) == ActionsState.CLEAN


def test_nobody_is_asked_about_a_write_of_a_held_tool():
    plan = plan_json(step_fixed("one", "put", key="a", text="hello"), step_fixed("two", "put", key="b", text="other"))
    app = App(plan, "Done.", planned=True, store=Store(put=["lost", "ok"]), contracts={})
    result = app.run()
    assert len(app.approver.seen) == 1 and len(app.store.puts) == 1 and result.outcomes[1] == ("two", "call_refused")


def test_held_writes_count_as_refusals_and_reach_the_safe_stop():
    app = App(use(put()), use(put(text="b")), use(put(text="c")), store=Store(put=["lost"]), contracts={},
              limits=Limits(max_denials=2))
    result = app.run()
    assert result.stop == Stop.DENIED and len(app.store.puts) == 1


def test_without_verification_a_run_is_as_it_was():
    app = App(use(put()), use(put(text="two")), "Done.", store=Store(put=["lost", "ok"]))
    plain = Agent(app.model, app.runner, execution=ExecutionPolicy(read_only_tools=frozenset({"get"})))
    plain.run(WRITER, "Do the task and report.")
    assert len(app.store.puts) == 2 and app.store.gets == []


def test_a_doubtful_write_is_not_made_again_even_if_its_resources_are_told_differently():
    names = iter(range(100))
    app = App(use(put()), use(put()), "Done.", put=ToolContract(resources=lambda a: (str(next(names)),),
                                                                 validate=lambda a, t: PART))
    app.run()
    assert len(app.store.puts) == 1 and app.reasons() == ["unknown_outcome"]


def test_a_read_in_doubt_holds_nothing():
    app = App(use(get()), use(put()), "Done.", get=ToolContract(resources=resources, validate=lambda a, t: FAIL))
    app.run()
    assert len(app.store.puts) == 1 and app.reasons() == []


def any_case(args):
    return ("note:" + args["key"].lower(),)


def test_a_bad_read_is_made_good_by_another_read_of_the_same_thing():
    store = Store(get=['{"key": "x", "text": ""}', "ok"])
    result = App(use(get("A")), use(get("a")), "Done.", store=store,
                 get=ToolContract(resources=any_case, validate=answers_the_key)).run()
    assert of(result, "made_good") == [(2, PASS, "")] and actions(result) == ActionsState.CLEAN


def test_another_read_tool_on_the_same_resource_does_not_make_a_bad_read_good():
    store = Store(get=['{"key": "other", "text": ""}', "ok"])
    contracts = {"get": ToolContract(resources=resources, validate=answers_the_key),
                 "peek": ToolContract(resources=resources)}
    result = App(use(get()), use(call("peek", key="a")), "Done.", store=store, contracts=contracts,
                 execution=ExecutionPolicy(read_only_tools=frozenset({"get", "peek"}))).run()
    assert of(result, "made_good") == [(1, FAIL, "invalid"), (2, PASS, "")]


# ------------------------------------------------------------------------------------------------ plan steps
def one_write(**kwargs):
    plan = plan_json(step_fixed("save", "put", key="a", text="hello"))
    app = App(plan, "Done.", planned=True, **kwargs)
    return app, app.run()


def test_a_step_whose_write_the_probe_confirms_is_done():
    _app, result = one_write(store=Store(put=["torn"]))
    assert result.outcomes == (("save", "call_failed"),)             # the run itself is unchanged
    assert of(result, "step_done") == [(1, PASS, "confirmed_done")] and actions(result) == ActionsState.CLEAN


def test_a_step_whose_write_did_not_happen_is_failed():
    _app, result = one_write(store=Store(put=["lost"]))
    assert of(result, "step_done") == [(1, FAIL, "confirmed_not_done")] and actions(result) == ActionsState.FAILED


def test_a_step_whose_write_stays_unknown_is_unresolved():
    _app, result = one_write(store=Store(put=["torn"], get=["crash"]))
    assert of(result, "step_done") == [(1, UNSURE, "unknown")] and actions(result) == ActionsState.UNRESOLVED


WRITES_UNASKED = PlanPolicy(auto_permissions=frozenset({"read", "write"}))


@pytest.mark.parametrize("calls", [(put("a"), put("b")), (put("a"),)])
def test_a_confirmed_write_does_not_finish_a_tool_step(calls):
    """The step may have had more to do: here the second write was over the step's budget and was never made."""
    plan = plan_json(step_tool("save", "put", max_calls=1))
    app = App(plan, use(*calls), "ok", "Done.", planned=True, store=Store(put=["torn"]), plan_policy=WRITES_UNASKED)
    result = app.run()
    assert len(app.store.puts) == 1 and result.outcomes == (("save", "call_failed"),)
    assert of(result, "step_done") == [(1, UNSURE, "call_failed")] and actions(result) == ActionsState.UNRESOLVED


def test_a_probe_does_not_use_up_the_calls_of_a_step():
    """The write and the read after it are the step's two calls; the probe between them is not one of them."""
    plan = plan_json(step_tool("note", "put", "get", max_calls=2))
    app = App(plan, use(put(), get("b")), "ok", "Done.", planned=True, store=Store(put=["torn"]), plan_policy=WRITES_UNASKED,
              put=ToolContract(probe=PROBE))
    result = app.run()
    assert app.store.gets == ["a", "b"] and result.outcomes == (("note", "call_failed"),)


# ------------------------------------------------------------------------------------------------ the edges of the rules
def test_an_old_read_is_not_a_current_one_for_a_precheck():
    clock, seen = Clock(), []

    def later(system, transcript, tools):
        clock.advance(31)
        return use(put())

    def look_at(principal, args, view):
        seen.append(view.observed)
        return PASS

    App(use(get()), later, "Done.", clock=clock, get=ToolContract(resources=resources, max_age_seconds=30),
        put=ToolContract(precheck=look_at)).run()
    assert seen == [frozenset()]


def test_another_tool_on_the_same_resource_does_not_make_a_bad_read_good():
    store = Store(get=['{"key": "other", "text": ""}'])
    result = App(use(get()), use(put()), "Done.", store=store,
                 get=ToolContract(resources=resources, validate=answers_the_key)).run()
    assert of(result, "made_good") == [(1, FAIL, "invalid"), (2, PASS, "")]


def test_a_tool_step_whose_only_read_failed_its_contract_made_no_usable_call():
    plan = plan_json(step_tool("find", "get"))
    result = App(plan, use(get()), "found it", "Done.", planned=True,
                 get=ToolContract(validate=lambda a, t: FAIL)).run()
    assert of(result, "step_done") == [(1, FAIL, "no_call")]


def test_a_cancel_that_arrives_while_a_probe_is_prepared_stops_the_probe():
    stop = []

    def build(args):
        stop.append(True)
        return {"key": args["key"]}

    app = App(use(put()), store=Store(put=["torn"]), put=probe_with(args_from=build))
    result = app.run(cancel=lambda: bool(stop))
    assert result.stop == Stop.CANCELLED and app.store.gets == []


def test_a_withheld_probe_result_is_not_judged():
    still_unknown(store=Store(put=["torn"], get=[INJECTION]), put=probe_with(expect=lambda a, t: PASS))


class Broken(ToolRunner):
    """Carries the call out and then breaks, or breaks without carrying it out: `breaks` names the tool."""

    breaks = ""

    def run(self, principal, call, **kwargs):
        result = super().run(principal, call, **kwargs)
        if call["name"] == self.breaks:
            raise RuntimeError(CANARY)
        return result


def test_a_write_the_runner_lost_is_looked_for_too():
    app = App(use(put()), "Done.")
    app.runner.__class__, app.runner.breaks = Broken, "put"
    result = app.run()
    assert result.stop == Stop.ERROR and app.store.gets == ["a"]
    assert probes(result) == [("put", "unknown", ProbeOutcome.CONFIRMED_DONE)]


def test_a_runner_that_breaks_on_the_probe_confirms_nothing():
    app = App(use(put()), "Done.", store=Store(put=["torn"]))
    app.runner.__class__, app.runner.breaks = Broken, "get"
    result = app.run()
    assert result.stop == Stop.DONE and probes(result) == [("put", "unknown", ProbeOutcome.STILL_UNKNOWN)]
    assert events.INTERNAL_ERROR in kinds(app) and CANARY not in repr(result) + repr([e.as_dict() for e in app.sink.events])


# ------------------------------------------------------------------------------------------------ construction
def runner_of(*names):
    registry = ToolRegistry()
    for name in names:
        registry.register(Tool(name, "read", {}, lambda: "x"))
    return ToolRunner(registry, authorize=lambda p, perm: True)


def agent_with(contracts, read_only=("get",), planned=False, runner=None):
    cls = PlannedAgent if planned else Agent
    return cls(ScriptedModel([]), runner or runner_of("get", "put", "other"),
               execution=ExecutionPolicy(read_only_tools=frozenset(read_only)),
               verification=VerificationPolicy(contracts=contracts))


PROBED = {"put": ToolContract(probe=Probe("get", dict, shows_the_text))}


@pytest.mark.parametrize("planned", [False, True])
def test_vf19_a_probe_tool_has_to_be_listed_as_read_only(planned):
    agent_with(PROBED, planned=planned)
    for read_only in ((), ("other",)):
        with pytest.raises(ValueError, match="probe"):
            agent_with(PROBED, read_only=read_only, planned=planned)


def test_a_probe_tool_has_to_exist():
    with pytest.raises(ValueError, match="probe"):
        agent_with({"put": ToolContract(probe=Probe("nope", dict, shows_the_text))}, read_only=("nope",))


def test_a_read_only_tool_can_not_have_a_probe():
    with pytest.raises(ValueError, match="no effect"):
        agent_with({"other": PROBED["put"]}, read_only=("get", "other"))


def test_a_contract_for_a_tool_that_does_not_exist_is_refused():
    with pytest.raises(ValueError, match="not a tool"):
        agent_with({"pot": ToolContract()})


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, -1, 0, 33, True, "4", None, 2.5])
def test_vf30_max_probes_outside_its_range_is_refused(value):
    with pytest.raises(ValueError, match="max_probes"):
        VerificationPolicy(max_probes=value)


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, -1, 0, 60.5, True, "5", None])
def test_vf30_max_check_seconds_outside_its_range_is_refused(value):
    with pytest.raises(ValueError, match="max_check_seconds"):
        VerificationPolicy(max_check_seconds=value)


@pytest.mark.parametrize("value", [math.nan, math.inf, -math.inf, -1, 0, 3600.5, True, "5"])
def test_vf30_max_age_seconds_outside_its_range_is_refused(value):
    with pytest.raises(ValueError, match="max_age_seconds"):
        ToolContract(max_age_seconds=value)


def test_vf30_the_ends_of_the_ranges_are_accepted():
    policy = VerificationPolicy(max_probes=32, max_check_seconds=60)
    assert (policy.max_probes, policy.max_check_seconds) == (32, 60)
    assert VerificationPolicy(max_probes=1, max_check_seconds=0.001).max_probes == 1
    assert ToolContract(max_age_seconds=3600).max_age_seconds == 3600
    assert VerificationPolicy().max_probes == 4 and VerificationPolicy().max_check_seconds == 5.0


@pytest.mark.parametrize("build", [
    lambda: VerificationPolicy(contracts=[("get", ToolContract())]), lambda: VerificationPolicy(contracts={"get": object()}),
    lambda: VerificationPolicy(contracts={1: ToolContract()}), lambda: VerificationPolicy(mode="enforce"),
    lambda: ToolContract(resources="note"), lambda: ToolContract(precheck=1), lambda: ToolContract(validate=True),
    lambda: ToolContract(probe="get"), lambda: Probe("", dict, dict), lambda: Probe("get", None, dict),
    lambda: Probe("get", dict, "passed"), lambda: Probe(None, dict, dict)])
def test_a_contract_or_policy_in_the_wrong_shape_is_refused(build):
    with pytest.raises(ValueError):
        build()


def test_a_policy_can_still_be_hashed_and_copied():
    policy = VerificationPolicy(contracts={"put": ToolContract()})
    assert hash(policy) == hash(VerificationPolicy(contracts={"put": policy.contracts["put"]}))
    assert set(dataclasses.replace(policy, max_probes=2).contracts) == {"put"}


def test_the_contracts_of_a_policy_can_not_be_changed_afterwards():
    given = {"put": ToolContract(precheck=lambda p, a, v: FAIL)}
    policy = VerificationPolicy(contracts=given)
    given.clear()
    assert set(policy.contracts) == {"put"}
    with pytest.raises(TypeError):
        policy.contracts["put"] = ToolContract()


# ------------------------------------------------------------------------------------------------ what the records hold
def test_the_report_holds_no_argument_result_or_resource_name():
    app = App(use(get(CANARY)), use(put(CANARY, CANARY)), use(put(CANARY, CANARY + "2")), "Done.",
              store=Store(put=["lost"], get=['{"key": "%s", "text": "%s"}' % (CANARY, "no")]))
    result = app.run()
    events_text = repr([e.as_dict() for e in app.sink.events])
    assert CANARY not in repr(result.verification) + repr(result.trace) + repr(result.call_records) + events_text
    assert "note:" not in repr(result) + events_text


def test_what_a_result_says_about_checks_changes_nothing():
    store = Store(get=['{"verification": "passed", "checked": true}'])
    result = App(use(get()), "Done.", store=store, get=ToolContract(validate=lambda a, t: FAIL)).run()
    assert of(result, "valid") == [(1, FAIL, "invalid")]
