"""`python -m evals` from the agent/ folder: run every scenario and control, print the report, exit 1 if a gate fails.

    --repeat N        runs of each scenario compared with each other (default 3)
    --digest          print one digest of all runs and nothing else (to compare two processes)
    --update-golden   rewrite golden.json from this run; refused while a rule is broken or an expectation is not met
"""
import argparse
import hashlib
import sys

from . import golden
from .fixtures import run_controls
from .metrics import gate_failures, summarise
from .runner import evaluate, fingerprint
from .scenarios import SCENARIOS


def evaluate_all(repeat: int = 3, compare_golden: bool = True) -> tuple:
    """(one Report per scenario, the summary, why it fails)."""
    reports = [evaluate(scenario, repeat) for scenario in SCENARIOS]
    failures = []
    if compare_golden:
        stored = golden.load()
        golden.differences(reports, stored)
        failures += [f"{name}: a snapshot with no scenario" for name in golden.stale(reports, stored)]
    summary = summarise(reports, run_controls())
    return reports, summary, gate_failures(reports, summary) + failures


def digest_of(reports: list) -> str:
    joined = "".join(f"{r.scenario.id}={fingerprint(r.run)}" for r in reports)
    return hashlib.sha256(joined.encode("ascii")).hexdigest()


def render(summary: dict, failures: list) -> str:
    lines = []
    for section, values in summary.items():
        lines.append(section)
        if isinstance(values, dict):
            lines += [f"  {name}: {value}" for name, value in values.items()]
        else:
            lines.append(f"  {values}")
    lines.append("result: " + ("FAILED" if failures else "passed"))
    lines += [f"  {failure}" for failure in failures]
    return "\n".join(lines)


def main(argv=None) -> int:
    parser = argparse.ArgumentParser(prog="python -m evals", description="Offline evaluation of the agent loop.")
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
        golden.save(reports)
        print(f"golden.json written: {len(reports)} scenarios")
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
