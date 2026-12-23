"""F4: text copied into a later call counts against max_chars, and the count is looked at before that call is made."""
from helpers import PlannedApp
from hermes_agent import Limits, Stop
from hermes_agent.testing import plan_json, say, step_fixed, step_reason
from secbase.core.tools import Tool

LONG = "w " * 2000                                              # 4000 characters, the most one step hands on


def test_a_dependency_result_is_counted_again_and_the_call_is_not_made():
    plan = plan_json(step_reason("a"), step_reason("b", after=("a",)))
    app = PlannedApp(plan, say(LONG), say("never"), limits=Limits(max_chars=7_000))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "chars") and len(app.model.seen) == 2
    assert result.outcomes == (("a", "ok"), ("b", "stopped"))


def test_the_results_sent_to_the_final_call_are_counted_before_it():
    app = PlannedApp(plan_json(step_reason("a")), say(LONG), say("never"), limits=Limits(max_chars=7_000))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "chars") and len(app.model.seen) == 2
    assert result.outcomes == (("a", "ok"),)


def test_every_copy_of_one_result_counts():
    plan = plan_json(step_reason("a"), *[step_reason(x, after=("a",)) for x in "bcd"])
    app = PlannedApp(plan, say(LONG), *[say("ok")] * 4, limits=Limits(max_chars=14_000))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "chars")
    assert result.outcomes == (("a", "ok"), ("b", "ok"), ("c", "ok"), ("d", "stopped")) and len(app.model.seen) == 4


def test_the_goal_and_the_titles_count_each_time_they_are_sent():
    plan = plan_json(*[step_reason(f"s{i}", title="t " * 55) for i in range(6)], goal="g " * 140)
    app = PlannedApp(plan, *[say("ok")] * 7, limits=Limits(max_chars=2_800))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "chars") and len(app.model.seen) < 8


def test_what_is_counted_is_the_size_that_is_sent():
    angles = "< > " * 500                                       # 2000 characters that are sent as escapes, several times longer
    plan = plan_json(step_fixed("a", "echoes"), step_reason("b", after=("a",)))
    app = PlannedApp(plan, say("never"), limits=Limits(max_chars=9_000))
    app.registry.register(Tool("echoes", "read", {}, lambda: angles[:1500]))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "chars") and len(app.model.seen) == 1


def test_a_run_inside_the_budget_is_not_disturbed():
    plan = plan_json(step_reason("a"), step_reason("b", after=("a",)))
    app = PlannedApp(plan, say(LONG), say("ok"), say("done"), limits=Limits(max_chars=20_000))
    assert app.run().ok
