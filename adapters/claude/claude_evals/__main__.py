"""`python -m claude_evals` from adapters/claude/: run every scenario through the adapter, print the report, exit 1 on a failure.

    --repeat N        runs of each scenario compared with each other (default 3)
    --digest          print one digest of all runs and nothing else (to compare two processes)
    --update-golden   rewrite claude_evals/golden.json from this run; refused while anything fails
"""
import argparse
import hashlib
import sys
from pathlib import Path

from evals import golden
from evals.__main__ import render
from evals.metrics import UNCLASSIFIED, classify
from evals.safety import foreign_modules

from .rules import run_controls
from .runner import evaluate, wire_fingerprint
from .scenarios import ADAPTER, EXCLUDED, SHARED

SNAPSHOT = Path(__file__).with_name("golden.json")
OURS = {"hermes_claude_adapter", "claude_evals", "fake_client"}


def evaluate_all(repeat: int = 3, compare_golden: bool = True) -> tuple:
    """(one Report per scenario, the summary, why it fails)."""
    before = set(sys.modules)
    neutral = golden.load()                                     # the neutral harness's snapshots: what parity is against
    reports = [evaluate(s, neutral=neutral.get(s.id, {}), repeat=repeat) for s in SHARED]
    reports += [evaluate(a.scenario, calls=a.calls, repeat=repeat) for a in ADAPTER]
    stale: list = []
    if compare_golden:
        stored = golden.load(SNAPSHOT)
        golden.differences(reports, stored)
        stale = golden.stale(reports, stored)
    summary = summarise(reports, run_controls(), foreign_modules(before, set(sys.modules)))
    failures = gate_failures(reports, summary) + [f"{name}: a snapshot with no scenario" for name in stale]
    return reports, summary, failures


def _count(words: list) -> dict:
    return {word: words.count(word) for word in sorted(set(words))}


def summarise(reports: list, controls: list, loaded: list) -> dict:
    shared = [r for r in reports if r.scenario.id in {s.id for s in SHARED}]
    infos = [info for r in reports for info in r.bridge.infos]
    violations: list = [v.rule for r in reports for v in r.violations]
    return {
        "correctness": {
            "scenarios passed": f"{sum(r.passed for r in reports)}/{len(reports)}",
            "invariant violations": _count(violations),
        },
        "parity": {
            "same as the run without the adapter": f"{sum(not any(p.startswith('parity') for p in r.problems) for r in shared)}"
                                                   f"/{len(shared)}",
            "not replayed": dict(EXCLUDED),
        },
        "determinism": {"scenarios that differed between runs": [r.scenario.id for r in reports if not r.deterministic]},
        "classification": {
            "mismatches": [r.scenario.id for r in reports if classify(r.run.result) != r.scenario.expect.category],
            "unclassified": [r.scenario.id for r in reports if classify(r.run.result) == UNCLASSIFIED],
            "stop reasons": _count([info.stop_reason for info in infos if info.stop_reason]),
            "failure kinds": _count([info.error_kind for info in infos if info.error_kind]),
        },
        "wire": {"requests sent": sum(len(r.bridge.client.requests) for r in reports),
                 "refused by the fake client": violations.count("N2")},
        "safety": {
            "planted secret leaks": violations.count("I5"),
            "socket attempts": sum(r.run.socket_attempts for r in reports),
            "third-party modules loaded": sorted(set(loaded) - OURS),
            "provider SDK loaded": "anthropic" in sys.modules,
        },
        "negative controls": {
            "caught": f"{sum(bool(rule) and rule in got for _n, rule, got in controls)}/{sum(bool(r) for _n, r, _g in controls)}",
            "missed": [name for name, rule, got in controls if rule and rule not in got],
            "false alarms": [name for name, rule, got in controls if not rule and got],
        },
    }


def gate_failures(reports: list, summary: dict) -> list:
    failures = [f"{r.scenario.id}: {problem}" for r in reports for problem in r.problems]
    failures += [f"{r.scenario.id}: {v.rule} {v.what}" for r in reports for v in r.violations]
    failures += [f"{r.scenario.id}: differs between runs" for r in reports if not r.deterministic]
    failures += [f"{name}: unclassified" for name in summary["classification"]["unclassified"]]
    failures += [f"{name}: negative control not caught" for name in summary["negative controls"]["missed"]]
    failures += [f"{name}: clean control reported" for name in summary["negative controls"]["false alarms"]]
    safety = summary["safety"]
    if safety["socket attempts"]:
        failures.append("a socket was asked for")
    if safety["third-party modules loaded"]:
        failures.append("a third-party module was loaded")
    if safety["provider SDK loaded"]:
        failures.append("the provider SDK was loaded")
    return failures


def digest_of(reports: list) -> str:
    joined = "".join(f"{r.scenario.id}={wire_fingerprint(r.run, r.bridge)}" for r in reports)
    return hashlib.sha256(joined.encode("ascii")).hexdigest()


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m claude_evals",
                                     description="The offline evaluation, replayed through the adapter and a fake client.")
    parser.add_argument("--repeat", type=int, default=3)
    parser.add_argument("--digest", action="store_true")
    parser.add_argument("--update-golden", action="store_true")
    args = parser.parse_args(argv)
    if args.repeat < 1:
        parser.error("--repeat must be at least 1")
    if args.digest:
        print(digest_of(evaluate_all(1, compare_golden=False)[0]))
        return 0
    reports, summary, failures = evaluate_all(args.repeat, compare_golden=not args.update_golden)
    print(render(summary, failures))
    if args.update_golden:
        if failures:
            print("golden.json not written", file=sys.stderr)
            return 1
        golden.save(reports, SNAPSHOT)
        print(f"golden.json written: {len(reports)} scenarios")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
