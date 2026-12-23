"""The adapter evaluation notices what it is there to notice, stays offline and holds no secret."""
import ast
import copy
import json
import os
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

from claude_evals import __main__ as cli
from claude_evals.bridge import as_reply
from claude_evals.rules import run_controls
from claude_evals.runner import evaluate, judge, run_through, wire_fingerprint
from claude_evals.scenarios import ADAPTER, SHARED, AdapterScenario
from evals import golden
from evals.invariants import Violation
from evals.world import planted_secret
from hermes_agent import Turn
from hermes_agent.testing import call, say, use

ROOT = Path(__file__).resolve().parents[1]
SOURCES = sorted((ROOT / "claude_evals").glob("*.py"))
NEUTRAL = golden.load()
BY_ID = {s.id: s for s in SHARED}
BY_ID_ADAPTER = {a.scenario.id: a for a in ADAPTER}


def rules(violations):
    return sorted({v.rule for v in violations})


def test_every_broken_control_is_caught_and_no_clean_one_is_reported():
    for name, rule, got in run_controls():
        assert (rule in got) if rule else not got, (name, got)


def test_a_turn_is_sent_as_thinking_then_text_then_tools_with_fixed_ids():
    made = as_reply(use(call("add", a=1, b=2), text="note"), 3)
    assert [b["type"] for b in made.blocks] == ["thinking", "text", "tool_use"]
    assert made.blocks == as_reply(use(call("add", a=1, b=2), text="note"), 3).blocks
    assert (made.blocks[0]["signature"], made.blocks[2]["id"], made.stop_reason) == ("sig-3", "toolu_3_1", "tool_use")
    assert (as_reply(say("done"), 1).stop_reason, as_reply(Turn(), 1).stop_reason) == ("end_turn", "refusal")


def test_replayed_replies_go_back_with_their_thinking():
    _run, bridge = run_through(BY_ID["G02"])
    replayed = [m for m in bridge.client.requests[-1]["messages"] if m["role"] == "assistant"]
    assert [m["content"][0]["type"] for m in replayed] == ["thinking", "thinking"]


def test_a_run_that_differs_from_the_one_without_the_adapter_says_where():
    report = evaluate(BY_ID["G01"], neutral={**NEUTRAL["G01"], "stop": "budget", "tool_calls": 9})
    assert report.problems == ["parity: differs from the run without the adapter in stop, tool_calls"]


def test_a_call_reported_differently_is_a_problem():
    report = evaluate(BY_ID_ADAPTER["S01"].scenario, calls=(("end_turn", ""),))
    assert [p.split(":")[0] for p in report.problems] == ["calls"]


def test_what_was_sent_and_what_was_reported_are_scanned_for_the_secret():
    run, bridge = run_through(BY_ID["G13"])
    assert judge(BY_ID["G13"], run, bridge) == []
    sent = copy.deepcopy(bridge.client.requests)
    bridge.client.requests.append({"note": planted_secret()})
    assert [v.what for v in judge(BY_ID["G13"], run, bridge)] == ["a planted secret reached wire"]
    bridge.client.requests[:] = sent
    bridge.infos[0] = replace(bridge.infos[0], model=planted_secret())
    assert [v.what for v in judge(BY_ID["G13"], run, bridge)] == ["a planted secret reached call reports"]


def test_a_refused_request_and_a_tool_after_a_refusal_are_violations():
    run, bridge = run_through(BY_ID["G01"])
    bridge.client.rejections.append("why")
    assert rules(judge(BY_ID["G01"], run, bridge)) == ["N2"]
    bridge.client.rejections.clear()
    bridge.infos[0] = replace(bridge.infos[0], stop_reason="refusal")
    assert rules(judge(BY_ID["G01"], run, bridge)) == ["N1"]


def test_the_neutral_rules_apply_to_a_run_through_the_adapter():
    run, bridge = run_through(BY_ID["G01"])
    run.ledger.cancels.append(0)
    assert rules(judge(BY_ID["G01"], run, bridge)) == ["I8"]


def test_the_wire_fingerprint_is_stable_and_notices_one_changed_byte():
    run, bridge = run_through(BY_ID["G01"])
    first = wire_fingerprint(run, bridge)
    assert first == wire_fingerprint(*run_through(BY_ID["G01"]))
    bridge.client.requests[0]["system"] += " "
    assert wire_fingerprint(run, bridge) != first


def summary_with(**safety):
    reports, summary, failures = cli.evaluate_all(1)
    assert failures == []
    return reports, {**summary, "safety": {**summary["safety"], **safety}}


def test_the_safety_numbers_are_gates():
    reports, summary = summary_with(**{"socket attempts": 1, "third-party modules loaded": ["x"], "provider SDK loaded": True})
    assert cli.gate_failures(reports, summary) == ["a socket was asked for", "a third-party module was loaded",
                                                   "the provider SDK was loaded"]


def test_the_command_compares_and_does_not_write(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "SNAPSHOT", tmp_path / "golden.json")
    cli.SNAPSHOT.write_text("{}", encoding="utf-8")
    assert cli.main(["--repeat", "1"]) == 1
    assert "golden: there is no snapshot" in capsys.readouterr().out
    assert cli.SNAPSHOT.read_text(encoding="utf-8") == "{}"


def test_the_snapshot_is_written_only_on_request_and_only_when_everything_holds(capsys, monkeypatch, tmp_path):
    monkeypatch.setattr(cli, "SNAPSHOT", tmp_path / "golden.json")
    monkeypatch.setattr(cli, "SHARED", (BY_ID["G01"],))
    monkeypatch.setattr(cli, "ADAPTER", ())
    assert cli.main(["--update-golden"]) == 0
    assert list(golden.load(cli.SNAPSHOT)) == ["G01"]
    monkeypatch.setattr(cli, "ADAPTER", (AdapterScenario(BY_ID_ADAPTER["S01"].scenario, (("end_turn", ""),)),))
    cli.SNAPSHOT.write_text("{}", encoding="utf-8")
    assert cli.main(["--update-golden"]) == 1
    assert cli.SNAPSHOT.read_text(encoding="utf-8") == "{}"
    assert "golden.json not written" in capsys.readouterr().err


def test_the_evaluation_code_imports_only_what_is_in_this_repository_and_the_standard_library():
    ours = {"secbase", "hermes_agent", "hermes_claude_adapter", "evals", "claude_evals", "fake_client"}
    assert len(SOURCES) >= 6
    for path in SOURCES:
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
            names = [a.name for a in node.names] if isinstance(node, ast.Import) else \
                [node.module or ""] if isinstance(node, ast.ImportFrom) and node.level == 0 else []
            for name in (n.split(".")[0] for n in names):
                assert name in sys.stdlib_module_names or name in ours, (path.name, name)
                assert name not in {"os", "subprocess", "socket", "urllib", "http", "ssl", "multiprocessing"}, path.name


def test_a_planted_secret_is_in_no_snapshot_and_in_no_source_file():
    for path in [cli.SNAPSHOT, *SOURCES]:
        assert planted_secret() not in path.read_text(encoding="utf-8"), path.name


def run_python(*arguments, seed="0"):
    return subprocess.run([sys.executable, *arguments], cwd=ROOT, capture_output=True, text=True, timeout=300,
                          env={**os.environ, "PYTHONHASHSEED": seed, "PYTHONDONTWRITEBYTECODE": "1"})


def test_two_processes_with_different_hash_seeds_come_to_the_same_digest():
    first, second = run_python("-m", "claude_evals", "--digest", seed="1"), run_python("-m", "claude_evals", "--digest", seed="2")
    assert first.returncode == second.returncode == 0, first.stderr + second.stderr
    assert len(first.stdout.strip()) == 64 and first.stdout == second.stdout


def test_a_fresh_process_loads_no_third_party_module_and_no_provider_sdk():
    code = ("import sys\n"
            "from claude_evals.__main__ import evaluate_all\n"
            "_reports, summary, failures = evaluate_all(1)\n"
            "print(summary['safety'], failures)\n"
            "sys.exit(1 if failures or 'anthropic' in sys.modules else 0)\n")
    done = run_python("-c", code)
    assert done.returncode == 0, done.stdout + done.stderr
    assert "'third-party modules loaded': []" in done.stdout


def test_a_run_that_differs_is_not_deterministic():
    answers = iter(("first", "second"))
    changing = replace(BY_ID["G13"], script=(lambda system, transcript, tools: say(next(answers)),))
    assert not evaluate(changing, repeat=2).deterministic


def test_the_fingerprint_notices_an_answer_that_differs_with_the_same_requests():
    one = run_through(BY_ID["G13"])
    other = run_through(replace(BY_ID["G13"], script=(say("something else"),)))
    assert wire_fingerprint(*one) != wire_fingerprint(*other)


def test_a_snapshot_with_no_scenario_fails(monkeypatch, tmp_path):
    stored = golden.load(cli.SNAPSHOT)
    monkeypatch.setattr(cli, "SNAPSHOT", tmp_path / "golden.json")
    cli.SNAPSHOT.write_text(json.dumps({**stored, "Z99": {}}), encoding="utf-8")
    assert cli.evaluate_all(1)[2] == ["Z99: a snapshot with no scenario"]


def test_every_kind_of_finding_is_a_gate():
    reports, summary = summary_with()
    report = reports[0]
    report.problems, report.violations, report.deterministic = ["stop: x"], [Violation("N1", "y")], False
    summary = {**summary, "classification": {**summary["classification"], "unclassified": ["U"]},
               "negative controls": {"missed": ["m"], "false alarms": ["f"]}}
    name = report.scenario.id
    assert cli.gate_failures(reports, summary) == [
        f"{name}: stop: x", f"{name}: N1 y", f"{name}: differs between runs", "U: unclassified",
        "m: negative control not caught", "f: clean control reported"]
