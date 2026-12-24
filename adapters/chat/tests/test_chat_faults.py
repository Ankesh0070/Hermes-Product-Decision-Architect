"""Failed calls: a fixed word comes out, nothing of the provider's does, and the loop does the retrying."""
import traceback

import pytest
from hermes_agent import ExecutionPolicy, Message, Orchestrator, RecursionPolicy, Stop, TreeBudget, report_tokens
from hermes_chat_adapter import GROQ, KINDS, ChatModel, ModelCallFailed
from hermes_chat_adapter.errors import classify
from secbase.core import events
from secbase.core.tools import Param, Tool, ToolRegistry, ToolRunner

from chat_helpers import MODELS, PROFILES, SECRET, App, FakeClient, Principal, StatusError, call, reply

STATUSES = {408: "timeout", 504: "timeout", 301: "connection", 302: "connection", 307: "connection", 401: "auth", 403: "auth",
            402: "billing", 400: "invalid_request", 404: "invalid_request", 413: "invalid_request", 422: "invalid_request",
            429: "rate_limited", 498: "overloaded", 503: "overloaded", 500: "server", 502: "server", 599: "server",
            200: "unknown", 418: "unknown", 600: "unknown"}


@pytest.mark.parametrize("status, kind", sorted(STATUSES.items()))
def test_a_status_has_its_kind(status, kind):
    assert classify(StatusError(status)) == kind


class APITimeoutError(Exception):
    pass


class APIConnectionError(Exception):
    pass


class Broken(Exception):
    @property
    def status_code(self):
        raise RuntimeError("no")


@pytest.mark.parametrize("error, kind", [(TimeoutError(), "timeout"), (APITimeoutError(), "timeout"),
                                         (ConnectionRefusedError(), "connection"), (APIConnectionError(), "connection"),
                                         (StatusError("429"), "unknown"), (StatusError(True), "unknown"),
                                         (RuntimeError(), "unknown"), (Broken(), "unknown"),
                                         (ModelCallFailed("bad_response"), "bad_response")])
def test_an_error_without_a_status_has_its_kind(error, kind):
    assert classify(error) == kind


def test_a_kind_that_is_not_listed_is_unknown():
    assert ModelCallFailed("surprise " + SECRET).kind == "unknown"
    assert set(STATUSES.values()) <= set(KINDS)


@pytest.mark.parametrize("error", [StatusError(429, "the provider said " + SECRET), RuntimeError(SECRET), ValueError(SECRET)])
def test_nothing_of_the_error_comes_through(error):
    infos = []
    model = ChatModel(FakeClient([error]), profile=GROQ, model=MODELS["groq"], on_call=infos.append)
    with pytest.raises(ModelCallFailed) as caught:
        model("rules", (Message("user", "task"),), ())
    raised = caught.value
    assert raised.__cause__ is None and raised.__context__ is None
    everything = "".join(traceback.format_exception(type(raised), raised, raised.__traceback__)) + repr(raised) + repr(infos)
    assert SECRET not in everything


def test_a_broken_listener_does_not_change_the_run():
    def listener(_info):
        raise RuntimeError("listener")

    app = App([reply(text="done")], on_call=listener)
    assert app.run().stop == Stop.DONE


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
def test_the_loop_retries_once_when_it_is_told_to(profile):
    app = App([StatusError(429), reply(text="done")], profile=profile, execution=ExecutionPolicy(model_retries=1))
    assert app.run().stop == Stop.DONE
    assert [i.error_kind for i in app.infos] == ["rate_limited", ""]
    assert app.client.requests[0] == app.client.requests[1]


def test_the_adapter_itself_never_tries_again():
    app = App([StatusError(503), reply(text="done")])
    result = app.run()
    assert (result.stop, result.detail) == (Stop.ERROR, "model_failed")
    assert len(app.client.requests) == 1


@pytest.mark.parametrize("profile", PROFILES, ids=lambda p: p.name)
def test_a_child_run_through_the_adapter_reports_its_tokens_to_the_tree(profile):
    usage = {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 150}
    script = [reply(call("delegate_task", {"task": "Look up the value of a."}, "d", signature="s1"), usage=usage),
              reply(call("lookup", {"key": "a"}, "l", signature="s2"), usage=usage),
              reply(text="a is 7", usage=usage),
              reply(text="The value of a is 7.", usage=usage)]
    client, total = FakeClient(script, profile), []

    def count(info):
        tokens = max(info.total_tokens, info.input_tokens + info.output_tokens)
        total.append(tokens)
        report_tokens(tokens)

    registry = ToolRegistry()
    registry.register(Tool("lookup", "read", {"key": Param("str", max_len=100)}, lambda key: f"{key} is 7"))
    runner = ToolRunner(registry, authorize=lambda p, perm: perm in p.permissions, log=events.SecurityLog(events.MemorySink()))
    orchestrator = Orchestrator(ChatModel(client, profile=profile, model=MODELS[profile.name], on_call=count), runner,
                                budget=TreeBudget(max_steps=8, max_tokens=20_000),
                                policy=RecursionPolicy(max_depth=1, child_tools=frozenset({"lookup"})),
                                execution=ExecutionPolicy(read_only_tools=frozenset({"lookup"})))
    result = orchestrator.run(Principal("u", frozenset({"read", "agent.delegate"})), "What is the value of a?")
    assert result.ok and result.text == "The value of a is 7.", result
    assert [task.state for task in result.tasks] == ["succeeded", "succeeded"]
    assert client.rejections == [] and total == [150] * 4
