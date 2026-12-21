"""The configuration: what is accepted, what is refused, and that the JSON Schema and the validator never disagree."""
import json
from datetime import date
from pathlib import Path

import pytest

from secbase.config import ConfigError, PRESETS, parse_config, preset, read_json, validate_config
from secbase.config import validate as v
from secbase.profile import DEFAULT

jsonschema = pytest.importorskip("jsonschema")

SPEC = Path(__file__).resolve().parents[1] / "spec"
CASES = json.loads((SPEC / "conformance" / "config_cases.json").read_text(encoding="utf-8"))["cases"]
SCHEMA = json.loads((SPEC / "config.schema.json").read_text(encoding="utf-8"))
SCHEMA_VALIDATOR = jsonschema.Draft202012Validator(SCHEMA)
TODAY = date(2026, 12, 21)


def codes(issues, level):
    return sorted({i.code for i in issues if i.level == level})


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_conformance_case(case):
    issues = validate_config(case["config"], today=date.fromisoformat(case["today"]))
    assert codes(issues, "error") == case["errors"]
    assert codes(issues, "warning") == case["warnings"]


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_json_schema_agrees_with_the_validator(case):
    """The schema may accept a file the validator refuses (cross-setting rules), never the other way round."""
    schema_ok = SCHEMA_VALIDATOR.is_valid(case["config"])
    assert schema_ok == case["schema"], f"{case['name']}: the 'schema' flag in the case file is wrong"
    if not case["errors"]:
        assert schema_ok, "a file the validator accepts must satisfy the schema"
    if not schema_ok:
        assert case["errors"], "a file the schema rejects must be refused by the validator too"


def test_case_names_are_unique_and_cover_every_error_code():
    names = [c["name"] for c in CASES]
    assert len(names) == len(set(names))
    seen = {code for c in CASES for code in c["errors"] + c["warnings"]}
    expected = {"wrong_type", "bad_value", "missing_key", "unknown_key", "duplicate", "unknown_role", "needs_override", "unknown_override",
                "override_expired", "override_too_long", "override_expiring", "unused_override", "invalid_date", "level_too_low",
                "not_allowed_for_kind", "tenant_key_missing", "tenant_scoped_needs_principal", "invalid_pattern", "invalid_vocabulary"}
    assert expected <= seen, f"no conformance case for: {sorted(expected - seen)}"


# -------------------------------------------------------------------------------------------------- presets and defaults
@pytest.mark.parametrize("kind", sorted(PRESETS))
def test_every_preset_is_valid_and_builds(kind):
    data = preset(kind, "demo-app")
    assert validate_config(data, today=TODAY) == []
    assert SCHEMA_VALIDATOR.is_valid(data)
    cfg = parse_config(data, today=TODAY)
    assert (cfg.kind, cfg.name) == (kind, "demo-app")


def test_preset_returns_a_fresh_copy():
    a = preset("api")
    a["routes"].append({"match": "GET /x", "access": "public"})
    assert len(preset("api")["routes"]) == 1


def test_presets_start_closed():
    for kind in PRESETS:
        table = parse_config(preset(kind), today=TODAY).route_table()
        assert set(table) <= {("GET", "/health")}
        assert all(access == "public" for access in table.values())


def test_a_minimal_file_gets_the_secure_defaults():
    cfg = parse_config({"version": 1, "project": {"name": "tiny-app", "kind": "web", "level": "L0"}}, today=TODAY)
    assert cfg.limits.body_bytes == 256 * 1024
    assert (cfg.limits.rate_read_per_min, cfg.limits.rate_write_per_min) == (120, 30)
    assert (cfg.limits.probe_per_min, cfg.limits.auth_failures_per_min) == (8, 20)
    assert cfg.require_citations is True and cfg.strict_leaks is True
    assert cfg.sinks == ("logging",)
    assert (cfg.target, cfg.rate_store, cfg.environment) == ("generic", "memory", "development")
    assert cfg.profile == DEFAULT
    assert cfg.route_table() == {}                       # nothing listed: everything is refused


def test_vocabulary_becomes_the_profile():
    cfg = parse_config({"version": 1, "project": {"name": "shop-api", "kind": "api", "level": "L0"},
                        "vocabulary": {"key_prefixes": ["shk_"], "field_limits": {"note": 200}, "list_limits": {"tags": {"items": 5, "chars": 40}},
                                       "default_field_limit": 900, "marker_prefix": "SHOP"}}, today=TODAY)
    assert cfg.profile.key_prefixes == ("shk_",)
    assert cfg.profile.field_limits == (("note", 200),)
    assert cfg.profile.list_limits == (("tags", 5, 40),)
    assert (cfg.profile.default_field_limit, cfg.profile.marker_prefix) == (900, "SHOP")


def test_tool_arguments_become_params():
    cfg = parse_config({"version": 1, "project": {"name": "shop-api", "kind": "agent", "level": "L1"}, "auth": {"roles": ["member"]},
                        "tools": [{"name": "lookup", "access": "role:member",
                                   "args": {"id": {"kind": "uuid"}, "mode": {"kind": "enum", "choices": ["a", "b"], "required": False},
                                            "site": {"kind": "url", "hosts": ["example.org"]}}}]}, today=TODAY)
    params = dict(cfg.tool("lookup").params)
    assert params["id"].kind == "str" and params["id"].max_len == 36 and params["id"].required is True
    assert params["mode"].choices == ("a", "b") and params["mode"].required is False
    assert params["site"].hosts == ("example.org",) and params["site"].schemes == ("https",)
    assert cfg.tool("missing") is None


def test_warnings_are_kept_on_the_config():
    data = preset("api")
    data["overrides"] = [{"id": "rate.unlimited", "reason": "documented for the audit trail", "owner": "platform-team", "expires": "2027-01-10"}]
    cfg = parse_config(data, today=TODAY)
    assert [w.code for w in cfg.warnings] == ["unused_override"]


# -------------------------------------------------------------------------------------------------- refusing a bad file
def test_parse_config_raises_with_every_issue_and_no_values():
    data = preset("api")
    data["limts"] = {}
    data["limits"] = {"body_bytes": "not-a-number-SECRETVALUE"}
    with pytest.raises(ConfigError) as caught:
        parse_config(data, today=TODAY)
    text = str(caught.value) + " ".join(i.render() for i in caught.value.issues)
    assert {"unknown_key", "wrong_type"} <= {i.code for i in caught.value.issues}
    assert "SECRETVALUE" not in text


def test_validate_never_raises_on_odd_input():
    for odd in (None, 5, "text", [], [1, 2], {"version": None}, {"version": 1, "project": []}, {"version": 1, "project": {"name": 3}},
                {"version": 1, "project": {"name": "ok-app", "kind": "api", "level": "L0"}, "routes": {}},
                {"version": 1, "project": {"name": "ok-app", "kind": "api", "level": "L0"}, "tools": [None, 3, []]},
                {"version": 1, "project": {"name": "ok-app", "kind": "api", "level": "L0"}, "overrides": [None, "x", {"id": 3}]},
                {"version": 1, "project": {"name": "ok-app", "kind": "api", "level": "L0"}, "vocabulary": {"field_limits": []}}):
        issues = validate_config(odd, today=TODAY)
        assert any(i.level == "error" for i in issues), odd


def test_boolean_is_not_a_number_anywhere():
    data = preset("api")
    data["limits"] = {"body_bytes": True}
    assert "wrong_type" in codes(validate_config(data, today=TODAY), "error")
    data = preset("api")
    data["version"] = True
    assert "wrong_type" in codes(validate_config(data, today=TODAY), "error")


def test_unknown_key_message_suggests_the_right_one():
    data = preset("api")
    data["limits"] = {"rate_write_per_mnt": 5}
    message = next(i.message for i in validate_config(data, today=TODAY) if i.code == "unknown_key")
    assert "rate_write_per_min" in message


def test_every_documented_setting_is_in_the_schema_and_the_validator():
    props = SCHEMA["properties"]
    assert set(props) == set(v.TOP_KEYS)
    assert set(props["project"]["properties"]) == set(v.PROJECT_KEYS)
    assert set(props["vocabulary"]["properties"]) == set(v.VOCAB_KEYS)
    assert set(props["limits"]["properties"]) == set(v.LIMIT_BOUNDS)
    assert set(props["deployment"]["properties"]) == set(v.DEFAULTS["deployment"])
    assert set(props["rag"]["properties"]) == set(v.DEFAULTS["rag"])
    assert set(props["project"]["properties"]["kind"]["enum"]) == set(v.KINDS)
    assert set(props["deployment"]["properties"]["target"]["enum"]) == set(v.TARGETS)
    assert set(SCHEMA["$defs"]["param"]["properties"]["kind"]["enum"]) == set(v.PARAM_KINDS)


# -------------------------------------------------------------------------------------------------- reading the file
def write(tmp_path, text, name="c.json", binary=False):
    p = tmp_path / name
    p.write_bytes(text if binary else text.encode("utf-8"))
    return p


def test_load_a_good_file(tmp_path):
    from secbase.config import load_config
    p = write(tmp_path, json.dumps(preset("api")))
    assert load_config(p, today=TODAY).kind == "api"


def test_a_utf8_bom_is_accepted(tmp_path):
    p = write(tmp_path, b"\xef\xbb\xbf" + json.dumps(preset("api")).encode(), binary=True)
    assert read_json(p)["version"] == 1


@pytest.mark.parametrize("text,code", [
    ('{"version": 1, "version": 1}', "invalid_json"),                 # a duplicate key: the later one would silently win
    ('{"version": NaN}', "invalid_json"),
    ('{"version": 1,}', "invalid_json"),
    ("", "invalid_json"),
])
def test_unacceptable_json_is_refused(tmp_path, text, code):
    with pytest.raises(ConfigError) as caught:
        read_json(write(tmp_path, text))
    assert caught.value.issues[0].code == code


def test_unreadable_and_oversized_files_are_refused(tmp_path):
    with pytest.raises(ConfigError) as caught:
        read_json(tmp_path / "missing.json")
    assert caught.value.issues[0].code == "unreadable"
    with pytest.raises(ConfigError) as caught:
        read_json(write(tmp_path, b"\xff\xfe\x00bad", binary=True))
    assert caught.value.issues[0].code == "unreadable"
    with pytest.raises(ConfigError) as caught:
        read_json(write(tmp_path, '{"x": "' + "a" * 300_000 + '"}'))
    assert caught.value.issues[0].code == "file_too_large"


def test_nesting_attack_does_not_crash(tmp_path):
    deep = "[" * 5000 + "]" * 5000
    try:
        data = read_json(write(tmp_path, deep))
    except ConfigError:
        return                                                     # refused cleanly
    assert any(i.level == "error" for i in validate_config(data, today=TODAY))
