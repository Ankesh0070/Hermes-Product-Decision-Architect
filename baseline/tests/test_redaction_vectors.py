"""The golden record of the redaction rules (spec/conformance/redaction_cases.json), made from the rules BEFORE they were moved to
data. Every field of every case must be reproduced; so must every other runtime's."""
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

from secbase.core import redaction
from secbase.profile import Profile
from secbase.testing.fakes import build, expand, load_fakes

SPEC = Path(__file__).resolve().parents[1] / "spec"
DATA = json.loads((SPEC / "conformance" / "redaction_cases.json").read_text(encoding="utf-8"))
FAKES = load_fakes(SPEC / "fakes.json")
PROFILES = {name: Profile(**{k: tuple(v) for k, v in spec.items()}) if spec else Profile() for name, spec in DATA["profiles"].items()}
CASES = DATA["cases"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_golden_case(case):
    text, profile = expand(case["input"], FAKES), PROFILES[case["profile"]]
    for mode, business in (("full", False), ("business", True)):
        assert redaction.redact_secrets(text, business_text=business, profile=profile) == expand(case["redact_secrets"][mode], FAKES), mode
        assert redaction.secret_kinds(text, business_text=business, profile=profile) == case["secret_kinds"][mode], mode
    assert redaction.redact_internal(text, profile=profile) == expand(case["redact_internal"], FAKES)
    assert redaction.may_contain_secret(text, profile) == case["may_contain_secret"]


def test_every_secret_rule_is_exercised_by_a_case():
    fired = {kind for c in CASES for kind in c["secret_kinds"]["full"]}
    names = {r.name for r in redaction._BASE_SECRET_RULES} | {"project_key"}
    assert names <= fired, f"no golden case fires: {sorted(names - fired)}"


def test_every_internal_rule_is_exercised_by_a_case():
    seen = set()
    for c in CASES:
        text, profile = expand(c["input"], FAKES), PROFILES[c["profile"]]
        for rule in redaction.internal_rules(profile):
            if rule.pattern.search(text):
                seen.add(rule.name)
    names = {r.name for r in redaction.internal_rules(PROFILES["custom"])}
    assert names <= seen, f"no golden case fires: {sorted(names - seen)}"


def test_the_files_hold_no_whole_secret():
    """The recipes are fragments and the cases name them: neither file may contain a built secret."""
    text = (SPEC / "fakes.json").read_text(encoding="utf-8") + (SPEC / "conformance" / "redaction_cases.json").read_text(encoding="utf-8")
    for name, value in FAKES.items():
        if len(value) >= 12:
            assert value not in text, name


def test_recipes_are_restricted_to_fragments_and_repeats():
    assert build(["a", {"repeat": ["b", 3]}, "c"]) == "abbbc"
    for bad in ([1], [{"repeat": ["b"]}], [{"repeat": ["b", -1]}], [{"repeat": ["b", 99999]}], [{"other": 1}], [["x"]]):
        with pytest.raises(ValueError):
            build(bad)
    with pytest.raises(KeyError):
        expand("{{fake:no_such}}", FAKES)


def test_the_whole_folder_passes_the_package_own_secret_check(tmp_path):
    """CI runs `secbase check` over this folder. The check reads the files git tracks, so a new file nobody has added yet would slip
    past it on a developer's machine and fail in CI: run it on a copy that is not a git checkout, where it walks every file."""
    root = Path(__file__).resolve().parents[1]
    copy = tmp_path / "folder"
    shutil.copytree(root, copy, ignore=shutil.ignore_patterns("__pycache__", ".pytest_cache", "build", "dist", "*.egg-info", ".git"))
    env = dict(os.environ, PYTHONPATH=str(root / "src"))
    result = subprocess.run([sys.executable, "-m", "secbase", "check", str(copy), "--strict"], capture_output=True, text=True, env=env)
    assert result.returncode == 0, result.stdout + result.stderr
    assert "file(s)" in result.stdout and int(result.stdout.rsplit(" in ", 1)[1].split()[0]) >= 100, result.stdout
