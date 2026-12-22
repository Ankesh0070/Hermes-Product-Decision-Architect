"""The same inputs give the same calls, the same result and the same trace."""
from helpers import PlannedApp
from hermes_agent.testing import ScriptedApprover, call, plan_json, say, step_fixed, step_reason, step_tool, use

PLAN = plan_json(step_reason("late", after=("sum",)), step_fixed("save", "save_note", text="x"), step_tool("sum", "add"),
                 step_reason("free"))


def once():
    app = PlannedApp(PLAN, use(call("add", a=1, b=2)), say("3"), say("late done"), say("free done"), say("all done"),
                     approver=ScriptedApprover(True))
    result = app.run()
    return result, app.calls, [(tuple(t["name"] for t in tools), len(transcript)) for _s, transcript, tools in app.model.seen]


def test_fifty_runs_are_identical():
    first = once()
    assert first[0].ok and [step for step, _status in first[0].outcomes] == ["save", "sum", "late", "free"]
    for _ in range(49):
        assert once() == first
