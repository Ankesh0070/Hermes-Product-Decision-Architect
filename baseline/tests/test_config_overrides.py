"""The override catalogue: the only ways a configuration may be weaker than the secure default. Every entry needs a rule in the
validator, a conformance case in both directions, and a row in the documentation."""
import json
import re
from datetime import date
from pathlib import Path

import pytest

from secbase.config import OVERRIDE_CATALOGUE, parse_config, validate_config

ROOT = Path(__file__).resolve().parents[1]
CASES = json.loads((ROOT / "spec" / "conformance" / "config_cases.json").read_text(encoding="utf-8"))["cases"]
TODAY = date(2026, 12, 21)
VALIDATE_SOURCE = (ROOT / "src" / "secbase" / "config" / "validate.py").read_text(encoding="utf-8")


def used_in_validator():
    return set(re.findall(r'weakened\.append\(\(\s*"([a-z_.]+)"', VALIDATE_SOURCE))


def test_the_validator_and_the_catalogue_list_the_same_overrides():
    assert used_in_validator() == set(OVERRIDE_CATALOGUE)


@pytest.mark.parametrize("override_id", sorted(OVERRIDE_CATALOGUE))
def test_every_override_has_a_case_that_needs_it_and_a_case_that_accepts_it(override_id):
    refused = False
    accepted = False
    for case in CASES:
        declared = {o["id"] for o in case["config"].get("overrides", [])} if isinstance(case["config"], dict) else set()
        if override_id in declared and not case["errors"] and not case["warnings"]:
            accepted = True
        if "needs_override" in case["errors"] and override_id not in declared:
            issues = validate_config(case["config"], today=date.fromisoformat(case["today"]))
            if any(i.code == "needs_override" and f"'{override_id}'" in i.message for i in issues):
                refused = True
    assert refused, f"no conformance case shows that '{override_id}' is refused without an override"
    assert accepted, f"no conformance case shows that '{override_id}' is accepted with one"


def test_every_override_is_documented():
    text = (ROOT / "docs" / "CONFIG.md").read_text(encoding="utf-8")
    for override_id in OVERRIDE_CATALOGUE:
        assert f"`{override_id}`" in text, f"{override_id} is not in docs/CONFIG.md"


def test_an_override_does_not_work_for_another_setting():
    data = {"version": 1, "project": {"name": "shop-api", "kind": "api", "level": "L0"}, "limits": {"rate_read_per_min": 0},
            "overrides": [{"id": "limits.large_body", "reason": "documented for the audit trail", "owner": "platform-team", "expires": "2027-01-10"}]}
    codes = {i.code for i in validate_config(data, today=TODAY)}
    assert "needs_override" in codes and "unused_override" in codes


def test_limits_of_override_life_depend_on_the_environment():
    def case(environment, expires):
        return {"version": 1, "project": {"name": "shop-api", "kind": "api", "level": "L0", "environment": environment},
                "limits": {"rate_read_per_min": 0},
                "overrides": [{"id": "rate.unlimited", "reason": "documented for the audit trail", "owner": "platform-team", "expires": expires}]}
    assert not [i for i in validate_config(case("development", "2027-10-01"), today=TODAY) if i.level == "error"]
    assert [i.code for i in validate_config(case("production", "2027-10-01"), today=TODAY) if i.level == "error"] == ["override_too_long"]
    assert not [i for i in validate_config(case("production", "2027-03-01"), today=TODAY) if i.level == "error"]
    assert [i.code for i in validate_config(case("staging", "2027-10-01"), today=TODAY) if i.level == "error"] == ["override_too_long"]


def test_today_is_the_last_valid_day():
    data = {"version": 1, "project": {"name": "shop-api", "kind": "api", "level": "L0"}, "limits": {"rate_read_per_min": 0},
            "overrides": [{"id": "rate.unlimited", "reason": "documented for the audit trail", "owner": "platform-team", "expires": "2026-12-21"}]}
    codes = {i.code for i in validate_config(data, today=date(2026, 12, 21))}
    assert "override_expired" not in codes and "override_expiring" in codes
    assert "override_expired" in {i.code for i in validate_config(data, today=date(2026, 12, 22))}


def test_a_config_with_overrides_still_builds_and_keeps_them():
    data = {"version": 1, "project": {"name": "shop-api", "kind": "api", "level": "L0"}, "limits": {"rate_read_per_min": 0},
            "overrides": [{"id": "rate.unlimited", "reason": "documented for the audit trail", "owner": "platform-team", "expires": "2027-01-10"}]}
    cfg = parse_config(data, today=TODAY)
    assert [(o.id, o.expires) for o in cfg.overrides] == [("rate.unlimited", date(2027, 1, 10))]
    assert cfg.expired_overrides(date(2027, 1, 11)) == cfg.overrides
    assert cfg.expired_overrides(date(2027, 1, 10)) == ()
