"""The framework knows no project and no person. Names of the projects it was first used on may appear in `examples/` (demo
adapters) and in the two tests that define what is forbidden; nowhere else in this folder: not in the engine, the spec, the
rules, the corpora, the tests or the documentation."""
import re
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
NAMES = re.compile(r"circlesup|circles\s?up|hermes|almabetter|ankesh|decision[\s_-]architect|vercel\.app", re.I)
# a platform may be named (a deployment target is part of the vocabulary); a customer, a project or a person may not
SUFFIXES = {".py", ".json", ".md", ".toml", ".txt", ".yml", ".yaml", ".cfg"}
EXEMPT = {"tests/test_framework_neutral.py", "tests/test_purity.py"}      # they name what is forbidden
SKIP_DIRS = {"__pycache__", ".pytest_cache", "examples", "build", "dist"}


def scanned():
    for path in sorted(ROOT.rglob("*")):
        rel = path.relative_to(ROOT)
        if not path.is_file() or any(part in SKIP_DIRS or part.endswith(".egg-info") for part in rel.parts):
            continue
        if path.suffix in SUFFIXES or path.name in {"LICENSE", "NOTICE"}:
            if rel.as_posix() not in EXEMPT:
                yield path


def test_the_scan_covers_the_whole_folder():
    names = {p.name for p in scanned()}
    assert {"guard.py", "validate.py", "config.schema.json", "events.schema.json", "config_cases.json", "CONFIG.md", "README.md",
            "CHANGELOG.md", "LICENSE", "pyproject.toml", "test_guard.py"} <= names


def test_no_project_or_person_name_anywhere():
    found = []
    for path in scanned():
        for number, line in enumerate(path.read_text(encoding="utf-8").splitlines(), 1):
            if NAMES.search(line):
                found.append(f"{path.relative_to(ROOT).as_posix()}:{number}")
    assert not found, "names found in: " + ", ".join(found)


def test_the_licence_is_apache_2_unmodified():
    text = (ROOT / "LICENSE").read_text(encoding="utf-8")
    assert "Apache License" in text[:200] and "Version 2.0, January 2004" in text[:300]
    assert "TERMS AND CONDITIONS FOR USE, REPRODUCTION, AND DISTRIBUTION" in text
    for heading in ("1. Definitions.", "2. Grant of Copyright License.", "3. Grant of Patent License.", "4. Redistribution.",
                    "5. Submission of Contributions.", "6. Trademarks.", "7. Disclaimer of Warranty.", "8. Limitation of Liability.",
                    "9. Accepting Warranty or Additional Liability.", "END OF TERMS AND CONDITIONS", "APPENDIX: How to apply the Apache License"):
        assert heading in text, heading
    assert 190 <= len(text.splitlines()) <= 210
