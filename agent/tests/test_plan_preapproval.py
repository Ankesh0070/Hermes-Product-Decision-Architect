"""F2: arguments that fail a tool's declared rules are never put in front of a person."""
import dataclasses

import pytest
from helpers import PlannedApp
from hermes_agent import Stop
from hermes_agent.plan import arguments_fit
from hermes_agent.testing import ScriptedApprover, plan_json, say, step_fixed
from secbase.core.tools import Param, Tool, ToolDenied

GOOD = {"amount": 5, "currency": "inr", "ref": "INV-7", "target": "out/report.txt", "link": "https://pay.example.com/x"}
BAD = {
    "amount is a string": {"amount": "5"},
    "amount is a boolean": {"amount": True},
    "amount is a fraction": {"amount": 1.5},
    "amount below the minimum": {"amount": 0},
    "amount above the maximum": {"amount": 101},
    "currency not one of the choices": {"currency": "btc"},
    "currency of another type": {"currency": 1},
    "ref does not match the pattern": {"ref": "x"},
    "ref too long": {"ref": "INV-" + "1" * 30},
    "ref with a null byte": {"ref": "INV-1\x00"},
    "path leaves the root": {"target": "../secrets.txt"},
    "path is absolute": {"target": "/etc/passwd"},
    "url host not allowed": {"link": "https://evil.example.net/x"},
    "url scheme not allowed": {"link": "http://pay.example.com/x"},
}


def pay_tool(root: str, ran: list, **changed) -> Tool:
    params = {"amount": Param("int", minimum=1, maximum=100), "currency": Param("enum", choices=("inr", "usd")),
              "ref": Param("str", max_len=20, pattern=r"INV-\d+"), "target": Param("path", root=root),
              "link": Param("url", hosts=("pay.example.com",))}
    params.update(changed)
    return Tool("pay", "write", params, lambda **kw: ran.append(kw) or "paid", per_minute=0)


def app_with_pay(tmp_path, plan, *turns, approver, **changed):
    app = PlannedApp(plan, *turns, approver=approver)
    ran: list = []
    app.registry.register(pay_tool(str(tmp_path), ran, **changed))
    return app, ran


@pytest.mark.parametrize("wrong", BAD.values(), ids=BAD.keys())
def test_invalid_arguments_are_never_shown_to_the_approver(tmp_path, wrong):
    plan = plan_json(step_fixed("a", "pay", **{**GOOD, **wrong}))
    approver = ScriptedApprover(True)
    app, ran = app_with_pay(tmp_path, plan, say(plan), say(plan), approver=approver)
    result = app.run()
    assert (result.stop, result.detail) == (Stop.PLAN_REJECTED, "bad_call")
    assert approver.seen == [] and ran == [] and "APPROVAL_REQUESTED" not in app.event_types()


def test_valid_arguments_are_asked_once_and_run(tmp_path):
    approver = ScriptedApprover(True)
    app, ran = app_with_pay(tmp_path, plan_json(step_fixed("a", "pay", **GOOD)), say("done"), approver=approver)
    assert app.run().ok and len(approver.seen) == 1
    assert ran[0]["amount"] == 5 and ran[0]["ref"] == "INV-7" and ran[0]["target"] == (tmp_path / "out" / "report.txt").resolve()


def test_an_invalid_plan_is_retried_and_the_corrected_one_is_asked_about(tmp_path):
    bad = plan_json(step_fixed("a", "pay", **{**GOOD, "amount": 500}))
    approver = ScriptedApprover(True)
    app, ran = app_with_pay(tmp_path, bad, say(plan_json(step_fixed("a", "pay", **GOOD))), say("done"), approver=approver)
    assert app.run().ok and len(approver.seen) == 1 and len(ran) == 1


def test_a_rule_that_is_itself_broken_refuses_the_plan_instead_of_crashing(tmp_path):
    plan = plan_json(step_fixed("a", "pay", **GOOD))
    approver = ScriptedApprover(True)
    app, ran = app_with_pay(tmp_path, plan, say(plan), say(plan), approver=approver, ref=Param("str", pattern="("))
    assert app.run().detail == "bad_call" and approver.seen == [] and ran == []


def test_the_rules_are_checked_again_just_before_the_question_is_asked(tmp_path):
    ran: list = []
    approver = ScriptedApprover(True)
    plan = plan_json(step_fixed("first", "tighten"), step_fixed("then", "pay", after=("first",), **GOOD))
    app = PlannedApp(plan, say("done"), approver=approver)

    def tighten():                                              # the rules change after the plan was accepted
        app.registry._tools["pay"] = pay_tool(str(tmp_path), ran, amount=Param("int", minimum=1, maximum=2))
        return "tightened"

    app.registry.register(pay_tool(str(tmp_path), ran))
    app.registry.register(Tool("tighten", "read", {}, tighten))
    result = app.run()
    assert result.outcomes == (("first", "ok"), ("then", "call_refused")) and not result.ok
    assert approver.seen == [] and ran == [] and result.tool_calls == 2
    assert [e.detail["reason"] for e in app.sink.of_type("TOOL_DENIED")] == ["bad_arguments"]


def test_the_runner_still_checks_when_the_call_is_made(tmp_path):
    ran: list = []
    app = None

    def approver(principal, request):
        # changed in place: the tool is the same object, so the approval stands and it is the runner that has to say no
        app.registry.get("pay").params["amount"] = Param("int", minimum=1, maximum=2)
        return True

    app = PlannedApp(plan_json(step_fixed("a", "pay", **GOOD)), say("done"), approver=approver)
    app.registry.register(pay_tool(str(tmp_path), ran))
    assert app.run().outcomes == (("a", "call_refused"),) and ran == []


@pytest.mark.parametrize("wrong", [{}, *BAD.values(), {"extra": 1}], ids=["valid", *BAD.keys(), "unknown argument"])
def test_the_early_check_agrees_with_the_runner(tmp_path, wrong):
    ran: list = []
    app = PlannedApp(plan_json(step_fixed("a", "echo", text="x")))
    tool = app.registry.register(pay_tool(str(tmp_path), ran))
    for arguments in ({**GOOD, **wrong}, {k: v for k, v in {**GOOD, **wrong}.items() if k != "amount"}):
        try:
            app.agent.runner.run(dataclasses.make_dataclass("P", ["id", "permissions"])("p", {"write"}),
                                 {"name": "pay", "arguments": arguments})
            accepted = True
        except ToolDenied:
            accepted = False
        assert arguments_fit(tool, arguments) == accepted, arguments
