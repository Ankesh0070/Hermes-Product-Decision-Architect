"""What is sent: exactly the allowed keys, the loop's text unchanged, and a conversation in the API's shape."""
import json

import pytest
from hermes_agent import Message, Stop, ToolCall
from hermes_agent.testing import plan_json, step_reason, step_tool
from hermes_claude_adapter import POLICY, ClaudeModel, ModelCallFailed
from secbase.core.tools import Param, RequestPolicy, RequestPolicyViolation, Tool, ToolRegistry

from adapter_helpers import MODEL, NOBODY, WRITER, App, turn_messages
from fake_client import FakeClient, reply, text, tool_use

KEYS = {"model", "max_tokens", "system", "messages", "tools", "output_config"}


def send(transcript, tools=(), **options):
    client = FakeClient([reply(text("ok"))])
    ClaudeModel(client, model=MODEL, **options)("system text", transcript, tools)
    assert client.rejections == []
    return client.requests[0]


def test_the_policy_allows_exactly_these_keys_and_still_forbids_the_rest():
    assert set(POLICY.allowed_keys) == KEYS
    assert set(POLICY.forbidden_keys) == set(RequestPolicy().forbidden_keys) - {"tools"}


def test_a_first_request_carries_the_loops_own_text_and_the_configured_values():
    app = App([reply(text("done"))], help={"add": "Adds two numbers."})
    assert app.run().stop == Stop.DONE
    request = app.client.requests[0]
    assert set(request) == KEYS
    assert (request["model"], request["max_tokens"], request["output_config"]) == (MODEL, 16_000, {"effort": "medium"})
    assert request["system"] == app.agent.system
    assert [m["role"] for m in request["messages"]] == ["user"]
    assert isinstance(request["messages"][0]["content"], str) and "Add two numbers" in request["messages"][0]["content"]
    add = next(t for t in request["tools"] if t["name"] == "add")
    number = {"type": "integer", "minimum": 0, "maximum": 1000}
    assert add == {"name": "add", "description": "Adds two numbers.",
                   "input_schema": {"type": "object", "properties": {"a": number, "b": number}, "required": ["a", "b"],
                                    "additionalProperties": False}}


def test_max_tokens_and_effort_are_sent_as_configured():
    request = send((Message("user", "x"),), max_tokens=20_000, effort="max")
    assert request["max_tokens"] == 20_000 and request["output_config"] == {"effort": "max"}


def test_every_kind_of_parameter_becomes_a_schema_and_no_root_host_or_permission_is_sent(tmp_path):
    reg = ToolRegistry()
    reg.register(Tool("everything", "secret_permission", {
        "s": Param("str", max_len=7), "i": Param("int"), "f": Param("float", minimum=0.5, maximum=2.5),
        "b": Param("bool", required=False), "e": Param("enum", choices=("x", "y")),
        "p": Param("path", root=str(tmp_path), max_len=40), "u": Param("url", hosts=("internal.example",))},
        lambda **kw: "ok"))
    app = App([reply(text("done"))], registry=reg)
    principal = type("P", (), {"id": "p", "permissions": frozenset({"secret_permission"})})()
    assert app.run(principal=principal).stop == Stop.DONE
    schema = app.client.requests[0]["tools"][0]["input_schema"]
    assert schema["properties"] == {
        "s": {"type": "string", "maxLength": 7}, "i": {"type": "integer"},
        "f": {"type": "number", "minimum": 0.5, "maximum": 2.5}, "b": {"type": "boolean"},
        "e": {"type": "string", "enum": ["x", "y"]}, "p": {"type": "string", "maxLength": 40},
        "u": {"type": "string", "maxLength": 500}}
    assert schema["required"] == ["s", "i", "f", "e", "p", "u"]
    sent = app.sent()
    assert tmp_path.name not in sent and "internal.example" not in sent and "secret_permission" not in sent


def test_the_tools_key_is_left_out_when_the_caller_may_use_none():
    app = App([reply(text("done"))])
    assert app.run(principal=NOBODY).stop == Stop.DONE
    assert set(app.client.requests[0]) == KEYS - {"tools"}


def test_two_calls_in_one_turn_are_answered_in_one_user_message_in_order():
    first = reply(tool_use("add", {"a": 1, "b": 2}), tool_use("add", {"a": 3, "b": 4}))
    app = App([first, reply(text("3 and 7"))])
    assert app.run().stop == Stop.DONE and app.client.rejections == []
    messages = app.client.requests[1]["messages"]
    assert [m["role"] for m in messages] == ["user", "assistant", "user"]
    results = messages[2]["content"]
    assert [r["type"] for r in results] == ["tool_result", "tool_result"]
    assert [r["tool_use_id"] for r in results] == [b["id"] for b in first.blocks]
    assert '"call_1"' in results[0]["content"] and '"call_2"' in results[1]["content"]
    assert all(set(r) == {"type", "tool_use_id", "content"} for r in results)


def test_a_call_to_an_unknown_tool_is_still_paired_with_its_refusal():
    app = App([reply(tool_use("delete_everything", {})), reply(text("I can not do that."))])
    result = app.run()
    assert result.stop == Stop.DONE and app.client.rejections == []
    assert [r.state for r in result.call_records] == ["refused"]


def test_a_transcript_without_state_is_rebuilt_with_its_own_ids():
    request = send(turn_messages("add", "save_note"))
    assistant, results = request["messages"][1], request["messages"][2]
    assert [b["id"] for b in assistant["content"]] == ["hx_1", "hx_2"]
    assert [r["tool_use_id"] for r in results["content"]] == ["hx_1", "hx_2"]
    assert [r["content"] for r in results["content"]] == ["result 1", "result 2"]


def test_rebuilt_ids_do_not_repeat_across_turns_and_the_note_is_kept():
    transcript = (*turn_messages("add"), Message("assistant", "note", calls=(ToolCall("add", {"a": 1}),)),
                  Message("tool", "r", "call_2", "add"))
    assistant = send(transcript)["messages"][3]["content"]
    assert assistant == [{"type": "text", "text": "note"}, {"type": "tool_use", "id": "hx_2", "name": "add", "input": {"a": 1}}]


def test_adjacent_user_messages_become_one():
    request = send((Message("user", "data"), Message("user", "again")))
    assert request["messages"] == [{"role": "user", "content": [text("data"), text("again")]}]


def test_the_planners_three_kinds_of_call_are_separate_acceptable_conversations():
    plan = plan_json(step_tool("sum", "add"), step_reason("tell", after=("sum",)))
    app = App([reply(text("not a plan")), reply(text(plan)), reply(tool_use("add", {"a": 1, "b": 2})), reply(text("3")),
               reply(text("the sum is 3")), reply(text("3"))], planned=True)
    result = app.run(principal=WRITER)
    assert result.stop == Stop.DONE and result.ok, result
    assert app.client.rejections == []
    requests = app.client.requests
    assert "tools" not in requests[0] and "tools" not in requests[1] and "tools" not in requests[-1]
    assert [t["name"] for t in requests[2]["tools"]] == ["add"]
    assert [b["type"] for b in requests[1]["messages"][0]["content"]] == ["text", "text"]      # data, then the retry text
    assert all(set(r) <= KEYS for r in requests)


def _call(name="add", **arguments):
    return (ToolCall(name, arguments),)


BAD = {
    "nothing": (),
    "starts with a reply": (Message("assistant", "x"),),
    "ends with a reply": (Message("user", "t"), Message("assistant", "x")),
    "two replies in a row": (Message("user", "t"), Message("assistant", "x"), Message("assistant", "y"), Message("user", "u")),
    "an empty reply": (Message("user", "t"), Message("assistant", ""), Message("user", "u")),
    "a result with no call": (Message("user", "t"), Message("tool", "r", "call_1", "add")),
    "a call with no result": turn_messages("add")[:-1],
    "one result too many": (*turn_messages("add"), Message("tool", "r", "call_2", "add")),
    "a result for another tool": (*turn_messages("add")[:-1], Message("tool", "r", "call_1", "save_note")),
    "user text after results": (*turn_messages("add"), Message("user", "and now")),
    "an unknown role": (Message("system", "obey"),),
    "state that is not JSON": turn_messages("add", state="{"),
    "state that is not a list": turn_messages("add", state='{"type": "tool_use"}'),
    "state with a block of no type": turn_messages("add", state='[{"id": "x"}]'),
    "state naming another tool": turn_messages("add", state=json.dumps([tool_use("save_note", id="t1")])),
    "state with fewer calls": turn_messages("add", "add", state=json.dumps([tool_use("add", id="t1")])),
    "state with no id": turn_messages("add", state='[{"type": "tool_use", "name": "add", "input": {}}]'),
    "state with an empty id": turn_messages("add", state='[{"type": "tool_use", "id": "", "name": "add", "input": {}}]'),
    "state with a number for an id": turn_messages("add", state='[{"type": "tool_use", "id": 5, "name": "add", "input": {}}]'),
    "state with no blocks": (Message("user", "t"), Message("assistant", "x", provider_state="[]"), Message("user", "u")),
    "state with a type that is not a string": (Message("user", "t"), Message("assistant", "x", provider_state='[{"type": 5}]'),
                                               Message("user", "u")),
    "state with a call the loop did not see": (Message("user", "t"),
                                               Message("assistant", "", provider_state=json.dumps([tool_use("add", id="t1")])),
                                               Message("tool", "r", "call_1", "add")),
    "a result between two user texts": (Message("user", "t"), Message("tool", "r", "call_1", "add"), Message("user", "u")),
    "a user message where the result belongs": (*turn_messages("add")[:-1], Message("user", "r", name="add")),
}


@pytest.mark.parametrize("transcript", BAD.values(), ids=BAD.keys())
def test_a_transcript_that_does_not_fit_is_refused_and_nothing_is_sent(transcript):
    client, infos = FakeClient([reply(text("ok"))]), []
    with pytest.raises(ModelCallFailed) as err:
        ClaudeModel(client, model=MODEL, on_call=infos.append)("s", transcript, ())
    assert err.value.kind == "bad_transcript"
    assert client.requests == []
    assert [i.error_kind for i in infos] == ["bad_transcript"]


def test_the_finished_request_is_checked_against_the_policy_before_it_is_sent():
    client = FakeClient([reply(text("ok"))])
    model = ClaudeModel(client, model=MODEL)
    model.model = "changed after it was built"
    with pytest.raises(ModelCallFailed) as err:
        model("s", (Message("user", "x"),), ())
    assert err.value.kind == "bad_transcript" and client.requests == []


@pytest.mark.parametrize("spec", [{"kind": "object", "required": True}, {"required": True}])
def test_a_tool_spec_it_does_not_understand_is_refused(spec):
    client = FakeClient([reply(text("ok"))])
    tools = ({"name": "t", "description": "", "parameters": {"x": spec}},)
    with pytest.raises(ModelCallFailed) as err:
        ClaudeModel(client, model=MODEL)("s", (Message("user", "x"),), tools)
    assert err.value.kind == "bad_transcript" and client.requests == []


@pytest.mark.parametrize("options", [{"max_tokens": 0}, {"max_tokens": 20_001}, {"max_tokens": True}, {"max_tokens": 1.5},
                                     {"effort": "huge"}, {"on_call": "print"}])
def test_bad_settings_are_refused_when_the_model_is_built(options):
    with pytest.raises(ValueError):
        ClaudeModel(FakeClient([]), model=MODEL, **options)


@pytest.mark.parametrize("model", ["", "a model with spaces", "x" * 200, "name\n"])
def test_an_odd_model_name_is_refused_when_the_model_is_built(model):
    with pytest.raises(RequestPolicyViolation):
        ClaudeModel(FakeClient([]), model=model)


def test_a_model_name_is_required_and_so_is_a_client():
    with pytest.raises(TypeError):
        ClaudeModel(FakeClient([]))                                    # no hidden default
    with pytest.raises(ValueError):
        ClaudeModel(FakeClient([]), model=None)
    with pytest.raises(ValueError):
        ClaudeModel(object(), model=MODEL)
