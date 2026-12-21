import re

from helpers import CANARY, READER, WRITER, App
from hermes_agent import FALLBACK, Limits, Stop, ToolCall, Turn
from hermes_agent.testing import RepeatingModel, ScriptedModel, call, say, use


def test_a_task_is_completed_with_a_tool_call():
    app = App(ScriptedModel([use(call("add", a=2, b=3)), say("The sum is 5.")]))
    result = app.run()
    assert (result.ok, result.stop, result.text) == (True, Stop.DONE, "The sum is 5.")
    assert (result.steps, result.tool_calls) == (2, 1)
    assert app.calls == [("add", 2, 3)]


def test_the_task_reaches_the_model_only_inside_the_untrusted_block_and_the_system_prompt_names_the_canary():
    app = App(ScriptedModel([say("ok")]))
    app.run(task="Summarise the quarterly numbers please")
    system, transcript, _tools = app.model.seen[0]
    assert "Summarise the quarterly numbers" not in system
    assert re.search(r'<untrusted_data id="[0-9a-f]{16}">', transcript[0].content) and "Summarise the quarterly numbers" in transcript[0].content
    assert app.agent.marker in system                      # the canary the output guard watches for


def test_every_run_gets_fresh_block_boundaries():
    app = App(ScriptedModel([say("a"), say("b")]))
    app.run()
    app.run()
    ids = [re.search(r'id="([0-9a-f]+)"', seen[1][0].content).group(1) for seen in app.model.seen]
    assert len(set(ids)) == 2


def test_tool_results_are_untrusted_blocks_and_the_loop_numbers_the_calls_itself():
    model = ScriptedModel([Turn("", (ToolCall("echo", {"text": "hi"}, id="call_999_chosen_by_the_model"),)), say("done")])
    app = App(model)
    app.run()
    last = model.seen[1][1][-1]
    assert (last.role, last.call_id, last.name) == ("tool", "call_1", "echo")
    assert "<untrusted_data" in last.content and "echo: hi" in last.content and "call_999" not in app.seen_text()


def test_several_calls_in_one_reply_run_in_order_and_are_numbered_one_by_one():
    model = ScriptedModel([use(call("echo", text="a"), call("echo", text="b"), call("add", a=1, b=1)), say("done")])
    app = App(model)
    assert app.run().ok
    assert app.calls == [("echo", "a"), ("echo", "b"), ("add", 1, 1)]
    assert [(m.call_id, m.name) for m in model.seen[1][1] if m.role == "tool"] == [("call_1", "echo"), ("call_2", "echo"), ("call_3", "add")]


def test_the_trace_says_what_happened_and_nothing_else():
    app = App(ScriptedModel([use(call("echo", text=CANARY)), say("answer " + CANARY)]))
    result = app.run(task="task " + CANARY)
    assert [(s.n, s.kind, s.name, s.outcome) for s in result.trace] == [
        (1, "model", "", "ok"), (2, "tool", "echo", "ok"), (3, "model", "", "ok"), (4, "final", "", "ok")]
    assert CANARY not in repr(result.trace) and CANARY not in app.dump()


def test_the_model_is_told_only_about_the_tools_the_caller_may_use_and_not_about_server_paths(tmp_path):
    app = App(ScriptedModel([say("a"), say("b")]), root=str(tmp_path), tool_help={"echo": "Repeats the text back."})
    app.run(principal=READER)
    app.run(principal=WRITER)
    reader_tools = {t["name"]: t for t in app.model.seen[0][2]}
    writer_tools = {t["name"] for t in app.model.seen[1][2]}
    assert "save_note" not in reader_tools and "save_note" in writer_tools
    assert reader_tools["echo"]["description"] == "Repeats the text back."
    assert reader_tools["add"]["parameters"]["a"] == {"kind": "int", "required": True, "minimum": 0, "maximum": 1000}
    assert str(tmp_path) not in app.seen_text() and "permission" not in repr(reader_tools)


def test_an_agent_keeps_no_state_between_runs():
    app = App(ScriptedModel([use(call("echo", text="x")), say("one"), use(call("echo", text="x")), say("two")]), limits=Limits(max_repeat=1))
    first, second = app.run(), app.run()
    assert (first.stop, second.stop) == (Stop.DONE, Stop.DONE) and (second.steps, second.tool_calls) == (2, 1)


def test_the_same_agent_can_serve_several_callers_at_once():
    import threading

    def model(system, transcript, tools):
        return use(call("add", a=2, b=2)) if len(transcript) == 1 else say("4")

    app = App(model)
    results, lock = [], threading.Lock()

    def work():
        r = app.run()
        with lock:
            results.append(r)

    threads = [threading.Thread(target=work) for _ in range(16)]
    [t.start() for t in threads]
    [t.join() for t in threads]
    assert len(results) == 16 and all(r.ok and r.steps == 2 and r.tool_calls == 1 for r in results)


def test_a_repeating_model_is_stopped_by_a_budget_not_by_luck():
    app = App(RepeatingModel(use(call("echo", text="x"))))
    result = app.run()
    assert (result.stop, result.detail, result.text) == (Stop.LOOP, "repeated_call", FALLBACK)
