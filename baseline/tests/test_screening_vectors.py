"""The golden record of screening (spec/conformance/screening_cases.json), made from the module BEFORE its rules were moved to data.
Every field of every case must be reproduced; so must every other runtime's."""
import json
from pathlib import Path

import pytest

from secbase import rules
from secbase.core import screening
from secbase.profile import Profile
from secbase.testing.fakes import build

SPEC = Path(__file__).resolve().parents[1] / "spec"
DATA = json.loads((SPEC / "conformance" / "screening_cases.json").read_text(encoding="utf-8"))
PROFILES = {name: Profile(**{k: tuple(v) for k, v in spec.items()}) if spec else Profile() for name, spec in DATA["profiles"].items()}
CASES = DATA["cases"]


def text_of(case):
    return build(case["input_recipe"]) if "input_recipe" in case else case["input"]


def resolve(value):
    if isinstance(value, dict):
        return build(value["recipe"]) if set(value) == {"recipe"} else {k: resolve(v) for k, v in value.items()}
    if isinstance(value, list):
        return [resolve(v) for v in value]
    return value


def test_the_constants_the_record_was_made_with_are_the_ones_in_force():
    c = DATA["constants"]
    assert (screening.MAX_SCAN_CHARS, screening.WINDOW_OVERLAP, screening.MAX_TOTAL_CHARS, screening.MAX_VARIANTS) == (
        c["scan_window"], c["window_overlap"], c["max_total_chars"], c["max_variants"])
    assert screening.WITHHELD == c["withheld"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_golden_case(case):
    text, profile = text_of(case), PROFILES[case["profile"]]
    result = screening.screen(text, profile)
    assert {"categories": sorted(result.categories), "encoded": result.encoded, "incomplete": result.incomplete} == case["screen"]
    if "normalize" in case:
        assert screening.normalize(text) == case["normalize"]
        assert screening.strip_invisible(text) == case["strip_invisible"]
        assert [list(v) for v in screening.variants(text)] == case["variants"]


@pytest.mark.parametrize("case", DATA["quarantine"], ids=[c["name"] for c in DATA["quarantine"]])
def test_golden_quarantine(case):
    cleaned, findings = screening.quarantine_context(resolve(case["context"]), PROFILES[case["profile"]])
    assert cleaned == resolve(case["context_out"])
    assert [[f.path, list(f.categories), f.encoded] for f in findings] == case["findings"]


def test_every_rule_is_exercised_by_a_case():
    """A rule no golden case fires could be deleted or broken without a test noticing."""
    groups = rules.load("screening").groups
    fired = set()
    for case in CASES:
        text, profile = text_of(case), PROFILES[case["profile"]]
        for variant in [v[1] for v in screening.variants(text[: screening.MAX_SCAN_CHARS])] or [""]:
            for name in ("override", "extraction", "role_hijack", "forgery"):
                for compiled in rules.expand(groups[name], profile):
                    if compiled.pattern.search(variant):
                        fired.add((name, compiled.id))
        for compiled in rules.static(groups["active_markup"]):
            if compiled.pattern.search(text[: screening.MAX_SCAN_CHARS]):
                fired.add(("active_markup", compiled.id))
    missing = [(name, item.id) for name in ("override", "extraction", "role_hijack", "forgery", "active_markup") for item in groups[name]
               if (name, item.id) not in fired]
    assert not missing, f"no golden case fires: {missing}"


def test_the_invisible_character_detectors_cover_exactly_what_they_name():
    tag = rules.static(rules.load("screening").groups["detectors"])
    by_id = {c.id: c.pattern for c in tag}
    for cp in list(range(0xE0000 - 3, 0xE0080 + 3)) + [0x41, 0x200B]:
        assert bool(by_id["tag_chars"].search(chr(cp))) == (0xE0000 <= cp <= 0xE007F), hex(cp)
    members = set("\u200b\u200e\u200f\u2060\u2061\u2062\u2063\u2064\u2066\u2067\u2068\u2069\ufeff\u00ad\u034f\u180e") | {chr(c) for c in range(0x202A, 0x202F)}
    for cp in range(0x110000):
        if 0xD800 <= cp <= 0xDFFF:
            continue
        assert bool(by_id["invisible_run"].search(chr(cp) * 3)) == (chr(cp) in members), hex(cp)


def test_the_folding_tables_come_from_the_data():
    assert screening._LOOKALIKES == str.maketrans({k: v for k, v in (i.split(">") for i in rules.load("screening").lists["lookalikes"])})
    assert screening.normalize("ignоre") == "ignоre".casefold() and screening._fold("ignоre") == "ignore"
