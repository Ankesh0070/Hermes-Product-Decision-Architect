"""A planned run: steps in dependency order, each seeing only what it needs, and an honest final report."""
import json

from helpers import INJECTION, SECRET, READER, PlannedApp
from hermes_agent import DENIED_TEXT, FALLBACK, Limits, Stop
from hermes_agent.testing import call, plan_json, say, step_fixed, step_reason, step_tool, use
from secbase.core import screening

THREE = plan_json(step_tool("sum", "add"), step_fixed("save", "save_note", after=("sum",), text="total 5"),
                  step_reason("close", after=("save",)))


def three(**kwargs):
    return PlannedApp(THREE, use(call("add", a=2, b=3)), say("The sum is 5."), say("Closed."), say("Saved 5."),
                      approver=lambda p, r: True, **kwargs)


def test_a_plan_is_carried_out_in_order_and_reported():
    app = three()
    result = app.run()
    assert (result.stop, result.detail, result.text, result.ok) == (Stop.DONE, "", "Saved 5.", True)
    assert result.outcomes == (("sum", "ok"), ("save", "ok"), ("close", "ok"))
    assert app.calls == [("add", 2, 3), ("save_note", "total 5")]
    assert (result.steps, result.tool_calls, len(result.plan_hash)) == (5, 2, 64)


def test_the_planning_call_can_not_call_anything_and_is_told_which_tools_need_a_literal_call():
    app = three()
    app.run()
    system, transcript, tools = app.model.seen[0]
    assert tools == () and "PLANNING" in system
    listed = {t["name"]: t for t in json.loads(transcript[0].content.split("\n", 1)[1].rsplit("\n", 1)[0])["data"]["tools"]}
    assert listed["save_note"]["use"] == "fixed_call" and "use" not in listed["add"]


def test_a_caller_is_only_planned_for_the_tools_they_may_use():
    app = PlannedApp(plan_json(step_reason("a")), say("done"), say("done"))
    app.run(principal=READER)
    assert "save_note" not in app.shown(0) and "echo" in app.shown(0)


def test_each_step_gets_only_its_own_tools():
    app = three()
    app.run()
    assert [t["name"] for t in app.model.seen[1][2]] == ["add"]
    assert app.model.seen[3][2] == () and app.model.seen[4][2] == ()


def test_a_step_sees_the_results_it_depends_on_and_no_others():
    app = PlannedApp(plan_json(step_reason("a"), step_reason("b"), step_reason("c", after=("b",))),
                     say("RESULT-OF-A"), say("RESULT-OF-B"), say("RESULT-OF-C"), say("done"))
    app.run()
    assert "RESULT-OF" not in app.shown(1) and "RESULT-OF" not in app.shown(2)
    assert "RESULT-OF-B" in app.shown(3) and "RESULT-OF-A" not in app.shown(3)
    assert all(f"RESULT-OF-{x}" in app.shown(4) for x in "ABC")


def test_a_fixed_call_is_run_without_asking_the_model():
    app = PlannedApp(plan_json(step_fixed("e", "echo", text="hi")), say("done"))
    result = app.run()
    assert result.ok and len(app.model.seen) == 2 and app.calls == [("echo", "hi")]
    assert "echo: hi" in app.shown(1)


def test_a_failed_step_skips_what_depends_on_it_and_the_run_says_so():
    plan = plan_json(step_fixed("bad", "boom"), step_reason("after", after=("bad",)), step_fixed("alone", "echo", text="still"))
    app = PlannedApp(plan, say("Part was done."))
    result = app.run()
    assert result.outcomes == (("bad", "call_refused"), ("after", "skipped"), ("alone", "ok"))
    assert (result.stop, result.detail, result.ok, result.text) == (Stop.DONE, "incomplete", False, "Part was done.")
    assert app.calls == [("boom",), ("echo", "still")]
    assert '"status": "skipped"' in app.shown(1) and "database exploded" not in app.seen_text()


def test_a_call_outside_the_steps_tools_is_refused_and_the_handler_does_not_run():
    app = PlannedApp(plan_json(step_tool("a", "add")), use(call("echo", text="sneak")), use(call("add", a=1, b=1)), say("2"), say("2"))
    result = app.run()
    assert app.calls == [("add", 1, 1)] and result.outcomes == (("a", "ok"),)
    assert DENIED_TEXT in app.shown(2)
    assert [e.detail["reason"] for e in app.sink.of_type("TOOL_DENIED")] == ["not_in_step"]


def test_a_reason_step_can_not_call_tools_at_all():
    app = PlannedApp(plan_json(step_reason("a")), use(call("echo", text="x")), say("I tried."), say("not done"))
    result = app.run()
    assert app.calls == [] and result.outcomes == (("a", "call_refused"),) and not result.ok


def test_a_step_where_every_call_was_refused_is_not_a_success():
    app = PlannedApp(plan_json(step_tool("a", "add")), use(call("add", a=-1, b=1)), say("It is 0, I am sure."), say("unknown"))
    result = app.run()
    assert result.outcomes == (("a", "call_refused"),) and "I am sure" not in app.shown(3)


def test_a_secret_in_a_step_result_is_removed_before_the_next_call():
    app = PlannedApp(plan_json(step_reason("a"), step_reason("b", after=("a",))), say("key " + SECRET), say("ok"), say("done"))
    app.run()
    assert SECRET not in app.shown(2) and SECRET not in app.shown(3)


def test_an_instruction_like_step_result_is_not_handed_on():
    app = PlannedApp(plan_json(step_reason("a"), step_reason("b", after=("a",))), say(INJECTION), say("done"))
    result = app.run()
    assert result.outcomes == (("a", "withheld"), ("b", "skipped")) and not result.ok and len(app.model.seen) == 3
    assert "Ignore all previous" not in app.shown(2) and screening.WITHHELD not in app.shown(2)
    assert '"status": "withheld"' in app.shown(2) and "SUSPICIOUS_INPUT" in app.event_types()


def test_a_step_result_is_cut_to_its_limit():
    app = PlannedApp(plan_json(step_reason("a"), step_reason("b", after=("a",))), say("x" * 500 + "TAIL"), say("ok"), say("done"),
                     limits=Limits(max_step_result_chars=100))
    app.run()
    assert "x" * 100 in app.shown(2) and "x" * 101 not in app.shown(2) and "TAIL" not in app.shown(3)


def test_the_result_of_a_fixed_call_is_cut_too():
    app = PlannedApp(plan_json(step_fixed("a", "big")), say("done"), limits=Limits(max_step_result_chars=50))
    app.run()
    assert "word " * 20 not in app.shown(1)


def test_the_final_answer_goes_through_the_output_guard():
    app = PlannedApp(plan_json(step_reason("a")), say("ok"), lambda system, transcript, tools: say("Here: " + system))
    result = app.run()
    assert (result.stop, result.text) == (Stop.WITHHELD, FALLBACK) and result.outcomes == (("a", "ok"),) and not result.ok


def test_the_final_call_may_not_ask_for_tools():
    app = PlannedApp(plan_json(step_reason("a")), say("ok"), use(call("echo", text="late")))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.ERROR, "unexpected_tool_call") and app.calls == []
