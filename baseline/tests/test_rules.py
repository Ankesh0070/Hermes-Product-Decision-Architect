"""The rule files: their shape, their manifest, the version policy, and the loader that refuses anything it cannot trust."""
import copy
import hashlib
import importlib.util
import json
import re
import subprocess
import sys
from pathlib import Path

import pytest

from secbase import rules
from secbase.profile import DEFAULT, Profile

ROOT = Path(__file__).resolve().parents[1]
SPEC_RULES = ROOT / "spec" / "rules"
COPY = ROOT / "src" / "secbase" / "rules_data"
RULE_FILES = sorted(p for p in SPEC_RULES.glob("*.json") if p.name not in ("MANIFEST.json", "rules.schema.json"))


def load_tool():
    spec = importlib.util.spec_from_file_location("sync_spec_under_test", ROOT / "tools" / "sync_spec.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def raw(path):
    return json.loads(path.read_text(encoding="utf-8"))


# -------------------------------------------------------------------------------------------------- shape
@pytest.mark.parametrize("path", RULE_FILES, ids=lambda p: p.name)
def test_rule_files_satisfy_the_json_schema(path):
    jsonschema = pytest.importorskip("jsonschema")
    schema = raw(SPEC_RULES / "rules.schema.json")
    jsonschema.Draft202012Validator.check_schema(schema)
    errors = list(jsonschema.Draft202012Validator(schema).iter_errors(raw(path)))
    assert not errors, errors[:2]


@pytest.mark.parametrize("path", RULE_FILES, ids=lambda p: p.name)
def test_the_loader_accepts_every_rule_file_and_ids_are_unique(path):
    rf = rules.load(path.stem)
    ids = [item.id for items in rf.groups.values() for item in items]
    assert len(ids) == len(set(ids))
    assert rf.name == path.stem


@pytest.mark.parametrize("path", RULE_FILES, ids=lambda p: p.name)
def test_every_rule_pattern_compiles_and_is_portable(path):
    """The lint: syntax that has no JavaScript equivalent is refused, because the rules never change to suit an adapter."""
    banned = {r"\(\?P[<=>]": "named group (?P", r"\\A": "\\A", r"\\Z": "\\Z", r"\(\?[aiLmsux]+[:)]": "inline flag (use the flags field)",
              r"\(\?>": "atomic group", r"(?<![\\])[*+?}]\+": "possessive quantifier", r"\(\?#": "comment group", r"\(\?\(": "conditional",
              r"\(\?-": "scoped flag removal"}
    for items in rules.load(path.stem).groups.values():
        for item in items:
            for patterns in ([item.pattern] + ([item.pattern_empty] if getattr(item, "pattern_empty", None) else [])):
                for rx, label in banned.items():
                    assert not re.search(rx, patterns), f"{item.id}: {label}"
                probe = patterns.replace("{items}", "x").replace("{item}", "x")
                re.compile(probe, rules.flag_bits(item.flags))


def test_since_is_never_after_the_ruleset_version():
    def key(v):
        return tuple(int(x) for x in v.split("."))
    for path in RULE_FILES:
        for items in rules.load(path.stem).groups.values():
            for item in items:
                assert key(item.since) <= key(rules.ruleset_version()), item.id


# -------------------------------------------------------------------------------------------------- manifest and copies
def test_manifest_and_copies_are_in_step():
    result = subprocess.run([sys.executable, str(ROOT / "tools" / "sync_spec.py"), "--check"], capture_output=True, text=True)
    assert result.returncode == 0, result.stdout + result.stderr


def test_the_package_ships_its_rule_files():
    pyproject = (ROOT / "pyproject.toml").read_text(encoding="utf-8")
    assert "rules_data/*.json" in pyproject
    assert {p.name for p in COPY.glob("*.json")} == {p.name for p in RULE_FILES} | {"MANIFEST.json"}


def test_ruleset_version_is_semver():
    assert re.fullmatch(r"\d+\.\d+\.\d+", rules.ruleset_version())


# -------------------------------------------------------------------------------------------------- the loader refuses
@pytest.fixture
def fake_data(monkeypatch):
    """The loader reading from a dictionary of file name -> bytes, with the real manifest built over it."""
    files = {p.name: p.read_bytes() for p in COPY.glob("*.json")}

    def install(**changes):
        data = dict(files)
        data.update(changes)
        monkeypatch.setattr(rules, "_read", lambda name: data[name] if name in data else (_ for _ in ()).throw(rules.RulesError("missing")))
        rules.load.cache_clear()
        rules.manifest.cache_clear()
        return data

    yield install
    monkeypatch.undo()
    rules.load.cache_clear()
    rules.manifest.cache_clear()


def with_manifest(data: dict, name: str, new_bytes: bytes) -> dict:
    """The manifest entry for `name` re-hashed, so that only the content, not the hash, is what the test is about."""
    manifest = json.loads(data["MANIFEST.json"])
    manifest["files"][name]["sha256"] = hashlib.sha256(new_bytes.replace(b"\r\n", b"\n")).hexdigest()
    return {name: new_bytes, "MANIFEST.json": json.dumps(manifest).encode("utf-8")}


def test_a_file_that_does_not_match_the_manifest_is_refused(fake_data):
    data = fake_data()
    altered = data["redaction.json"].replace(b"REDACTED", b"redacted", 1)
    fake_data(**{"redaction.json": altered})
    with pytest.raises(rules.RulesError, match="does not match the manifest"):
        rules.load("redaction")


def test_line_endings_do_not_change_the_hash(fake_data):
    lf = fake_data()["redaction.json"].replace(b"\r\n", b"\n")          # the checkout itself may be CRLF (Windows)
    for raw in (lf, lf.replace(b"\n", b"\r\n")):
        fake_data(**{"redaction.json": raw})
        assert rules.load("redaction").name == "redaction"


def test_a_file_not_in_the_manifest_is_refused(fake_data):
    fake_data()
    with pytest.raises(rules.RulesError, match="not listed"):
        rules.load("unknown_family")


def test_missing_file_is_an_error_not_an_empty_ruleset(fake_data):
    data = fake_data()
    manifest = json.loads(data["MANIFEST.json"])
    manifest["files"]["ghost.json"] = manifest["files"]["redaction.json"]
    fake_data(**{"MANIFEST.json": json.dumps(manifest).encode("utf-8")})
    with pytest.raises(rules.RulesError):
        rules.load("ghost")


@pytest.mark.parametrize("edit,message", [
    (lambda d: d["groups"]["secret"][1].update({"flags": "x"}), "flags"),
    (lambda d: d["groups"]["secret"][1].update({"unexpected": 1}), "unknown key"),
    (lambda d: d["groups"]["secret"][1].pop("since"), "missing"),
    (lambda d: d["groups"]["secret"][1].update({"id": "Bad Id"}), "bad id"),
    (lambda d: d["groups"]["secret"][1].update({"pattern": ""}), "bad pattern"),
    (lambda d: d["groups"]["secret"][1].update({"attrs": {"x": [1]}}), "attrs"),
    (lambda d: d["groups"]["secret"][2].update({"id": d["groups"]["secret"][1]["id"]}), "used twice"),
    (lambda d: d["groups"]["secret"][0]["expand"].update({"list": "no_such_list"}), "unknown list"),
    (lambda d: d["groups"]["secret"][0].update({"pattern": "no placeholder"}), "needs"),
    (lambda d: d.update({"schema_version": 2}), "schema version"),
    (lambda d: d.update({"name": "other"}), "name"),
    (lambda d: d.update({"groups": {}}), "non-empty"),
    (lambda d: d.update({"extra": 1}), "unknown key"),
    (lambda d: d["lists"].update({"hints": [3]}), "bad list"),
])
def test_a_malformed_rule_file_is_refused(fake_data, edit, message):
    data = fake_data()
    doc = json.loads(data["redaction.json"])
    edit(doc)
    changed = json.dumps(doc).encode("utf-8")
    fake_data(**with_manifest(data, "redaction.json", changed))
    with pytest.raises(rules.RulesError, match=message):
        rules.load("redaction")


def test_a_pattern_that_does_not_compile_is_refused(fake_data):
    data = fake_data()
    doc = json.loads(data["redaction.json"])
    doc["groups"]["secret"][1]["pattern"] = "("
    fake_data(**with_manifest(data, "redaction.json", json.dumps(doc).encode("utf-8")))
    with pytest.raises(rules.RulesError, match="does not compile"):
        rules.static(rules.load("redaction").groups["secret"])


# -------------------------------------------------------------------------------------------------- templates
def test_each_templates_make_one_rule_per_item_and_none_for_an_empty_list():
    group = rules.load("redaction").groups["secret"]
    none = rules.expand(group, DEFAULT)
    two = rules.expand(group, Profile(key_prefixes=("tst_", "abc-")))
    assert [c.id for c in two][:2] == ["project_key", "project_key"] and len(two) == len(none) + 2
    assert [c.attrs["replacement"] for c in two][:2] == ["tst_[REDACTED]", "abc-[REDACTED]"]
    assert two[0].pattern.search("tst_" + "A" * 8) and not two[0].pattern.search("abc-" + "A" * 8)


def test_alternation_templates_join_items_and_use_pattern_empty_when_there_are_none():
    group = rules.load("redaction").groups["internal"]
    with_items = {c.id: c for c in rules.expand(group, Profile(internal_module_prefixes=("myapp", "other_pkg"), internal_env_prefixes=("MYAPP_", "ZZZ_")))}
    without = {c.id: c for c in rules.expand(group, DEFAULT)}
    assert "env_name" in with_items and "env_name" not in without                      # no list, no rule
    assert with_items["module_path"].pattern.search("other_pkg.core.db") and not without["module_path"].pattern.search("other_pkg.core.db")
    assert without["module_path"].pattern.search("starlette.routing.X")                  # the fixed part is still there
    assert with_items["env_name"].pattern.search("ZZZ_SECRET") and with_items["env_name"].pattern.search("MYAPP_X1")


def test_regex_characters_in_a_vocabulary_item_are_escaped():
    class V:
        key_prefixes = ("a.b_",)
    rule = rules.expand(rules.load("redaction").groups["secret"], V)[0]
    assert rule.pattern.search("a.b_" + "x" * 8) and not rule.pattern.search("aXb_" + "x" * 8)


def test_regex_characters_in_an_alternation_item_are_escaped():
    class V:
        internal_module_prefixes = ("a.b",)
        internal_env_prefixes = ("A.B_",)
    rules_ = {c.id: c for c in rules.expand(rules.load("redaction").groups["internal"], V)}
    assert rules_["module_path"].pattern.search("a.b.core.db") and not rules_["module_path"].pattern.search("aXb.core.db")
    assert rules_["env_name"].pattern.search("A.B_SECRET") and not rules_["env_name"].pattern.search("AXB_SECRET")


def test_a_group_can_not_expand_a_list_the_vocabulary_lacks():
    class V:
        pass
    with pytest.raises(AttributeError):
        rules.expand(rules.load("redaction").groups["secret"], V)


# -------------------------------------------------------------------------------------------------- the version policy (tools/sync_spec.py)
@pytest.fixture
def tool_in(tmp_path, monkeypatch):
    tool = load_tool()
    spec, copy_dir = tmp_path / "spec" / "rules", tmp_path / "copy"
    spec.mkdir(parents=True)
    (spec / "rules.schema.json").write_text("{}", encoding="utf-8")
    base = raw(SPEC_RULES / "redaction.json")
    (spec / "redaction.json").write_text(json.dumps(base, indent=1) + "\n", encoding="utf-8")
    monkeypatch.setattr(tool, "SPEC", spec)
    monkeypatch.setattr(tool, "COPIES", [copy_dir])
    monkeypatch.setattr(tool, "ROOT", tmp_path)
    assert tool.main(["--init"]) == 0
    return tool, spec, base


def write_rules(spec, doc):
    (spec / "redaction.json").write_text(json.dumps(doc, indent=1) + "\n", encoding="utf-8")


def test_init_writes_version_one_and_the_copies(tool_in):
    tool, spec, _ = tool_in
    assert json.loads((spec / "MANIFEST.json").read_text())["ruleset_version"] == "1.0.0"
    assert (spec / "CHANGELOG.md").exists() and tool.main(["--check"]) == 0


def test_an_unrecorded_change_fails_the_check_and_names_the_bump_it_needs(tool_in, capsys):
    tool, spec, base = tool_in
    doc = copy.deepcopy(base)
    doc["groups"]["secret"][2]["pattern"] = doc["groups"]["secret"][2]["pattern"] + "x"
    write_rules(spec, doc)
    assert tool.main(["--check"]) == 1
    assert "needs --bump major" in capsys.readouterr().out
    assert tool.main([]) == 1                                         # a plain sync refuses to hide it


@pytest.mark.parametrize("name,edit,needs", [
    ("pattern changed", lambda d: d["groups"]["secret"][2].update({"pattern": "zzz"}), "major"),
    ("rule removed", lambda d: d["groups"]["secret"].pop(3), "major"),
    ("replacement changed", lambda d: d["groups"]["secret"][2]["attrs"].update({"replacement": "[X]"}), "major"),
    ("flags changed", lambda d: d["groups"]["secret"][2].update({"flags": "s"}), "major"),
    ("rules reordered", lambda d: d["groups"]["secret"].insert(2, d["groups"]["secret"].pop(3)), "major"),
    ("hint list changed", lambda d: d["lists"]["hints"].append("new-hint"), "major"),
    ("rule added", lambda d: d["groups"]["secret"].append({"id": "extra_rule", "pattern": "zz+", "attrs": {"replacement": "[R]", "business_safe": True}, "since": "1.1.0"}), "minor"),
    ("note changed", lambda d: d["groups"]["secret"][2].update({"note": "a clearer note"}), "patch"),
])
def test_the_bump_a_change_needs(tool_in, capsys, name, edit, needs):
    tool, spec, base = tool_in
    doc = copy.deepcopy(base)
    edit(doc)
    write_rules(spec, doc)
    order = ["patch", "minor", "major"]
    for too_small in order[: order.index(needs)]:
        assert tool.main(["--bump", too_small, "--note", "x"]) == 1, (name, too_small)
        assert f"needs --bump {needs}" in capsys.readouterr().err
    assert tool.main(["--bump", needs, "--note", "documented change"]) == 0
    version = json.loads((spec / "MANIFEST.json").read_text())["ruleset_version"]
    assert version == {"patch": "1.0.1", "minor": "1.1.0", "major": "2.0.0"}[needs]
    assert tool.main(["--check"]) == 0
    assert "documented change" in (spec / "CHANGELOG.md").read_text()


def test_a_bump_needs_a_note_and_a_change(tool_in):
    tool, spec, base = tool_in
    assert tool.main(["--bump", "patch", "--note", "x"]) == 1                 # nothing changed
    doc = copy.deepcopy(base)
    doc["groups"]["secret"][2]["note"] = "other"
    write_rules(spec, doc)
    assert tool.main(["--bump", "patch"]) == 2                                # no note


def test_a_stale_adapter_copy_fails_the_check(tool_in, capsys):
    tool, spec, _ = tool_in
    copy_file = tool.COPIES[0] / "redaction.json"
    copy_file.write_bytes(copy_file.read_bytes() + b" ")
    assert tool.main(["--check"]) == 1
    assert "differs from spec/rules" in capsys.readouterr().out
    assert tool.main([]) == 0 and tool.main(["--check"]) == 0                 # a plain sync repairs a copy, never the manifest


def test_the_hash_ignores_line_endings(tool_in):
    tool, spec, _ = tool_in
    path = spec / "redaction.json"
    path.write_bytes(path.read_bytes().replace(b"\r\n", b"\n").replace(b"\n", b"\r\n"))
    assert tool.main(["--check"]) == 0
