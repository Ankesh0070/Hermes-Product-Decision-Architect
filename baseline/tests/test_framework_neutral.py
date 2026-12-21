"""The framework knows no project. Names of the projects it was first used on may appear in the changelog (history) and in
`examples/` (demo adapters), nowhere else: not in the engine, not in the spec, not in the documentation of the configuration."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAMES = re.compile(r"circlesup|circles\s?up|hermes|vercel\.app", re.I)
# a platform may be named (a deployment target is part of the vocabulary); a customer or project may not
SCANNED = [*sorted((ROOT / "src").rglob("*.py")), *sorted((ROOT / "spec").rglob("*.json")), ROOT / "docs" / "CONFIG.md"]


def test_the_scan_covers_the_engine_the_spec_and_the_config_docs():
    names = {p.name for p in SCANNED}
    assert {"guard.py", "validate.py", "config.schema.json", "events.schema.json", "config_cases.json", "CONFIG.md"} <= names


def test_no_project_name_in_the_engine_the_spec_or_the_config_docs():
    found = []
    for path in SCANNED:
        text = path.read_text(encoding="utf-8")
        for number, line in enumerate(text.splitlines(), 1):
            if NAMES.search(line):
                found.append(f"{path.relative_to(ROOT)}:{number}")
    assert not found, "project names found in: " + ", ".join(found)
