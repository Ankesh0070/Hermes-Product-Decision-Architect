"""The rules the engine decides with, read from versioned data files (`rules_data/*.json`, copies of `spec/rules/`).

The Python adapter of the policy contract: it reads a rule file, checks it against the manifest (a file that does not match
its recorded SHA-256 is refused, so a rule cannot change without the ruleset version changing), expands the templates that
depend on the project's vocabulary, and compiles the patterns. It decides nothing itself.

    rf = rules.load("redaction")                            # RuleFile: groups of rules and templates, plus lists
    rules.expand(rf.groups["secret"], profile)              # compiled rules for this project, in the order written
    rules.ruleset_version()                                 # "1.0.0"

See docs/RULES.md for the format, the versioning policy and the portable subset of patterns.
"""
import hashlib
import json
import re
from dataclasses import dataclass, field
from functools import lru_cache
from importlib import resources
from typing import Any, Mapping, Optional, Pattern

SCHEMA_VERSION = 1
FLAG_BITS = {"i": re.I, "s": re.S, "m": re.M}
VOCABULARY_LISTS = ("key_prefixes", "internal_env_prefixes", "internal_module_prefixes", "assistant_names", "authority_nouns",
                    "forged_tag_prefixes", "trusted_paths")
_ID = re.compile(r"[a-z][a-z0-9_]{1,60}")
_VERSION = re.compile(r"\d+\.\d+\.\d+")
_NAME = re.compile(r"[a-z][a-z0-9_]{1,30}")
MANIFEST_FILE = "MANIFEST.json"


class RulesError(RuntimeError):
    """A rule file is missing, altered, or not valid. The engine must not run on rules it cannot trust."""


@dataclass(frozen=True)
class Rule:
    id: str
    pattern: str
    flags: str = ""
    attrs: Mapping = field(default_factory=dict)
    since: str = "1.0.0"
    note: str = ""


@dataclass(frozen=True)
class Template:
    id: str
    list_name: str
    mode: str                       # "each": one rule per item; "alternation": one rule, items joined by |
    pattern: str
    pattern_empty: Optional[str] = None
    item_suffix: str = ""
    flags: str = ""
    attrs: Mapping = field(default_factory=dict)
    since: str = "1.0.0"
    note: str = ""


@dataclass(frozen=True)
class RuleFile:
    name: str
    description: str
    groups: Mapping                 # group name -> tuple of Rule / Template, in the order written
    lists: Mapping                  # list name -> tuple of strings


@dataclass(frozen=True)
class Compiled:
    id: str
    pattern: Pattern
    attrs: Mapping


# ---------------------------------------------------------------------------------------------------- reading
def _normalised(raw: bytes) -> bytes:
    """The bytes the SHA-256 is taken over: line endings as LF, so a Windows checkout and a Linux one agree."""
    return raw.replace(b"\r\n", b"\n")


def _read(name: str) -> bytes:
    try:
        return resources.files(__package__.rsplit(".", 1)[0]).joinpath("rules_data", name).read_bytes()
    except (OSError, FileNotFoundError, ModuleNotFoundError):
        raise RulesError(f"rule file {name} is missing") from None


@lru_cache(maxsize=1)
def manifest() -> Mapping:
    try:
        data = json.loads(_read(MANIFEST_FILE).decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RulesError("the rules manifest is not valid JSON") from None
    if not isinstance(data, dict) or data.get("schema_version") != SCHEMA_VERSION or not _VERSION.fullmatch(str(data.get("ruleset_version", ""))) \
            or not isinstance(data.get("files"), dict):
        raise RulesError("the rules manifest is not valid")
    return data


def ruleset_version() -> str:
    return manifest()["ruleset_version"]


def _check(cond: bool, what: str) -> None:
    if not cond:
        raise RulesError(what)


def _keys(obj: Any, allowed: tuple, required: tuple, where: str) -> None:
    _check(isinstance(obj, dict), f"{where}: must be an object")
    for key in obj:
        _check(key in allowed, f"{where}: unknown key {key!r}")
    for key in required:
        _check(key in obj, f"{where}: missing {key!r}")


def _flags(value: Any, where: str) -> str:
    _check(isinstance(value, str) and set(value) <= set(FLAG_BITS) and len(set(value)) == len(value), f"{where}: flags must be some of i, s, m")
    return value


def _attrs(value: Any, where: str) -> Mapping:
    _check(isinstance(value, dict), f"{where}: attrs must be an object")
    for k, v in value.items():
        _check(isinstance(k, str) and isinstance(v, (str, bool, int)), f"{where}: attrs.{k} must be text, true/false or a number")
    return dict(value)


def _parse_item(raw: Any, where: str):
    common = ("id", "pattern", "flags", "attrs", "since", "note")
    if isinstance(raw, dict) and "expand" in raw:
        _keys(raw, common + ("expand", "pattern_empty"), ("id", "expand", "pattern", "since"), where)
        ex = raw["expand"]
        _keys(ex, ("list", "mode", "item_suffix"), ("list", "mode"), where + ".expand")
        _check(ex["list"] in VOCABULARY_LISTS and ex["mode"] in ("each", "alternation"), f"{where}.expand: unknown list or mode")
        _check(ex["mode"] == "each" or "{items}" in raw["pattern"], f"{where}: an alternation pattern needs {{items}}")
        _check(ex["mode"] == "alternation" or "{item}" in raw["pattern"], f"{where}: an each pattern needs {{item}}")
        item = Template(raw["id"], ex["list"], ex["mode"], raw["pattern"], raw.get("pattern_empty"), ex.get("item_suffix", ""),
                        _flags(raw.get("flags", ""), where), _attrs(raw.get("attrs", {}), where), raw["since"], raw.get("note", ""))
    else:
        _keys(raw, common, ("id", "pattern", "since"), where)
        item = Rule(raw["id"], raw["pattern"], _flags(raw.get("flags", ""), where), _attrs(raw.get("attrs", {}), where), raw["since"],
                    raw.get("note", ""))
    _check(isinstance(item.id, str) and _ID.fullmatch(item.id) is not None, f"{where}: bad id")
    _check(isinstance(item.pattern, str) and 0 < len(item.pattern) <= 4000, f"{where}: bad pattern")
    _check(isinstance(item.since, str) and _VERSION.fullmatch(item.since) is not None, f"{where}: bad since")
    return item


@lru_cache(maxsize=None)
def load(name: str) -> RuleFile:
    """Read `rules_data/<name>.json`, refuse it unless its SHA-256 matches the manifest, and check its shape."""
    _check(isinstance(name, str) and _NAME.fullmatch(name) is not None, "bad rule file name")
    entry = manifest()["files"].get(name + ".json")
    _check(isinstance(entry, dict), f"{name}.json is not listed in the manifest")
    raw = _read(name + ".json")
    _check(hashlib.sha256(_normalised(raw)).hexdigest() == entry.get("sha256"), f"{name}.json does not match the manifest (altered, or the ruleset version was not bumped)")
    try:
        data = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        raise RulesError(f"{name}.json is not valid JSON") from None
    _keys(data, ("schema_version", "name", "description", "groups", "lists"), ("schema_version", "name", "groups"), name)
    _check(data["schema_version"] == SCHEMA_VERSION and data["name"] == name, f"{name}.json: wrong schema version or name")
    groups, seen = {}, set()
    _check(isinstance(data["groups"], dict) and data["groups"], f"{name}: groups must be a non-empty object")
    for gname, items in data["groups"].items():
        _check(_NAME.fullmatch(gname) is not None and isinstance(items, list) and items, f"{name}.{gname}: bad group")
        parsed = tuple(_parse_item(raw_item, f"{name}.{gname}[{i}]") for i, raw_item in enumerate(items))
        for item in parsed:
            _check(item.id not in seen, f"{name}: id {item.id!r} is used twice")
            seen.add(item.id)
        groups[gname] = parsed
    lists = {}
    for lname, values in data.get("lists", {}).items():
        _check(_NAME.fullmatch(lname) is not None and isinstance(values, list) and all(isinstance(v, str) and v for v in values), f"{name}.lists.{lname}: bad list")
        lists[lname] = tuple(values)
    return RuleFile(name, data.get("description", ""), groups, lists)


# ---------------------------------------------------------------------------------------------------- compiling
def flag_bits(flags: str) -> int:
    bits = 0
    for f in flags:
        bits |= FLAG_BITS[f]
    return bits


def _compile(pattern: str, flags: str, where: str) -> Pattern:
    try:
        return re.compile(pattern, flag_bits(flags))
    except re.error:
        raise RulesError(f"{where}: the pattern does not compile") from None


def _fill(attrs: Mapping, raw: str) -> dict:
    return {k: (v.replace("{raw}", raw) if isinstance(v, str) else v) for k, v in attrs.items()}


def expand(group, vocabulary) -> tuple:
    """The compiled rules of a group for one project, in the order written.

    `vocabulary` is anything with the vocabulary lists as attributes (a `Profile`). A rule compiles as it is. A template takes its
    items from a list of the vocabulary: `each` gives one rule per item (`{item}` is the escaped item, `{raw}` in an attribute is the
    item as written); `alternation` gives one rule with `{items}` replaced by the escaped items (each followed by `item_suffix`)
    joined with `|`. An empty list gives no rule for `each`, and `pattern_empty` (or no rule) for `alternation`.
    """
    out = []
    for item in group:
        if isinstance(item, Rule):
            out.append(Compiled(item.id, _compile(item.pattern, item.flags, item.id), dict(item.attrs)))
            continue
        values = tuple(getattr(vocabulary, item.list_name))
        if item.mode == "each":
            for value in values:
                out.append(Compiled(item.id, _compile(item.pattern.replace("{item}", re.escape(value)), item.flags, item.id),
                                    _fill(item.attrs, value)))
        elif values:
            alt = "|".join(re.escape(v) + item.item_suffix for v in values)
            out.append(Compiled(item.id, _compile(item.pattern.replace("{items}", alt), item.flags, item.id), dict(item.attrs)))
        elif item.pattern_empty is not None:
            out.append(Compiled(item.id, _compile(item.pattern_empty, item.flags, item.id), dict(item.attrs)))
    return tuple(out)


def static(group) -> tuple:
    """The rules of a group that do not depend on the vocabulary (plain rules only)."""
    return tuple(Compiled(r.id, _compile(r.pattern, r.flags, r.id), dict(r.attrs)) for r in group if isinstance(r, Rule))
