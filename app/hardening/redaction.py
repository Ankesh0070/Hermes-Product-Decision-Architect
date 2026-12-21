"""One definition of "looks like a secret" and "looks like an internal detail", shared by every channel.

Hermes sends text out through several doors: logs, security events, error answers, ordinary answers, the text a model
wrote. Before this module each door had its own idea of what to hide. Now they share these rules, so a secret shape that
is hidden in one place is hidden in all of them, and one test can plant a canary and look in every door.

Two tiers, because they protect different things:

  TIER 1, secrets: API keys, bearer tokens, passwords in `name=value` form, private-key blocks, JWTs, cloud and source-host
  tokens, connection strings, and URLs that carry a user name and password. Never wanted anywhere. Each rule says whether
  it is also safe to run over *business text* (an evidence note or a decision someone wrote): the loose rules
  (`password=...`, a bare "bearer word") are for logs and errors only, because in prose they would mangle ordinary words.

  TIER 2, internal details: file-system paths, stack-trace lines, module names, Hermes's own environment-variable names
  and internal URLs. Wanted in the operator's log, never in an answer to a caller. They are NOT applied to business text on
  the way out (an evidence source such as `http://metabase.corp/q3` is the user's own data); they are applied to error
  answers, where nothing but a fixed message belongs.

What this is not: a proof that no secret can get out. It recognises *shapes*; a secret with no recognisable shape is
caught only where a field's NAME says it is secret (operations.logs.scrub_fields) or where it never entered the system.
"""
import re
from typing import Any, NamedTuple, Pattern

MAX_DEPTH = 12


class Rule(NamedTuple):
    name: str
    pattern: Pattern
    replacement: str
    business_safe: bool        # may run over text people wrote (answers, stored notes) without mangling ordinary prose


_TOKEN = r"[A-Za-z0-9._~+/=\-]"

SECRET_RULES = (
    Rule("hermes_key", re.compile(r"hpk_[A-Za-z0-9_\-]{8,}", re.I), "hpk_[REDACTED]", True),
    Rule("anthropic_key", re.compile(r"sk-ant-[A-Za-z0-9_\-]{8,}", re.I), "sk-ant-[REDACTED]", True),
    Rule("bearer_token", re.compile(rf"(?i)\b(bearer\s+)(?=[A-Za-z0-9._~+/=\-]*\d){_TOKEN}{{16,}}"), r"\1[REDACTED]", True),
    Rule("bearer_word", re.compile(rf"(?i)\b(bearer\s+){_TOKEN}{{8,}}"), r"\1[REDACTED]", False),
    Rule("assignment", re.compile(r"(?i)\b(password|passwd|secret|token|api[_-]?key|authorization)\b(\s*=\s*)[^\s&,;\"']{3,}"),
         r"\1\2[REDACTED]", False),
    # JSON-shaped text; the optional backslashes are there because this can run on a line that is already JSON-escaped
    Rule("json_field", re.compile(r"(?i)(\\?\"(?:password|passwd|secret|token|api[_-]?key|authorization)\\?\"\s*:\s*\\?\")[^\"\\]+(\\?\")"),
         r"\1[REDACTED]\2", False),
    Rule("jwt", re.compile(r"\beyJ[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}\.[A-Za-z0-9_\-]{8,}"), "[REDACTED_JWT]", True),
    Rule("private_key", re.compile(r"-----BEGIN (?:[A-Z]+ )*PRIVATE KEY-----[\s\S]*?(?:-----END (?:[A-Z]+ )*PRIVATE KEY-----|$)"),
         "[REDACTED_PRIVATE_KEY]", True),
    Rule("aws_key_id", re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"), "[REDACTED_AWS_KEY]", True),
    Rule("github_token", re.compile(r"\b(?:gh[pousr]_[A-Za-z0-9]{36,}|github_pat_[A-Za-z0-9_]{50,})\b"), "[REDACTED_TOKEN]", True),
    Rule("slack_token", re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}"), "[REDACTED_TOKEN]", True),
    # scheme://user:password@host: the user name and password are the secret, the rest is just an address
    Rule("url_credentials", re.compile(r"(?i)\b([a-z][a-z0-9+.\-]{1,24}://)[^\s/:@\"'<>]{1,100}:[^\s/@\"'<>]{1,200}@"), r"\1[REDACTED]@", True),
    Rule("connection_string", re.compile(
        r"(?i)\b(?:sqlite|postgres(?:ql)?|mysql|mariadb|mongodb(?:\+srv)?|rediss?|amqps?|mssql|oracle)(?:\+[a-z0-9]+)?://[^\s\"'<>]{1,200}"),
         "[REDACTED_CONNECTION]", True),
    Rule("connection_string_bare", re.compile(
        r"(?i)\b(?:sqlite|postgres(?:ql)?|mysql|mariadb|mongodb|rediss?|amqps?|mssql):[^\s/\"'<>=][^\s\"'<>]{2,200}"),
         "[REDACTED_CONNECTION]", False),
)

_HOST_INTERNAL = (r"localhost|127(?:\.\d{1,3}){3}|0\.0\.0\.0|10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|"
                  r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|169\.254(?:\.\d{1,3}){2}|\[::1\]|"
                  r"[a-z0-9\-]+(?:\.[a-z0-9\-]+)*\.(?:internal|local|lan|corp|intranet|home\.arpa)")

INTERNAL_RULES = (
    Rule("internal_url", re.compile(rf"(?i)\b(?:https?|wss?|ftp)://(?:{_HOST_INTERNAL})(?::\d{{1,5}})?[^\s\"'<>]*"),
         "[internal]", False),
    Rule("windows_path", re.compile(r"(?i)\b[a-z]:\\(?:[^\s\\/:*?\"<>|]+\\)*[^\s\\/:*?\"<>|]*"), "[internal]", False),
    Rule("unix_path", re.compile(r"(?<![\w.:/-])/(?:home|Users|var|etc|opt|tmp|usr|root|srv|mnt|proc|workspace|app|data)/[^\s\"'<>:;,)]+"),
         "[internal]", False),
    Rule("traceback", re.compile(r"Traceback \(most recent call last\)[\s\S]*|File \"[^\"]+\", line \d+(?:, in \S+)?"), "[internal]", False),
    Rule("module_path", re.compile(
        r"\b(?:(?:app|ui)(?:\.[a-z_][a-z0-9_]*){1,4}|sqlite3\.[A-Za-z]+Error|[\w.\-]*site-packages[\w./\\\-]*|"
        r"(?:starlette|fastapi|pydantic|uvicorn|anthropic|streamlit|httpx|anyio)(?:\.[a-z_][a-z0-9_]*){1,4})\b"), "[internal]", False),
    Rule("env_name", re.compile(r"\b(?:HERMES_[A-Z0-9_]{2,}|ANTHROPIC_[A-Z0-9_]{2,})\b"), "[internal]", False),
    Rule("sql_text", re.compile(r"(?i)\b(?:select\s+[\w*,\s.\"]{1,80}\s+from|insert\s+into|delete\s+from|update\s+\w+\s+set|pragma\s+\w+)\b[^\n]{0,120}"),
         "[internal]", False),
)

# Anything that cannot possibly match is skipped without running ten regexes over a large body.
_HINTS = ("hpk_", "sk-ant-", "bearer", "-----begin", "eyj", "akia", "asia", "ghp_", "gho_", "ghu_", "ghs_", "ghr_",
          "github_pat_", "xox", "://", "sqlite:", "postgres", "mysql", "mongodb", "redis", "amqp", "mssql", "oracle:", "mariadb")


def _may_contain_secret(text: str) -> bool:
    low = text.lower()
    return any(h in low for h in _HINTS)


def redact_secrets(text: str, *, business_text: bool = False) -> str:
    """Tier 1. `business_text=True` runs only the rules that cannot mangle ordinary prose (use it on anything a person wrote)."""
    if not text:
        return text
    if business_text and not _may_contain_secret(text):
        return text
    for rule in SECRET_RULES:
        if business_text and not rule.business_safe:
            continue
        text = rule.pattern.sub(rule.replacement, text)
    return text


def redact_internal(text: str) -> str:
    """Tier 2. For text that goes to a caller as an error: paths, stack frames, module and variable names, SQL, internal URLs."""
    if not text:
        return text
    for rule in INTERNAL_RULES:
        text = rule.pattern.sub(rule.replacement, text)
    return text


def secret_kinds(text: str, *, business_text: bool = True) -> list:
    """Which tier-1 rules match: names only, never the matched text (this is what gets logged and put in events)."""
    if not text or (business_text and not _may_contain_secret(text)):
        return []
    return [r.name for r in SECRET_RULES if (r.business_safe or not business_text) and r.pattern.search(text)]


def contains_secret(text: str, *, business_text: bool = True) -> bool:
    return bool(secret_kinds(text, business_text=business_text))


def redact_obj(value: Any, *, internal: bool = False, business_text: bool = True, _depth: int = 0) -> Any:
    """A copy of a JSON-like structure with every string passed through the rules. Deep structures are cut, not walked."""
    if _depth > MAX_DEPTH:
        return "[TRUNCATED]"
    if isinstance(value, str):
        out = redact_secrets(value, business_text=business_text)
        return redact_internal(out) if internal else out
    if isinstance(value, dict):
        return {k: redact_obj(v, internal=internal, business_text=business_text, _depth=_depth + 1) for k, v in value.items()}
    if isinstance(value, (list, tuple)):
        return [redact_obj(v, internal=internal, business_text=business_text, _depth=_depth + 1) for v in value]
    return value


def find_secrets_in_obj(value: Any, *, business_text: bool = True, _depth: int = 0) -> list:
    """Rule names that matched anywhere in a structure (for tests and for the model-output check)."""
    if _depth > MAX_DEPTH:
        return []
    found: list = []
    if isinstance(value, str):
        found += secret_kinds(value, business_text=business_text)
    elif isinstance(value, dict):
        for v in value.values():
            found += find_secrets_in_obj(v, business_text=business_text, _depth=_depth + 1)
    elif isinstance(value, (list, tuple)):
        for v in value:
            found += find_secrets_in_obj(v, business_text=business_text, _depth=_depth + 1)
    return sorted(set(found))
