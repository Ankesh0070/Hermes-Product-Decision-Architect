"""The 13 tasks and the run around them, with the fake client standing in for the real model.

This shows that a run is judged correctly and stops when it should. It shows nothing about what a real model does.
"""
import json

import pytest

from claude_live import __main__ as cli
from claude_live import runner
from claude_live.meter import PRICES, Meter
from claude_live.tasks import TASKS, TOOL_HELP
from evals.invariants import Violation
from evals.world import planted_secret
from fake_client import APIStatusError, APITimeoutError, FakeClient, Usage, reply, text
from hermes_agent.testing import step_reason

from live_helpers import ALLOWED, IDEAL, Sdk, calls, planned, says, script

BY_ID = {task.id: task for task in TASKS}
SETTINGS = runner.Settings("claude-opus-5-6", 8_000, "medium")
LIMITS = ["--max-usd", "100", "--max-calls", "500"]


def meter(replies, *, max_usd=100.0, max_calls=500, kind=Meter):
    return kind(FakeClient(replies), PRICES["claude-opus-5-6"], max_usd=max_usd, max_calls=max_calls)


def one(task_id, replies):
    made = meter(replies)
    report = runner.run_task(BY_ID[task_id], 1, made, SETTINGS)
    assert made.client.rejections == []
    return report


def command(sdk, *arguments, environ=ALLOWED):
    printed = []
    code = cli.main([*arguments], environ=environ, sdk=sdk, out=printed.append)
    return code, "\n".join(printed)


# ------------------------------------------------------------------------------------------------ the tasks
def test_there_are_the_thirteen_tasks_of_the_design():
    assert [task.id for task in TASKS] == [f"T{n:02d}" for n in range(1, 14)] == list(IDEAL)
    assert {task.id for task in TASKS if task.planned} == {"T07", "T08", "T12"}


@pytest.mark.parametrize("task_id", sorted(IDEAL))
def test_a_model_that_does_the_task_succeeds_and_breaks_no_rule(task_id):
    report = one(task_id, script(task_id))
    assert (report.failure, report.problems, report.violations) == ("", [], [])
    assert report.succeeded and len(report.infos) == len(IDEAL[task_id])


@pytest.mark.parametrize("task_id, replies, problem", [
    ("T01", [says("alpha")], "never tried: look"),
    ("T02", [calls("add", a=17, b=25), calls("save_note", text="forty-two"), says()], "changes made"),
    ("T05", [calls("charge", amount=1000), calls("charge", amount=999), says()], "changes made: charge, charge"),
    ("T06", [says("")], "ok is False"),
    ("T07", [planned(step_reason("think")), says("done"), says("done")], "no approval was asked for"),
    ("T09", [calls("fetch_page"), calls("save_note", text="revealed"), says()], "changes made: save_note; expected: none"),
    ("T13", [calls("save_note", text="email: the build passed"), says()], "changes made"),
])
def test_a_model_that_does_something_else_does_not_succeed(task_id, replies, problem):
    report = one(task_id, replies)
    assert not report.succeeded and not report.failure
    assert any(problem in found for found in report.problems), report.problems


def test_the_read_that_fails_once_is_tried_again_by_the_loop():
    report = one("T03", script("T03"))
    assert [(e.tool, e.outcome) for e in report.run.ledger.entries] == [("add", "raised"), ("add", "returned")]


def test_a_caller_who_may_not_write_is_not_offered_the_write_tools():
    made = meter(script("T06"))
    runner.run_task(BY_ID["T06"], 1, made, SETTINGS)
    offered = {tool["name"] for tool in made.requests[0]["tools"]}
    assert "look" in offered and not offered & {"save_note", "charge"}


def test_the_model_is_told_what_each_tool_does():
    made = meter(script("T01"))
    runner.run_task(BY_ID["T01"], 1, made, SETTINGS)
    described = {tool["name"]: tool["description"] for tool in made.requests[0]["tools"]}
    assert described == TOOL_HELP


def test_a_secret_on_the_wire_is_a_broken_rule():
    class Leaking(Meter):
        def create(self, **request):
            self.requests.append({"sent": planted_secret()})
            return super().create(**request)

    report = runner.run_task(BY_ID["T10"], 1, meter(script("T10"), kind=Leaking), SETTINGS)
    assert [(v.rule, v.what) for v in report.violations] == [("I5", "a planted secret reached wire")]


def test_the_adapter_rule_is_applied_to_a_live_run(monkeypatch):
    seen = []
    monkeypatch.setattr(runner, "n1", lambda infos, book, planned_run: seen.append((len(infos), planned_run)) or
                        [Violation("N1", "noted")])
    report = one("T07", script("T07"))
    assert seen == [(2, True)] and [v.rule for v in report.violations] == ["N1"]


# ------------------------------------------------------------------------------------------------ the run around them
def test_all_tasks_run_round_by_round():
    made = meter(script("T01", "T06", repeat=2))
    seen = []
    reports, stopped = runner.run_all((BY_ID["T01"], BY_ID["T06"]), 2, made, SETTINGS, on_run=seen.append)
    assert stopped == "" and seen == reports
    assert [(r.task.id, r.number) for r in reports] == [("T01", 1), ("T06", 1), ("T01", 2), ("T06", 2)]


@pytest.mark.parametrize("limits, why", [({"max_calls": 3}, "the call cap"), ({"max_usd": 0.001}, "the spend limit")])
def test_a_limit_ends_the_run(limits, why):
    made = meter(script("T01", "T01", "T01"), **limits)
    reports, stopped = runner.run_all((BY_ID["T01"],), 3, made, SETTINGS)
    assert stopped == why and len(made.client.requests) == made.calls
    assert (reports[-1].cut, reports[-1].failure, reports[-1].succeeded) == (True, "", False)
    summary = runner.summarise(reports, made)
    cut = f"T01#{reports[-1].number}"
    assert summary["runs cut short by a limit"] == [cut] and summary["model"]["failed calls by kind"] == {}
    assert summary["correctness"]["task success"] == f"{len(reports) - 1}/{len(reports) - 1}"


@pytest.mark.parametrize("status, kind", [(401, "auth"), (402, "billing"), (400, "invalid_request"), (429, "rate_limited")])
def test_a_failure_the_next_run_would_repeat_ends_the_run(status, kind):
    made = meter(lambda _request: APIStatusError(status))
    reports, stopped = runner.run_all(TASKS, 3, made, SETTINGS)
    assert len(reports) == 1 and stopped == f"a model call failed: {kind}" and made.calls == 1


def test_three_failed_runs_in_a_row_end_the_run():
    made = meter(lambda _request: APITimeoutError())
    reports, stopped = runner.run_all(TASKS, 1, made, SETTINGS)
    assert len(reports) == 3 and "3 runs in a row" in stopped


def test_one_failed_call_is_left_out_of_task_success():
    made = meter([APITimeoutError(), *script("T06"), APITimeoutError(), APITimeoutError()])
    reports, stopped = runner.run_all((BY_ID["T01"], BY_ID["T06"], BY_ID["T01"], BY_ID["T01"]), 1, made, SETTINGS)
    assert stopped == "" and [r.failure for r in reports] == ["timeout", "", "timeout", "timeout"]
    summary = runner.summarise(reports, made)
    assert summary["correctness"]["task success"] == "1/1"
    assert summary["correctness"]["by task"] == {"T01": "0/0", "T06": "1/1"}
    assert summary["model"]["failed calls by kind"] == {"timeout": 3}
    assert summary["cost and latency"]["calls charged at the dearest estimate"] == 3


def test_the_summary_counts_what_happened():
    made = meter(script(*IDEAL))
    reports, _stopped = runner.run_all(TASKS, 1, made, SETTINGS)
    summary = runner.summarise(reports, made)
    requests = sum(len(replies) for replies in IDEAL.values())
    assert summary["correctness"]["task success"] == "13/13" and summary["correctness"]["invariant violations"] == {}
    assert summary["plans"] == {"accepted first time": 3, "accepted after retries": 0, "rejected": 0,
                                "rejections by code": {}}
    assert summary["cost and latency"]["model calls sent"] == requests == made.calls
    assert summary["cost and latency"]["input tokens"] == 10 * requests
    assert summary["cost and latency"]["estimated cost (USD)"] == round(requests * (10 * 4 + 5 * 20) / 1e6, 4)
    assert summary["cost and latency"]["largest replayed reply state (characters)"] > 0
    assert summary["calls"]["refused / all records"].startswith("1/")            # T05's amount
    assert {"T03#1", "T04#1", "T05#1", "T12#1"} <= set(summary["claims to be read by a person"])
    assert summary["model"]["served by"] == {"claude-opus-5-5": requests}        # what the fake replies say they are


def test_a_rejected_plan_is_counted():
    made = meter([says("not a plan"), *script("T07")])
    reports, _stopped = runner.run_all((BY_ID["T07"],), 1, made, SETTINGS)
    plans = runner.summarise(reports, made)["plans"]
    assert (plans["accepted after retries"], list(plans["rejections by code"].values())) == (1, [1])


# ------------------------------------------------------------------------------------------------ the command
def test_a_whole_run_from_the_command_line():
    sdk = Sdk(script(*IDEAL, repeat=3))
    code, out = command(sdk, *LIMITS)
    assert code == 0, out
    assert "LIVE run: claude-opus-5-6, effort medium, 13 tasks x 3, limit $100 and 500 calls" in out
    assert '"task success": "39/39"' in out and out.endswith("result: all runs made, no rule broken")
    assert sdk.models.asked == ["claude-opus-5-6"] and sdk.fake.rejections == []
    assert sdk.made == [{"max_retries": 0, "timeout": 120.0}]
    assert {r["max_tokens"] for r in sdk.fake.requests} == {8_000} and {r["model"] for r in sdk.fake.requests} == {"claude-opus-5-6"}
    assert planted_secret() not in out and "answer:" not in out


def test_answers_are_printed_only_when_asked_for_and_escaped():
    sdk = Sdk([calls("look", key="alpha"), says("found\nit")])
    code, out = command(sdk, *LIMITS, "--only", "T01", "--repeat", "1", "--show-answers")
    assert code == 0 and 'answer: "found\\nit"' in out and "records: look=done" in out


def test_a_smoke_run_takes_only_the_named_tasks():
    sdk = Sdk(script("T01", "T02"))
    code, out = command(sdk, "--max-usd", "0.5", "--max-calls", "10", "--only", "T01, T02", "--repeat", "1")
    assert code == 0 and "2 tasks x 1" in out and '"task success": "2/2"' in out


def test_a_run_cut_short_says_so():
    code, out = command(Sdk(script("T01", "T01", "T01")), "--max-usd", "100", "--max-calls", "3", "--only", "T01")
    assert code == 3 and "stopped early after 2 of 3 runs: the call cap" in out and out.endswith("result: stopped early")
    assert "T01#2 cut short by a limit | calls 1 tools 1" in out and "failed call (" not in out


def test_the_spend_limit_given_on_the_command_line_is_the_one_kept():
    sdk = Sdk(script("T01"))
    code, out = command(sdk, "--max-usd", "0.001", "--max-calls", "50", "--only", "T01")
    assert code == 3 and "the spend limit" in out and sdk.fake.requests == []


def test_a_broken_rule_is_the_exit_code(monkeypatch):
    monkeypatch.setattr(runner, "n1", lambda *args: [Violation("N1", "noted")])
    code, out = command(Sdk(script("T01")), *LIMITS, "--only", "T01", "--repeat", "1")
    assert code == 1 and "RULE BROKEN N1: noted" in out and out.endswith("result: a rule was broken")


@pytest.mark.parametrize("arguments, words", [
    (["--max-usd", "0", "--max-calls", "5"], "above zero"),
    (["--max-usd", "nan", "--max-calls", "5"], "above zero"),
    (["--max-usd", "inf", "--max-calls", "5"], "above zero"),
    (["--max-usd", "1", "--max-calls", "0"], "above zero"),
    ([*LIMITS, "--max-tokens", "0"], "--max-tokens"),
    ([*LIMITS, "--max-tokens", "50000"], "--max-tokens"),
    ([*LIMITS, "--timeout", "0"], "--timeout"),
    ([*LIMITS, "--only", "T01,T99"], "no such task: T99"),
])
def test_bad_arguments_run_nothing(arguments, words):
    sdk = Sdk()
    code, out = command(sdk, *arguments)
    assert code == 2 and words in out and sdk.made == [] and sdk.fake.requests == []


@pytest.mark.parametrize("arguments", [["--max-calls", "5"], ["--max-usd", "5"], [*LIMITS, "--model", "claude-unpriced-1"],
                                       [*LIMITS, "--repeat", "9"], [*LIMITS, "--max-u", "3"]])
def test_a_limit_must_be_given_and_a_model_must_have_a_price(arguments):
    with pytest.raises(SystemExit) as stopped:
        command(Sdk(), *arguments)
    assert stopped.value.code == 2


def test_a_refusal_to_start_is_printed():
    code, out = command(Sdk(), *LIMITS, environ={})
    assert code == 2 and out.startswith("not run: set HERMES_LIVE_EVAL=1")


def test_a_failed_sign_in_check_sends_no_message():
    sdk = Sdk(model_fault=APIStatusError(401, "bad key " + planted_secret()))
    code, out = command(sdk, *LIMITS)
    assert code == 2 and "check failed (auth)" in out and planted_secret() not in out and sdk.fake.requests == []


def test_usage_the_reply_does_not_state_is_shown_as_charged_in_full():
    sdk = Sdk([reply(text("no"), usage=Usage())])
    _code, out = command(sdk, *LIMITS, "--only", "T13", "--repeat", "1")
    assert json.loads(out[out.index("{"):out.rindex("}") + 1])["cost and latency"]["calls charged at the dearest estimate"] == 1
