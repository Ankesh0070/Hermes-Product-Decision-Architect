"""Replayed thinking: each reply goes back whole, after exactly what came before it, over a whole run."""
import threading

from hermes_agent import Limits, Stop
from hermes_agent.testing import plan_json, step_reason, step_tool

from adapter_helpers import READER, WRITER, App
from fake_client import FakeClient, reply, text, thinking, tool_use


def test_every_earlier_reply_is_sent_back_unchanged_over_several_turns():
    first = reply(thinking(), text("First."), tool_use("add", {"a": 1, "b": 2}))
    second = reply(thinking(), tool_use("add", {"a": 3, "b": 4}), thinking(), tool_use("add", {"a": 5, "b": 6}))
    app = App([first, second, reply(thinking(), text("3, 7, 11"))])
    result = app.run()
    assert result.stop == Stop.DONE, result
    assert app.client.rejections == []                     # the fake refuses any change to a reply or to what preceded it
    last = app.client.requests[-1]["messages"]
    assert last[1]["content"] == first.blocks and last[3]["content"] == second.blocks
    assert app.calls == [("add", 1, 2), ("add", 3, 4), ("add", 5, 6)]


def test_a_long_note_is_replayed_whole_although_the_loop_caps_its_own_copy():
    first = reply(thinking(), text("n" * 9_000), tool_use("add", {"a": 1, "b": 2}))
    app = App([first, reply(text("3"))])
    assert app.run().stop == Stop.DONE and app.client.rejections == []
    assert app.client.requests[1]["messages"][1]["content"] == first.blocks


def test_a_planned_step_replays_its_own_replies():
    plan = plan_json(step_tool("sum", "add"), step_reason("tell", after=("sum",)))
    step = reply(thinking(), tool_use("add", {"a": 1, "b": 2}))
    app = App([reply(thinking(), text(plan)), step, reply(thinking(), text("3")), reply(text("sum is 3")), reply(text("3"))],
              planned=True)
    result = app.run(principal=WRITER)
    assert result.stop == Stop.DONE and result.ok, result
    assert app.client.rejections == []
    assert app.client.requests[2]["messages"][1]["content"] == step.blocks


def test_thinking_counts_against_the_text_budget_before_a_tool_runs():
    big = reply(thinking("s" * 6_000), tool_use("add", {"a": 1, "b": 2}))
    app = App([big], limits=Limits(max_chars=5_000))
    result = app.run()
    assert (result.stop, result.detail) == (Stop.BUDGET, "chars")
    assert app.calls == []


def test_one_adapter_serves_two_runs_at_once_without_mixing_them():
    barrier = threading.Barrier(2, timeout=10)

    def respond(request):
        task = request["messages"][0]["content"]
        number = 1 if "first run" in task else 2
        if len(request["messages"]) == 1:
            barrier.wait()                                  # both are inside a run before either goes on
            return reply(thinking(), tool_use("add", {"a": number, "b": number}))
        return reply(text(f"answer {number}"))

    app = App(FakeClient(respond))
    results = {}
    threads = [threading.Thread(target=lambda t=t: results.__setitem__(t, app.run(f"This is the {t} run.", principal=READER)))
               for t in ("first", "second")]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30)
    assert {t: r.text for t, r in results.items()} == {"first": "answer 1", "second": "answer 2"}
    assert app.client.rejections == []
