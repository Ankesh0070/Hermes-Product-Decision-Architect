"""The repository hygiene check stops a Groq or Google key from being committed. Keys here are assembled at run time."""
import importlib.util
import shutil
from pathlib import Path

import pytest
from secbase.testing.fakes import build

SCRIPT = Path(__file__).resolve().parents[3] / "scripts" / "check_repo_hygiene.py"
if not SCRIPT.is_file():
    pytest.skip("not run from a checkout of the repository", allow_module_level=True)
_spec = importlib.util.spec_from_file_location("check_repo_hygiene", SCRIPT)
hygiene = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(hygiene)

GROQ_KEY = build(["gs", "k_", {"repeat": ["Q7", 26]}])
GOOGLE_KEY = build(["AI", "za", {"repeat": ["Q7", 17]}, "x"])
GOOGLE_AUTH_KEY = build(["A", "Q.", {"repeat": ["Ab8x", 12]}])
PLAIN = build([{"repeat": ["q", 24]}])                                 # no provider's shape


def rules(line: str) -> set:
    return {rule for rule, _number in hygiene.find_secrets(line)}


@pytest.mark.parametrize("key, rule", [(GROQ_KEY, "Groq API key"), (GOOGLE_KEY, "Google API key")], ids=["groq", "google"])
def test_a_key_anywhere_in_a_line_is_found(key, rule):
    for line in (key, f"value = '{key}'", f"see {key} here", f"x{key}"):
        assert rule in rules(line)


def test_a_google_auth_key_is_found():
    for line in (GOOGLE_AUTH_KEY, f"value = '{GOOGLE_AUTH_KEY}'", f"see {GOOGLE_AUTH_KEY} here"):
        assert "Google API key" in rules(line)


@pytest.mark.parametrize("name", ["GROQ_API_KEY", "GEMINI_API_KEY", "GOOGLE_API_KEY"])
def test_any_value_assigned_to_a_key_variable_is_found(name):
    assert "key assigned in a config line" in rules(name + "=" + PLAIN)


@pytest.mark.parametrize("line", ["GROQ_API_KEY=", "GEMINI_API_KEY=   # your key", "GOOGLE_API_KEY=${GOOGLE_API_KEY}",
                                  "GROQ_API_KEY=<paste key>", 'key_variable="GROQ_API_KEY"', 'os.environ["GEMINI_API_KEY"]',
                                  "gsk_short", "AIza is a prefix",
                                  "see the FAQ.and-its-very-long-section-anchor-name", "AQ.short"])
def test_placeholders_and_names_are_not_flagged(line):
    assert rules(line) == set()
