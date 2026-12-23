"""The fake must notice what it claims to notice, or the tests that trust it prove nothing."""
import copy

import pytest

from fake_client import APIStatusError, FakeClient, reply, text, thinking, tool_use

USE = tool_use("add", {"a": 1}, id="t1")
RESULT = {"type": "tool_result", "tool_use_id": "t1", "content": "1"}


def request(*messages, **extra):
    out = {"model": "m-1", "max_tokens": 10, "system": "s",
           "messages": [{"role": "user" if i % 2 == 0 else "assistant", "content": m} for i, m in enumerate(messages)]}
    out.update(extra)
    return out


def test_a_good_request_is_accepted():
    good = request("task", [USE], [RESULT], tools=[{"name": "add", "input_schema": {"type": "object"}}])
    assert FakeClient([]).problem(good) == ""


BAD = {
    "temperature": request("t", temperature=0.5),
    "tool_choice": request("t", tool_choice={"type": "any"}),
    "thinking": request("t", thinking={"type": "disabled"}),
    "no system": {"model": "m", "max_tokens": 1, "messages": [{"role": "user", "content": "x"}]},
    "max_tokens": request("t", max_tokens=0),
    "output_config": request("t", output_config={"format": {}}),
    "tool name": request("t", tools=[{"name": "a b", "input_schema": {"type": "object"}}]),
    "schema": request("t", tools=[{"name": "add", "input_schema": {"type": "string"}}]),
    "no messages": request(),
    "ends with a reply": request("t", "x"),
    "starts with a reply": {**request(), "messages": [{"role": "assistant", "content": "x"}, {"role": "user", "content": "y"}]},
    "empty content": request([]),
    "unanswered call": request("t", [USE], "no result"),
    "text before the result": request("t", [USE], [text("here"), RESULT]),
    "wrong id": request("t", [USE], [{**RESULT, "tool_use_id": "other"}]),
    "result without a call": request([RESULT]),
    "one result too many": request("t", [USE], [RESULT, RESULT]),
    "the same id twice": request("t", [USE], [RESULT], [USE], [RESULT]),
}


@pytest.mark.parametrize("bad", BAD.values(), ids=BAD.keys())
def test_a_request_the_api_is_documented_to_refuse_is_refused(bad):
    client = FakeClient([reply(text("x"))])
    with pytest.raises(APIStatusError) as err:
        client.messages.create(**bad)
    assert err.value.status_code == 400 and len(client.rejections) == 1


def _after_a_thinking_reply():
    blocks = (thinking("sig"), tool_use("add", {"a": 1}, id="t1"))
    client = FakeClient([reply(*blocks), reply(text("x"))])
    first = request("task", tools=[{"name": "add", "input_schema": {"type": "object"}}])
    client.messages.create(**first)
    second = copy.deepcopy(first)
    second["messages"] += [{"role": "assistant", "content": [dict(b) for b in blocks]}, {"role": "user", "content": [RESULT]}]
    return client, second


def test_a_faithful_replay_is_accepted():
    client, second = _after_a_thinking_reply()
    client.messages.create(**second)
    assert client.rejections == []


CHANGES = {
    "thinking dropped": lambda r: r["messages"][1]["content"].pop(0),
    "thinking edited": lambda r: r["messages"][1]["content"][0].__setitem__("thinking", "edited"),
    "arguments edited": lambda r: r["messages"][1]["content"][1].__setitem__("input", {"a": 2}),
    "system changed": lambda r: r.__setitem__("system", "another"),
    "tools changed": lambda r: r["tools"][0].__setitem__("description", "new"),
    "earlier message changed": lambda r: r["messages"][0].__setitem__("content", "another task"),
}


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES.keys())
def test_a_replay_that_changed_anything_before_or_in_the_reply_is_refused(change):
    client, second = _after_a_thinking_reply()
    change(second)
    with pytest.raises(APIStatusError):
        client.messages.create(**second)
    assert client.rejections


def test_an_exhausted_script_is_noticed():
    client = FakeClient([])
    with pytest.raises(APIStatusError):
        client.messages.create(**request("t"))
    assert client.rejections == ["script exhausted"]
