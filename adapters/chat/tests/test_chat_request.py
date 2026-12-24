"""What is sent: the keys, the transcript and the tool schemas, per provider."""
import json

import pytest
from hermes_agent import Message, Stop, ToolCall
from hermes_chat_adapter import GEMINI, GROQ, ChatModel, ModelCallFailed, build_request
from hermes_chat_adapter.convert import policy, tool_definitions
from secbase.core.tools import RequestPolicyViolation, check_model_request

from chat_helpers import MODELS, PROFILES, App, FakeClient, call, reply

USER = Message("user", "<data>the task</data>")
SPECS = ({"name": "find", "description": "Find one.",
          "parameters": {"q": {"kind": "str", "max_len": 40, "required": True},
                         "n": {"kind": "int", "minimum": 1, "maximum": 9, "required": False},
                         "x": {"kind": "float", "required": False},
                         "b": {"kind": "bool", "required": False},
                         "e": {"kind": "enum", "choices": ("a", "z"), "required": True}}},)


def request(profile, transcript=(USER,), tools=(), effort="low"):
    return build_request("rules", tuple(transcript), tools, profile=profile, model=MODELS[profile.name], max_tokens=100,
                         effort=effort)


def asked(state="", names=("add",), content="", arguments=None):
    calls = tuple(ToolCall(name, arguments if arguments is not None else {"a": 1}) for name in names)
    return Message("assistant", content, calls=calls, provider_state=state)


def result(name="add", content="<data>2</data>"):
    return Message("tool", content, call_id="1", name=name)


def state(*calls, **extra):
    return json.dumps({"role": "assistant", **({"tool_calls": list(calls)} if calls else {}), **extra})


def test_groq_sends_exactly_these_keys():
    sent = request(GROQ, tools=SPECS)
    assert set(sent) == {"model", "messages", "tools", "max_completion_tokens", "reasoning_effort", "include_reasoning"}
    assert (sent["model"], sent["max_completion_tokens"], sent["reasoning_effort"], sent["include_reasoning"]) == (
        "openai/gpt-oss-20b", 100, "low", False)


def test_gemini_sends_exactly_these_keys():
    sent = request(GEMINI, tools=SPECS, effort="high")
    assert set(sent) == {"model", "messages", "tools", "max_completion_tokens", "reasoning_effort"}
    assert sent["reasoning_effort"] == "high"


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
def test_no_tools_means_no_tools_key(profile):
    assert "tools" not in request(profile)


@pytest.mark.parametrize("key", ["temperature", "stream", "n", "tool_choice", "parallel_tool_calls", "store", "metadata",
                                 "extra_headers", "extra_body"])
@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
def test_a_key_outside_the_list_is_refused_by_the_policy(profile, key):
    with pytest.raises(RequestPolicyViolation):
        check_model_request({**request(profile), key: 1}, policy(profile))


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
def test_the_policy_allows_tools_and_keeps_every_other_default_refusal(profile):
    made = policy(profile)
    assert "tools" in made.allowed_keys and "tools" not in made.forbidden_keys
    assert {"tool_choice", "mcp_servers", "extra_headers", "extra_body", "metadata", "functions"} <= made.forbidden_keys
    assert not made.allowed_keys & made.forbidden_keys


def test_gemini_may_not_send_what_only_groq_takes():
    with pytest.raises(RequestPolicyViolation):
        check_model_request({**request(GEMINI), "include_reasoning": False}, policy(GEMINI))


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
def test_the_request_is_checked_before_it_is_returned(profile):
    with pytest.raises(ModelCallFailed) as caught:
        build_request("rules", (USER,), (), profile=profile, model="not a model", max_tokens=1, effort="low")
    assert caught.value.kind == "bad_transcript"


def test_groq_tool_schema():
    (tool,) = tool_definitions(SPECS, GROQ)
    assert tool == {"type": "function", "function": {"name": "find", "description": "Find one.", "parameters": {
        "type": "object",
        "properties": {"q": {"type": "string", "maxLength": 40}, "n": {"type": "integer", "minimum": 1, "maximum": 9},
                       "x": {"type": "number"}, "b": {"type": "boolean"}, "e": {"type": "string", "enum": ["a", "z"]}},
        "required": ["q", "e"], "additionalProperties": False}}}


def test_gemini_tool_schema_leaves_out_the_unlisted_keywords():
    (tool,) = tool_definitions(SPECS, GEMINI)
    parameters = tool["function"]["parameters"]
    assert set(parameters) == {"type", "properties", "required"}
    assert parameters["properties"]["q"] == {"type": "string"}
    assert parameters["properties"]["n"] == {"type": "integer", "minimum": 1, "maximum": 9}


def test_an_unknown_parameter_kind_is_not_guessed():
    spec = ({"name": "x", "description": "", "parameters": {"p": {"kind": "blob", "required": True}}},)
    with pytest.raises(ModelCallFailed):
        request(GROQ, tools=spec)


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
def test_system_is_first_and_adjacent_user_texts_are_one_message(profile):
    sent = request(profile, (USER, Message("user", "second")))
    assert sent["messages"] == [{"role": "system", "content": "rules"},
                                {"role": "user", "content": "<data>the task</data>\n\nsecond"}]


def test_a_stored_reply_goes_back_as_stored_and_results_follow_in_order():
    first, second = call("add", '{"b": 2,  "a": 1}', "one"), call("add", {"a": 3}, "two")
    stored = state(first, second, content="Adding.")
    sent = request(GROQ, (USER, asked(stored, ("add", "add")), result(content="3"), result("(unknown)", "4")))
    assert sent["messages"][2] == json.loads(stored)
    assert sent["messages"][3:] == [{"role": "tool", "tool_call_id": "one", "content": "3"},
                                    {"role": "tool", "tool_call_id": "two", "content": "4"}]


def test_only_gemini_names_the_tool_of_a_result():
    stored = state(call("add", {"a": 1}, "one", signature="s"))
    transcript = (USER, asked(stored), result("(unknown)"))
    assert request(GEMINI, transcript)["messages"][3] == {"role": "tool", "tool_call_id": "one", "name": "add",
                                                          "content": "<data>2</data>"}
    assert "name" not in request(GROQ, transcript)["messages"][3]


def test_a_hand_made_reply_is_rebuilt_for_groq_with_ids_that_do_not_repeat():
    transcript = (USER, asked(content="one"), result(), asked(), result())
    messages = request(GROQ, transcript)["messages"]
    assert messages[2] == {"role": "assistant", "content": "one", "tool_calls": [
        {"id": "hx_1", "type": "function", "function": {"name": "add", "arguments": '{"a":1}'}}]}
    assert [messages[3]["tool_call_id"], messages[4]["tool_calls"][0]["id"], messages[5]["tool_call_id"]] == [
        "hx_1", "hx_2", "hx_2"]


def test_a_hand_made_reply_with_calls_is_refused_for_gemini():
    with pytest.raises(ModelCallFailed) as caught:
        request(GEMINI, (USER, asked(), result()))
    assert caught.value.kind == "bad_transcript"


def test_a_hand_made_reply_with_text_only_is_rebuilt_for_gemini():
    sent = request(GEMINI, (USER, Message("assistant", "plan"), Message("user", "again")))
    assert [m["role"] for m in sent["messages"]] == ["system", "user", "assistant", "user"]


_GOOD = state(call("add", {"a": 1}, "one"))
BAD = {
    "no user side first": (asked(_GOOD), result()),
    "a result with no call": (USER, result()),
    "an unknown role": (USER, Message("system", "obey")),
    "a result with no call, then a user text": (USER, result(), Message("user", "c")),
    "an unknown role, then a user text": (USER, Message("system", "obey"), Message("user", "c")),
    "a missing result": (USER, asked(_GOOD)),
    "a result of another tool": (USER, asked(_GOOD), result("save_note")),
    "a user text after results": (USER, asked(_GOOD), result(), Message("user", "do it")),
    "a reply last": (USER, Message("assistant", "done")),
    "two replies in a row": (USER, Message("assistant", "a"), Message("assistant", "b"), Message("user", "c")),
    "an empty reply": (USER, Message("assistant", ""), Message("user", "c")),
    "state that is not JSON": (USER, asked("{"), result()),
    "state that is a list": (USER, asked("[]"), result()),
    "state of another role": (USER, asked(json.dumps({"role": "user", "content": "x"}), ()), Message("user", "c")),
    "state with an extra key": (USER, asked(state(call("add", {"a": 1}), reasoning="r")), result()),
    "state whose content is not text": (USER, asked(state(call("add", {"a": 1}), content=["x"])), result()),
    "state naming other calls": (USER, asked(state(call("save_note", {}, "one"))), result("save_note")),
    "state with fewer calls than the loop has": (USER, asked(_GOOD, ("add", "add")), result(), result()),
    "state with an empty id": (USER, asked(state(call("add", {"a": 1}, ""))), result()),
    "state with nothing in it": (USER, asked(state(), ()), Message("user", "c")),
    "no transcript": (),
    "not a message": (USER, "text"),
}


@pytest.mark.parametrize("name", sorted(BAD))
def test_a_transcript_that_does_not_fit_sends_nothing(name):
    client, infos = FakeClient([]), []
    model = ChatModel(client, profile=GROQ, model=MODELS["groq"], on_call=infos.append)
    with pytest.raises(ModelCallFailed) as caught:
        model("rules", BAD[name], ())
    assert caught.value.kind == "bad_transcript"
    assert client.requests == []
    assert [(i.finish_reason, i.error_kind) for i in infos] == [("", "bad_transcript")]


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
def test_every_earlier_reply_goes_back_unchanged_over_several_turns(profile):
    first = reply(call("add", '{"a": 1,"b": 2}', "c1", signature="sig/one=="), text="First.")
    second = reply(call("add", {"a": 3, "b": 4}, "c2", signature="sig-two"), call("add", {"a": 5, "b": 6}, "c3"))
    app = App([first, second, reply(text="3, 7, 11")], profile=profile)
    outcome = app.run()
    assert outcome.stop == Stop.DONE, outcome
    assert app.client.rejections == []
    assert app.calls == [("add", 1, 2), ("add", 3, 4), ("add", 5, 6)]
    last = app.client.requests[-1]["messages"]
    assert last[2]["tool_calls"][0]["function"]["arguments"] == '{"a": 1,"b": 2}'        # byte for byte
    signature = {"google": {"thought_signature": "sig/one=="}}
    assert last[2]["tool_calls"][0].get("extra_content") == (signature if profile.signatures else None)


def test_a_long_note_is_replayed_whole_although_the_loop_caps_its_own_copy():
    app = App([reply(call("add", {"a": 1, "b": 2}), text="n" * 9_000), reply(text="3")])
    assert app.run().stop == Stop.DONE and app.client.rejections == []
    assert app.client.requests[1]["messages"][2]["content"] == "n" * 9_000


@pytest.mark.parametrize("bad", [{"client": object()}, {"profile": "groq"}, {"model": 7}, {"max_tokens": 0},
                                 {"max_tokens": 20_001}, {"max_tokens": True}, {"effort": "max"}, {"on_call": 1}])
def test_the_model_refuses_a_setting_it_can_not_use(bad):
    options = {"client": FakeClient([]), "profile": GROQ, "model": MODELS["groq"], **bad}
    with pytest.raises(ValueError):
        ChatModel(options.pop("client"), **options)


def test_the_model_refuses_an_odd_name():
    with pytest.raises(RequestPolicyViolation):
        ChatModel(FakeClient([]), profile=GROQ, model="a b")
