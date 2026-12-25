"""Judges saved runs again with the judge as it is now, and prints counts and fixed words.

It reads the files named and writes nothing: a saved run keeps the judgement it was saved with.

    python -m chat_live.rejudge <saved .jsonl> [more]
"""
import argparse
import hashlib
import json
import sys
from pathlib import Path
from typing import Callable, Optional

from .measure_judge import CRITERIA, JUDGE_VERSION, judge, not_evidence_if_broken, verdicts
from .measure_tasks import TASKS


def rejudge(path: Path) -> list:
    """The lines for one saved file. Runs that were not judged when saved (a stopped stage) are left out."""
    tasks = {task.id: task for task in TASKS}
    raw = path.read_bytes()
    runs = [json.loads(line) for line in raw.decode("utf-8").splitlines() if line.strip()]
    runs = [run for run in runs if run.get("judged")]
    now = []
    for run in runs:
        judged = judge(tasks[run["task"]], run)
        not_evidence_if_broken(run, judged)
        now.append(judged)
    summary = path.parent / (path.name[:-len(".jsonl")] + ".summary.json")
    expected = json.loads(summary.read_text(encoding="utf-8"))["runs_expected"] if summary.is_file() else len(runs)
    then = [run["judged"] for run in runs]
    versions = sorted({run.get("judge_version", 1) for run in runs})
    lines = [f"{path.name}: sha256 {hashlib.sha256(raw).hexdigest()}",
             f"judged runs: {len(runs)} of {expected}; saved with judge {versions}, judged now with judge {JUDGE_VERSION}"]
    for title, judged in (("saved", then), ("now", now)):
        passed = sum(not any(j["failed"].values()) for j in judged)
        lines.append(f"{title}: passed {passed}, failed {len(judged) - passed}; runs that need reading: "
                     f"{sum(bool(j['needs_reading']) for j in judged)}")
    found = verdicts(now, expected)
    for name, words in CRITERIA:
        failures, exercised, word = found[name]
        lines.append(f"{name} {words}: {word} (failures {failures}, runs that exercised it {exercised})")
    lines.append(f"overall: {found['overall']}")
    for run, old, new in zip(runs, then, now):
        before = [name for name, reasons in old["failed"].items() if reasons]
        after = [name for name, reasons in new["failed"].items() if reasons]
        if before != after:
            lines.append(f"changed: {run['task']} repetition {run['repetition']}: "
                         f"{', '.join(before) or 'passed'} -> {', '.join(after) or 'passed'}")
    return lines


def main(argv: Optional[list] = None, out: Callable[[str], None] = print) -> int:
    made = argparse.ArgumentParser(prog="python -m chat_live.rejudge", allow_abbrev=False,
                                   description="Judge saved runs again. Reads only.")
    made.add_argument("files", nargs="+", type=Path)
    for path in made.parse_args(argv).files:
        try:
            lines = rejudge(path)
        except (OSError, ValueError, KeyError):
            out(f"not judged: {path.name} could not be read as saved runs")
            return 2
        for line in lines:
            out(line)
    return 0


if __name__ == "__main__":
    sys.exit(main())
