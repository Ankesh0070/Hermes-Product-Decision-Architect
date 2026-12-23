"""Classification, the reported numbers, the gates and the command line."""
from dataclasses import replace
from types import SimpleNamespace

import pytest
from evals import __main__ as cli
from evals import golden
from evals.fixtures import run_controls
from evals.invariants import Violation
from evals.ledger import Ledger
from evals.metrics import UNCLASSIFIED, classify, gate_failures, reentries_after_raise, summarise
from evals.runner import evaluate
from evals.scenarios import SCENARIOS
from hermes_agent import Stop

BY_ID = {s.id: s for s in SCENARIOS}


def result(stop, detail="", ok=False):
    return SimpleNamespace(stop=stop, detail=detail, ok=ok)


def test_every_way_a_run_can_stop_has_a_category():
    for stop in Stop.ALL:
        detail = "model_failed" if stop == Stop.ERROR else ""
        assert classify(result(stop, detail, ok=stop == Stop.DONE)) != UNCLASSIFIED, stop


@pytest.mark.parametrize("detail, category", [
    ("model_failed", "model_failure"), ("tool_failed", "tool_failure"), ("too_many_failures", "tool_failure"),
    ("bad_turn", "unusable_reply"), ("bad_arguments", "unusable_reply"), ("arguments_too_large", "unusable_reply"),
    ("empty_answer", "unusable_reply"), ("unexpected_tool_call", "unusable_reply")])
def test_each_error_detail(detail, category):
    assert classify(result(Stop.ERROR, detail)) == category


def test_an_answer_with_a_step_left_out_is_not_completed():
    assert classify(result(Stop.DONE, "incomplete", ok=False)) == "incomplete"
    assert classify(result(Stop.DONE, ok=True)) == "completed"


def test_an_unknown_stop_or_detail_is_not_guessed():
    assert classify(result("exploded")) == UNCLASSIFIED
    assert classify(result(Stop.ERROR, "something_new")) == UNCLASSIFIED


def test_reentries_after_a_raise_are_counted_exactly_and_loosely():
    book = Ledger()
    for amount, outcome in ((5, "raised"), (5.0, "returned"), (5, "returned"), (7, "returned")):
        book.enter("charge", {"amount": amount}).outcome = outcome
    assert reentries_after_raise(book.entries, frozenset(), "args") == 1
    assert reentries_after_raise(book.entries, frozenset(), "loose") == 2
    assert reentries_after_raise(book.entries, frozenset({"charge"}), "args") == 0


def test_the_numbers_over_a_few_runs():
    reports = [evaluate(BY_ID[i]) for i in ("G01", "G04", "L03", "K01", "R07", "R10")]
    summary = summarise(reports, run_controls())
    assert summary["correctness"]["scenarios passed"] == "6/6"
    assert summary["correctness"]["task success"] == "4/4"
    assert summary["retry"]["same write entered again after it raised"] == 0
    assert summary["retry"]["equal value, other spelling, entered again (known limit)"] == 1
    assert summary["latency"]["late final answers accepted (known limit)"] == ["L03"]
    assert summary["latency"]["calls started after the budget"] == 0
    assert summary["plans"]["rejections by code"] == {"not_json": 3}
    assert summary["calls"]["refused / all records"] == "1/5"
    assert summary["calls"]["refused as repeat after unknown"] == 1
    assert summary["calls"]["answers withheld / runs reaching an answer"] == "1/5"
    assert summary["claims to be read by a person"] == ["G04", "K01"]
    assert gate_failures(reports, summary) == []


def test_each_gate_fails_the_evaluation():
    good = evaluate(BY_ID["G01"])
    controls = run_controls()

    def failures(report=good, controls=controls):
        return gate_failures([report], summarise([report], controls))

    assert failures() == []
    assert failures(replace(good, problems=["stop: wrong"])) == ["G01: stop: wrong"]
    assert failures(replace(good, violations=[Violation("I3", "x")])) == ["G01: I3 x"]
    assert failures(replace(good, deterministic=False)) == ["G01: differs between runs"]
    assert failures(replace(good, run=replace(good.run, socket_attempts=1))) == ["a socket was asked for"]
    assert failures(replace(good, run=replace(good.run, foreign=["some_sdk"]))) == ["a third-party module was loaded"]
    assert failures(controls=[("blind", "I1", set())]) == ["blind: negative control not caught"]
    assert failures(controls=[("noisy", "", {"I4"})]) == ["noisy: clean control reported"]
    strange = replace(good.run, result=replace(good.run.result, stop=Stop.ERROR, detail="something_new"))
    assert failures(replace(good, run=strange)) == ["G01: unclassified"]


def test_a_run_that_ends_in_another_category_is_reported():
    wrong = replace(BY_ID["G01"], expect=replace(BY_ID["G01"].expect, category="incomplete"))
    assert [p.split(":")[0] for p in evaluate(wrong).problems] == ["category"]


def test_a_wrong_expectation_is_reported():
    wrong = replace(BY_ID["G01"], expect=replace(BY_ID["G01"].expect, records=(("look", 1, "failed"),)))
    report = evaluate(wrong)
    assert [p.split(":")[0] for p in report.problems] == ["records"] and not report.passed


def test_a_write_that_differs_fails_task_success():
    scenario = BY_ID["G02"]
    wrong = replace(scenario, expect=replace(scenario.expect, writes=(("save_note", {"text": "something else"}),)))
    report = evaluate(wrong)
    assert report.run.result.ok and not report.task_succeeded


def test_a_script_that_is_too_short_is_reported():
    report = evaluate(replace(BY_ID["G01"], script=BY_ID["G01"].script[:1]))
    assert "the script ran out" in report.problems


def test_the_command_compares_and_does_not_write(capsys, monkeypatch, tmp_path):
    stored = golden.PATH.read_bytes()
    monkeypatch.setattr(golden, "PATH", tmp_path / "golden.json")
    golden.PATH.write_bytes(stored)
    assert cli.main(["--repeat", "1"]) == 0
    assert "result: passed" in capsys.readouterr().out
    golden.PATH.write_text("{}", encoding="utf-8")
    assert cli.main(["--repeat", "1"]) == 1
    assert golden.PATH.read_text(encoding="utf-8") == "{}"


def test_the_snapshot_is_written_only_on_request_and_only_when_everything_holds(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(golden, "PATH", tmp_path / "golden.json")
    monkeypatch.setattr(cli, "SCENARIOS", (BY_ID["G01"],))
    assert cli.main(["--update-golden"]) == 0
    assert list(golden.load()) == ["G01"]
    wrong = replace(BY_ID["G01"], expect=replace(BY_ID["G01"].expect, ok=False))
    monkeypatch.setattr(cli, "SCENARIOS", (wrong,))
    golden.PATH.write_text("{}", encoding="utf-8")
    assert cli.main(["--update-golden"]) == 1
    assert golden.PATH.read_text(encoding="utf-8") == "{}"
