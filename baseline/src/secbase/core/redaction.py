"""One definition of "looks like a secret" and "looks like an internal detail", shared by every channel.

An application sends text out through several doors: logs, security events, error answers, ordinary answers, the text a
model wrote. If each door has its own idea of what to hide, a secret hidden in one place leaks through another. These
rules are shared, so one test can plant a canary and look in every door.

Two tiers, because they protect different things:

  TIER 1, secrets: API keys, bearer tokens, passwords in `name=value` form, private-key blocks, JWTs, cloud and source-host
  tokens, connection strings, and URLs that carry a user name and password. Never wanted anywhere. Each rule says whether
  it is also safe to run over *business text* (a note or a document someone wrote): the loose rules (`password=...`, a
  bare "bearer word") are for logs and errors only, because in prose they would mangle ordinary words.

  TIER 2, internal details: file-system paths, stack-trace lines, module names, the project's own environment-variable
  names and internal URLs. Wanted in the operator's log, never in an answer to a caller. They are NOT applied to business
  text on the way out (a source such as `http://metabase.corp/q3` is the user's own data); they are applied to error
  answers, where nothing but a fixed message belongs.

What this is not: a proof that no secret can get out. It recognises *shapes*; a secret with no recognisable shape is
caught only where a field's NAME says it is secret (events.scrub_fields) or where it never entered the system.
Project-specific key prefixes and internal names come from the `Profile`.
"""
from functools import lru_cache
from typing import Any, NamedTuple, Pattern

from .. import rules as _rules
from ..profile import DEFAULT, Profile

MAX_DEPTH = 12


class Rule(NamedTuple):
    name: str
    pattern: Pattern
    replacement: str
    business_safe: bool        # may run over text people wrote (answers, stored notes) without mangling ordinary prose


_FILE = _rules.load("redaction")          # the patterns, replacements and hints are data: spec/rules/redaction.json


def _as_rules(compiled) -> tuple:
    return tuple(Rule(c.id, c.pattern, c.attrs["replacement"], c.attrs["business_safe"]) for c in compiled)


# The rules that do not depend on the project (the project's own are added by the templates in the file, in the order written).
_BASE_SECRET_RULES = _as_rules(_rules.static(_FILE.groups["secret"]))
_BASE_INTERNAL_RULES = _as_rules(_rules.static(_FILE.groups["internal"]))
# Anything that cannot possibly match is skipped without running a dozen regexes over a large body.
_BASE_HINTS = _FILE.lists["hints"]


@lru_cache(maxsize=64)
def secret_rules(profile: Profile = DEFAULT) -> tuple:
    return _as_rules(_rules.expand(_FILE.groups["secret"], profile))


@lru_cache(maxsize=64)
def internal_rules(profile: Profile = DEFAULT) -> tuple:
    return _as_rules(_rules.expand(_FILE.groups["internal"], profile))


@lru_cache(maxsize=64)
def _hints(profile: Profile = DEFAULT) -> tuple:
    return tuple(p.lower() for p in profile.key_prefixes) + _BASE_HINTS


def may_contain_secret(text: str, profile: Profile = DEFAULT) -> bool:
    low = text.lower()
    return any(h in low for h in _hints(profile))


def redact_secrets(text: str, *, business_text: bool = False, profile: Profile = DEFAULT) -> str:
    """Tier 1. `business_text=True` runs only the rules that cannot mangle ordinary prose (use it on anything a person wrote)."""
    if not text:
        return text
    if business_text and not may_contain_secret(text, profile):
        return text
    for rule in secret_rules(profile):
        if business_text and not rule.business_safe:
            continue
        text = rule.pattern.sub(rule.replacement, text)
    return text


def redact_internal(text: str, *, profile: Profile = DEFAULT) -> str:
    """Tier 2. For text that goes to a caller as an error: paths, stack frames, module and variable names, SQL, internal URLs."""
    if not text:
        return text
    for rule in internal_rules(profile):
        text = rule.pattern.sub(rule.replacement, text)
    return text


def secret_kinds(text: str, *, business_text: bool = True, profile: Profile = DEFAULT) -> list:
    """Which tier-1 rules match: names only, never the matched text (this is what gets logged and put in events)."""
    if not text or (business_text and not may_contain_secret(text, profile)):
        return []
    return [r.name for r in secret_rules(profile) if (r.business_safe or not business_text) and r.pattern.search(text)]


def contains_secret(text: str, *, business_text: bool = True, profile: Profile = DEFAULT) -> bool:
    return bool(secret_kinds(text, business_text=business_text, profile=profile))


def redact_obj(value: Any, *, internal: bool = False, business_text: bool = True, profile: Profile = DEFAULT, _depth: int = 0) -> Any:
    """A copy of a JSON-like structure with every string passed through the rules. Deep structures are cut, not walked."""
    if _depth > MAX_DEPTH:
        return "[TRUNCATED]"
    if isinstance(value, str):
        out = redact_secrets(value, business_text=business_text, profile=profile)
        return redact_internal(out, profile=profile) if internal else out
    if isinstance(value, dict):
        return {k: redact_obj(v, internal=internal, business_text=business_text, profile=profile, _depth=_depth + 1)
                for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_obj(v, internal=internal, business_text=business_text, profile=profile, _depth=_depth + 1) for v in value]
    return value


def find_secrets_in_obj(value: Any, *, business_text: bool = True, profile: Profile = DEFAULT, _depth: int = 0) -> list:
    """Rule names that matched anywhere in a structure (for tests and for the model-output check)."""
    if _depth > MAX_DEPTH:
        return []
    found: list = []
    if isinstance(value, str):
        found += secret_kinds(value, business_text=business_text, profile=profile)
    elif isinstance(value, dict):
        for v in value.values():
            found += find_secrets_in_obj(v, business_text=business_text, profile=profile, _depth=_depth + 1)
    elif isinstance(value, (list, tuple)):
        for v in value:
            found += find_secrets_in_obj(v, business_text=business_text, profile=profile, _depth=_depth + 1)
    return sorted(set(found))
