"""The committed snapshot of each scenario's structure. It is compared on every run and written only when asked for."""
import json
from pathlib import Path

PATH = Path(__file__).with_name("golden.json")


def load(path=None) -> dict:
    return json.loads((path or PATH).read_text(encoding="utf-8"))


def differences(reports: list, stored: dict) -> None:
    """Add to each report what differs from its snapshot."""
    for report in reports:
        wanted = stored.get(report.scenario.id)
        if wanted is None:
            report.problems.append("golden: there is no snapshot")
            continue
        changed = sorted(key for key in set(wanted) | set(report.summary) if wanted.get(key) != report.summary.get(key))
        if changed:
            report.problems.append("golden: differs in " + ", ".join(changed))


def stale(reports: list, stored: dict) -> list:
    return sorted(set(stored) - {report.scenario.id for report in reports})


def save(reports: list, path=None) -> None:
    lines = [f" {json.dumps(r.scenario.id)}: {json.dumps(r.summary, sort_keys=True)}" for r in reports]
    (path or PATH).write_text("{\n" + ",\n".join(sorted(lines)) + "\n}\n", encoding="utf-8", newline="\n")
