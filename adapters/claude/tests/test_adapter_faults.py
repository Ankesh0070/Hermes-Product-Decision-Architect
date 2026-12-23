"""Failures: one fixed word each, retried only by the loop and only by its policy, and no tool from a reply that did not finish."""
import pytest
from hermes_agent import ExecutionPolicy, Message, Stop
from hermes_agent.testing import plan_json, step_fixed
from hermes_claude_adapter import KINDS, ClaudeModel, ModelCallFailed

from adapter_helpers import MODEL, WRITER, App
from fake_client import (APIConnectionError, APIStatusError, APITimeoutError, FakeClient, Response, Usage, reply, text,
                         tool_use)

PROVIDER_TEXT = "provider-detail-55d1"

FAULTS = [
    (APITimeoutError(PROVIDER_TEXT), "timeout"), (TimeoutError(PROVIDER_TEXT), "timeout"),
    (APIConnectionError(PROVIDER_TEXT), "connection"), (ConnectionResetError(PROVIDER_TEXT), "connection"),
    (APIStatusError(429, PROVIDER_TEXT), "rate_limited"), (APIStatusError(529, PROVIDER_TEXT), "overloaded"),
    (APIStatusError(500, PROVIDER_TEXT), "server"), (APIStatusError(503, PROVIDER_TEXT), "server"),
    (APIStatusError(401, PROVIDER_TEXT), "auth"), (APIStatusError(403, PROVIDER_TEXT), "auth"),
    (APIStatusError(402, PROVIDER_TEXT), "billing"), (APIStatusError(400, PROVIDER_TEXT), "invalid_request"),
    (APIStatusError(404, PROVIDER_TEXT), "invalid_request"), (APIStatusError(413, PROVIDER_TEXT), "invalid_request"),
    (APIStatusError(418, PROVIDER_TEXT), "unknown"), (APIStatusError("429", PROVIDER_TEXT), "unknown"),
    (APIStatusError(True, PROVIDER_TEXT), "unknown"), (ValueError(PROVIDER_TEXT), "unknown"),
]


@pytest.mark.parametrize("fault, kind", FAULTS, ids=[f"{type(f).__name__}-{getattr(f, 'status_code', '')}" for f, _ in FAULTS])
def test_a_failed_call_is_one_fixed_word_with_nothing_of_the_providers(fault, kind):
    infos = []
    model = ClaudeModel(FakeClient([fault]), model=MODEL, on_call=infos.append)
    with pytest.raises(ModelCallFailed) as err:
        model("s", (Message("user", "t"),), ())
    error = err.value
    assert error.kind == kind and str(error) == kind
    assert error.__context__ is None and error.__cause__ is None
    assert PROVIDER_TEXT not in repr(error) and PROVIDER_TEXT not in repr(infos)
    assert (infos[0].error_kind, infos[0].stop_reason, infos[0].input_tokens) == (kind, "", 0)


def test_the_kinds_are_a_closed_set():
    assert {kind for _f, kind in FAULTS} | {"bad_response", "bad_transcript"} == set(KINDS)
    assert ModelCallFailed("whatever the provider said").kind == "unknown"


def test_something_that_is_not_an_ordinary_exception_is_not_caught():
    model = ClaudeModel(FakeClient([KeyboardInterrupt()]), model=MODEL)
    with pytest.raises(KeyboardInterrupt):
        model("s", (Message("user", "t"),), ())


def test_by_default_a_failed_call_is_not_made_again():
    app = App([APIStatusError(529)])
    result = app.run()
    assert (result.stop, result.detail) == (Stop.ERROR, "model_failed")
    assert len(app.client.requests) == 1 and app.calls == []


def test_the_loop_retries_the_same_request_as_often_as_its_policy_says():
    app = App([APIStatusError(529), APITimeoutError(), reply(tool_use("add", {"a": 1, "b": 2})), reply(text("3"))],
              execution=ExecutionPolicy(model_retries=2))
    result = app.run()
    assert result.stop == Stop.DONE, result
    requests = app.client.requests
    assert len(requests) == 4 and requests[0] == requests[1] == requests[2]
    assert app.calls == [("add", 1, 2)]
    assert result.steps == 4                               # every attempt is one of the run's model calls


def test_retries_end_where_the_policy_says():
    app = App([APIStatusError(500)] * 5, execution=ExecutionPolicy(model_retries=3))
    assert app.run().detail == "model_failed"
    assert len(app.client.requests) == 4


def test_a_reply_that_can_not_be_read_is_retried_like_any_failed_call():
    app = App([Response(None, "end_turn", MODEL, Usage()), reply(text("fine"))], execution=ExecutionPolicy(model_retries=1))
    assert app.run().text == "fine"


@pytest.mark.parametrize("reason", ["max_tokens", "refusal", "model_context_window_exceeded", "pause_turn"])
def test_an_unfinished_reply_runs_no_tool_is_not_retried_and_is_not_an_answer(reason):
    cut = reply(text("I have saved"), tool_use("save_note", {"text": "x"}), stop_reason=reason)
    app = App([cut, reply(text("must not be asked"))], execution=ExecutionPolicy(model_retries=3))
    result = app.run(principal=WRITER)
    assert (result.stop, result.detail) == (Stop.ERROR, "empty_answer")
    assert app.calls == [] and result.call_records == ()
    assert len(app.client.requests) == 1
    assert "saved" not in result.text
    assert app.infos[0].stop_reason == reason


def test_a_call_that_fails_after_a_tool_ran_does_not_run_the_tool_again():
    app = App([reply(tool_use("save_note", {"text": "x"})), APITimeoutError(), reply(text("saved"))],
              execution=ExecutionPolicy(model_retries=1))
    result = app.run(principal=WRITER)
    assert result.stop == Stop.DONE and app.client.rejections == []
    assert app.calls == [("save_note", "x")]


@pytest.mark.parametrize("approve, expected", [(True, [("save_note", "hi")]), (False, [])])
def test_a_gated_tool_still_waits_for_the_approver(approve, expected):
    plan = plan_json(step_fixed("save", "save_note", text="hi"))
    app = App([reply(text(plan)), reply(text("done"))], planned=True, approver=lambda p, r: approve)
    app.run(principal=WRITER)
    assert app.calls == expected and app.client.rejections == []


def test_a_tool_call_in_place_of_a_plan_runs_nothing():
    asked = reply(tool_use("save_note", {"text": "sneaky"}))
    app = App([asked] * 3, planned=True, approver=lambda p, r: True)
    result = app.run(principal=WRITER)
    assert app.calls == [] and not result.ok
    assert all("tools" not in request for request in app.client.requests)
    assert app.client.rejections == []
