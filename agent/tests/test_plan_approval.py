"""A tool that needs approval runs only as the literal call in the plan, and only after the approver answered True."""
import pytest

from helpers import READER, WRITER, Clock, PlannedApp, Principal
from hermes_agent import Limits, PlanPolicy, Stop
from hermes_agent.testing import ScriptedApprover, plan_json, say, step_fixed, step_reason

SAVE = plan_json(step_fixed("save", "save_note", title="save it", text="hello"), goal="keep a note")


def run(approver, plan=SAVE, **kwargs):
    app = PlannedApp(plan, say("reported"), approver=approver, **kwargs)
    return app, app.run()


def test_with_no_approver_nothing_that_needs_one_runs():
    app, result = run(None)
    assert app.calls == [] and result.outcomes == (("save", "not_approved"),) and not result.ok
    assert app.event_types() == ["APPROVAL_REQUESTED", "APPROVAL_DENIED"]


@pytest.mark.parametrize("answer", [False, None, 0, 1, "yes", "True", [True], object(), RuntimeError("no")])
def test_only_the_value_true_is_approval(answer):
    app, result = run(ScriptedApprover(answer))
    assert app.calls == [] and result.outcomes == (("save", "not_approved"),)


def test_true_runs_exactly_the_shown_call():
    approver = ScriptedApprover(True)
    app, result = run(approver)
    assert result.ok and app.calls == [("save_note", "hello")]
    request = approver.seen[0]
    assert (request.tool, request.permission, dict(request.arguments)) == ("save_note", "write", {"text": "hello"})
    assert (request.step_id, request.step_number, request.title, request.goal) == ("save", 1, "save it", "keep a note")
    assert request.plan_hash == result.plan_hash


def test_the_approver_can_not_change_what_runs():
    def meddle(principal, request):
        request.arguments["text"] = "something else"
        return True

    app, result = run(meddle)
    assert app.calls == [] and result.outcomes == (("save", "not_approved"),)


def test_an_approval_given_to_one_plan_does_not_fit_another():
    first = run(ScriptedApprover(True))[1].plan_hash
    app, result = run(lambda p, r: r.plan_hash == first, plan=SAVE.replace("hello", "goodbye"))
    assert app.calls == [] and result.outcomes == (("save", "not_approved"),)


def test_every_step_is_asked_about_separately():
    plan = plan_json(step_fixed("one", "save_note", text="1"), step_fixed("two", "save_note", text="2"))
    approver = ScriptedApprover(True, False)
    app, result = run(approver, plan=plan)
    assert app.calls == [("save_note", "1")] and result.outcomes == (("one", "ok"), ("two", "not_approved"))
    assert [dict(r.arguments)["text"] for r in approver.seen] == ["1", "2"]


def test_a_skipped_step_is_never_put_to_the_approver():
    plan = plan_json(step_fixed("bad", "boom"), step_fixed("save", "save_note", after=("bad",), text="x"))
    approver = ScriptedApprover(True)
    run(approver, plan=plan)
    assert approver.seen == []


def test_a_read_tool_is_not_put_to_the_approver():
    approver = ScriptedApprover(False)
    app, result = run(approver, plan=plan_json(step_fixed("e", "echo", text="x")))
    assert result.ok and approver.seen == []


def test_the_policy_decides_which_permissions_run_unasked():
    approver = ScriptedApprover(False)
    app, result = run(approver, policy=PlanPolicy(auto_permissions={"read", "write"}))
    assert app.calls == [("save_note", "hello")] and approver.seen == []
    app, result = run(ScriptedApprover(False), plan=plan_json(step_fixed("e", "echo", text="x")), policy=PlanPolicy(auto_permissions=()))
    assert app.calls == [] and result.outcomes == (("e", "not_approved"),)


def test_one_string_is_not_a_set_of_permissions():
    with pytest.raises(ValueError):
        PlanPolicy(auto_permissions="read")


def test_approval_does_not_grant_a_permission_the_caller_does_not_have():
    app = PlannedApp(SAVE, say(SAVE), say(SAVE), approver=ScriptedApprover(True))
    result = app.run(principal=READER)
    assert (result.stop, result.detail) == (Stop.PLAN_REJECTED, "tool_not_authorised") and app.calls == []


def test_a_permission_revoked_after_planning_stops_the_step():
    granted = {"write"}

    def authorize(principal, permission):
        return permission == "read" or permission in granted

    approver = ScriptedApprover(True)
    plan = plan_json(step_reason("think"), step_fixed("save", "save_note", after=("think",), text="x"))
    app = PlannedApp(plan, lambda s, t, o: (granted.clear(), say("thought"))[1], say("reported"), approver=approver, authorize=authorize)
    result = app.run()
    assert result.outcomes == (("think", "ok"), ("save", "not_authorised")) and app.calls == [] and approver.seen == []


def test_a_permission_revoked_while_the_approver_decides_is_still_caught_by_the_runner():
    granted = {"write"}

    def approver(principal, request):
        granted.clear()
        return True

    app = PlannedApp(SAVE, say("reported"), approver=approver, authorize=lambda p, perm: perm == "read" or perm in granted)
    result = app.run()
    assert app.calls == [] and result.outcomes == (("save", "call_refused"),)


def test_an_authorisation_check_that_fails_is_a_refusal():
    state = {"broken": False}

    def authorize(principal, permission):
        if state["broken"]:
            raise RuntimeError("policy service down")
        return permission in principal.permissions

    plan = plan_json(step_reason("think"), step_fixed("save", "save_note", after=("think",), text="x"))
    app = PlannedApp(plan, lambda s, t, o: (state.update(broken=True), say("thought"))[1], say("reported"),
                     approver=ScriptedApprover(True), authorize=authorize)
    assert app.run().outcomes[1] == ("save", "not_authorised") and app.calls == []


def test_time_spent_deciding_counts_against_the_run():
    clock = Clock()

    def slow_yes(principal, request):
        clock.advance(200)
        return True

    app, result = run(slow_yes, clock=clock)
    assert (result.stop, result.detail) == (Stop.BUDGET, "seconds") and app.calls == []


def test_cancelling_while_the_approver_decides_stops_the_call():
    state = {"cancel": False}

    def approver(principal, request):
        state["cancel"] = True
        return True

    app = PlannedApp(SAVE, approver=approver)
    result = app.run(cancel=lambda: state["cancel"])
    assert result.stop == Stop.CANCELLED and app.calls == []


def test_nobody_is_asked_to_approve_a_call_the_budget_already_forbids():
    plan = plan_json(step_fixed("e", "echo", text="x"), step_fixed("save", "save_note", text="y"))
    approver = ScriptedApprover(True)
    app, result = run(approver, plan=plan, limits=Limits(max_tool_calls=1))
    assert approver.seen == [] and result.detail == "tool_calls"
