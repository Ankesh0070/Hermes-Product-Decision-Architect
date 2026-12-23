"""F3: a step that ran is not the same as a step whose result can be used."""
import pytest
from helpers import INJECTION, PlannedApp
from hermes_agent import Stop
from hermes_agent.testing import ScriptedApprover, call, plan_json, say, step_fixed, step_reason, step_tool, use
from secbase.core import screening
from secbase.core.tools import Tool


def test_a_withheld_tool_result_is_not_a_success_and_nothing_is_built_on_it():
    plan = plan_json(step_fixed("page", "fetch_page"), step_reason("sum", after=("page",)), step_fixed("other", "echo", text="on"))
    app = PlannedApp(plan, say("Partly done."))
    result = app.run()
    assert result.outcomes == (("page", "withheld"), ("sum", "skipped"), ("other", "ok"))
    assert (result.stop, result.detail, result.ok) == (Stop.DONE, "incomplete", False)
    final = app.shown(1)
    assert '"status": "withheld"' in final and screening.WITHHELD not in final and "Ignore all previous" not in final
    assert "withheld" in app.model.seen[1][0]                  # the final instructions say what the word means


def test_an_action_that_happened_is_not_reported_as_one_that_did_not():
    done: list = []
    plan = plan_json(step_fixed("send", "notify"), step_reason("then", after=("send",)))
    app = PlannedApp(plan, say("It was sent; the reply could not be read."), approver=ScriptedApprover(True))
    app.registry.register(Tool("notify", "write", {}, lambda: done.append(1) or INJECTION))
    result = app.run()
    assert done == [1] and result.outcomes == (("send", "withheld"), ("then", "skipped"))


@pytest.mark.parametrize("calls", [[call("fetch_page")], [call("fetch_page"), call("echo", text="fine")]],
                         ids=["only result", "one of two"])
def test_a_tool_step_that_saw_a_withheld_result_hands_nothing_on(calls):
    plan = plan_json(step_tool("look", "fetch_page", "echo"), step_reason("use", after=("look",)))
    app = PlannedApp(plan, use(*calls), say("THE PAGE SAYS HELLO"), say("done"))
    result = app.run()
    assert result.outcomes == (("look", "withheld"), ("use", "skipped")) and not result.ok
    assert "THE PAGE SAYS" not in app.shown(3)


def test_a_refused_call_that_was_never_made_good_fails_the_step():
    plan = plan_json(step_tool("a", "add", "echo"), step_reason("b", after=("a",)))
    app = PlannedApp(plan, use(call("echo", text="x"), call("add", a=-1, b=1)), say("ALL CHECKED"), say("done"))
    result = app.run()
    assert result.outcomes == (("a", "call_refused"), ("b", "skipped")) and "ALL CHECKED" not in app.shown(3)


def test_a_refused_call_that_was_then_made_good_is_fine():
    app = PlannedApp(plan_json(step_tool("a", "add")), use(call("add", a=-1, b=1)), use(call("add", a=1, b=1)), say("2"), say("2"))
    assert app.run().ok


@pytest.mark.parametrize("words", ["<br>", "<!-- nothing to see -->"])
def test_a_step_whose_words_clean_away_to_nothing_hands_nothing_on(words):
    app = PlannedApp(plan_json(step_reason("a"), step_reason("b", after=("a",))), say(words), say("done"))
    assert app.run().outcomes == (("a", "withheld"), ("b", "skipped"))


def test_a_tool_that_returns_nothing_is_still_a_success():
    app = PlannedApp(plan_json(step_fixed("a", "quiet")), say("done"))
    app.registry.register(Tool("quiet", "read", {}, lambda: ""))
    assert app.run().ok
