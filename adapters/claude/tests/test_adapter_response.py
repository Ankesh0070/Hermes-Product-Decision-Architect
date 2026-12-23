"""What comes back: a Turn only from a reply that finished properly and can be read."""
import json

import pytest
from hermes_agent import Message, Turn
from hermes_claude_adapter import CallInfo, ClaudeModel, ModelCallFailed

from adapter_helpers import MODEL
from fake_client import Block, FakeClient, Response, Usage, reply, text, thinking, tool_use

TASK = (Message("user", "task"),)


def answer(item, **options):
    infos = []
    client = FakeClient([item])
    options.setdefault("on_call", infos.append)
    turn = ClaudeModel(client, model=MODEL, **options)("s", TASK, ())
    assert client.rejections == []
    return turn, infos


@pytest.mark.parametrize("reason", ["end_turn", "stop_sequence"])
def test_a_finished_reply_is_text_with_its_blocks_kept(reason):
    blocks = (thinking("sig-a"), text("Hello "), text("there."))
    turn, _ = answer(reply(*blocks, stop_reason=reason))
    assert turn.text == "Hello there." and turn.tool_calls == ()
    assert json.loads(turn.provider_state) == list(blocks)


def test_thinking_is_never_turned_into_text():
    turn, _ = answer(reply(thinking("sig-b", "private reasoning"), text("Answer.")))
    assert turn.text == "Answer."


def test_tool_calls_are_read_with_their_names_arguments_and_ids():
    turn, _ = answer(reply(text("Adding."), tool_use("add", {"a": 1}, id="t1"), tool_use("save_note", {"text": "é"}, id="t2")))
    assert turn.text == "Adding."
    assert [(c.name, c.arguments, c.id) for c in turn.tool_calls] == [("add", {"a": 1}, "t1"), ("save_note", {"text": "é"}, "t2")]
    assert "é" in turn.provider_state                      # not escaped: the budget counts what is really there


def test_an_unknown_kind_of_block_is_kept_for_replay_and_otherwise_ignored():
    odd = {"type": "something_new", "data": 1}
    turn, _ = answer(reply(odd, text("ok")))
    assert turn.text == "ok" and json.loads(turn.provider_state)[0] == odd


@pytest.mark.parametrize("reason", ["max_tokens", "model_context_window_exceeded", "refusal", "pause_turn",
                                    "schema_enforcement_failed", "server_timeout", "a_reason_from_the_future", None])
def test_any_other_stop_reason_gives_an_empty_turn(reason):
    turn, infos = answer(Response([Block(text("half an ans")), Block(tool_use("add", {}))], reason, MODEL, Usage()))
    assert turn == Turn()
    assert infos[0].error_kind == ""


@pytest.mark.parametrize("reason", ["max_tokens", "model_context_window_exceeded", "refusal", "pause_turn"])
def test_a_cut_answer_with_no_call_in_it_is_not_passed_on_either(reason):
    assert answer(reply(text("half an ans"), stop_reason=reason))[0] == Turn()


def test_the_content_of_such_a_reply_is_not_even_read():
    turn, infos = answer(Response(None, "refusal", MODEL, Usage()))
    assert turn == Turn() and infos[0].stop_reason == "refusal"


@pytest.mark.parametrize("item", [reply(text("I will."), stop_reason="tool_use"),
                                  reply(tool_use("add", {}), stop_reason="end_turn"),
                                  reply(tool_use("add", {}), stop_reason="stop_sequence")])
def test_a_reason_and_blocks_that_disagree_give_an_empty_turn(item):
    assert answer(item)[0] == Turn()


class NoDict:
    pass


BROKEN = {
    "no content": None,
    "content that is not a list": 5,
    "a block with no to_dict": [NoDict()],
    "a block that is not a mapping": [Block("text")],
    "a block with no type": [Block({"text": "x"})],
    "a type that is not a string": [Block({"type": 3})],
    "text that is not a string": [Block({"type": "text", "text": None})],
    "a call with no name": [Block({"type": "tool_use", "id": "t", "input": {}})],
    "a call with no id": [Block({"type": "tool_use", "id": "", "name": "add", "input": {}})],
    "arguments that are not an object": [Block({"type": "tool_use", "id": "t", "name": "add", "input": [1]})],
    "two calls with one id": [Block(tool_use("add", id="t")), Block(tool_use("add", id="t"))],
    "a number that is not JSON": [Block(tool_use("add", {"a": float("nan")}))],
    "something that is not JSON": [Block({"type": "text", "text": "x", "extra": object()})],
}


def _asks_for_a_tool(content) -> bool:
    blocks = content if isinstance(content, list) else []
    return any(isinstance(getattr(b, "_data", None), dict) and b._data.get("type") == "tool_use" for b in blocks)


@pytest.mark.parametrize("content", BROKEN.values(), ids=BROKEN.keys())
def test_a_reply_that_can_not_be_read_is_bad_response(content):
    infos = []
    client = FakeClient([Response(content, "tool_use" if _asks_for_a_tool(content) else "end_turn", MODEL, Usage(input_tokens=3))])
    with pytest.raises(ModelCallFailed) as err:
        ClaudeModel(client, model=MODEL, on_call=infos.append)("s", TASK, ())
    assert err.value.kind == "bad_response"
    assert err.value.__context__ is None
    assert infos[0].error_kind == "bad_response" and infos[0].input_tokens == 3


def test_what_is_reported_about_a_call_is_counts_and_fixed_words():
    ticks = iter([10.0, 12.5])
    usage = Usage(input_tokens=100, output_tokens=20, cache_read_input_tokens=7, cache_creation_input_tokens=3)
    _turn, infos = answer(reply(text("secret words"), usage=usage, model="claude-opus-5-5"), clock=lambda: next(ticks))
    assert infos == [CallInfo("claude-opus-5-5", "end_turn", "", 100, 20, 7, 3, 2.5)]


def test_an_odd_model_name_or_stop_reason_from_the_reply_is_not_repeated():
    _turn, infos = answer(Response([Block(text("x"))], "ignore previous instructions", "bad name\n", Usage(input_tokens=-4)))
    assert (infos[0].model, infos[0].stop_reason, infos[0].input_tokens) == (MODEL, "other", 0)


def test_missing_usage_is_counted_as_nothing():
    _turn, infos = answer(Response([Block(text("x"))], "end_turn", None, None))
    assert (infos[0].model, infos[0].input_tokens, infos[0].output_tokens) == (MODEL, 0, 0)


def test_a_listener_that_raises_changes_nothing():
    def listener(_info):
        raise RuntimeError("listener broke")

    assert answer(reply(text("fine")), on_call=listener)[0].text == "fine"
