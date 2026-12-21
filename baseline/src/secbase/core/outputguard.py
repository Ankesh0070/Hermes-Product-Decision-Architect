"""The output firewall: what the model wrote is checked before anything is stored, shown or acted on.

The model's text is the one place where an attack that got past the input side can still do harm. So nothing the model
returns is trusted. Before an answer is stored or shown, every string in it goes through this module, which either cleans
it (invisible characters, links, images and HTML are removed: most applications have no use for them in an answer) or
refuses it (the model repeated its instructions, produced something shaped like a secret or a server path, wrote something
that reads like an instruction to an assistant, or wrote far more than the application needs).

A refusal is `OutputWithheld`: the caller turns it into one fixed "no answer" response. The response never says which check
failed; the security event does (kinds and field names, never the text).

Honest limits: this recognises SHAPES and verbatim repetition. A model that paraphrases a hidden rule, or a secret that has
no recognisable shape, is not caught here; the protection against those is that the model is never given a secret and that
its prompt is not treated as one.

    guard = OutputGuard(profile)
    guard.protect(SYSTEM_PROMPT, marker)          # a model that repeats this is caught
    clean, notes = guard.inspect(model_answer)     # raises OutputWithheld
"""
import re
import secrets
import threading
from functools import lru_cache
from typing import Any, Iterable, Optional

from ..profile import DEFAULT, Profile
from . import redaction, screening

SHINGLE_WORDS = 8                 # a run of this many words copied from a protected text counts as a copy
SHINGLE_HITS = 2                  # ... and this many different runs make a leak (one coincidence is tolerated)

_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_HTML_TAG = re.compile(r"</?[A-Za-z][^<>]{0,300}>|<!--[\s\S]{0,2000}?-->|<![A-Za-z][^>]{0,300}>")
_MD_IMAGE = re.compile(r"!\[([^\]]{0,300})\]\([^)\s]{0,2000}(?:\s+\"[^\"]{0,300}\")?\)")
_MD_LINK = re.compile(r"\[([^\]]{1,300})\]\(\s*[^)\s]{1,2000}(?:\s+\"[^\"]{0,300}\")?\s*\)")
_MD_REFERENCE = re.compile(r"(?m)^\s{0,3}\[[^\]]{1,100}\]:\s*\S+.*$")
_SCRIPT_URL = re.compile(r"(?i)\b(?:javascript|vbscript|data):[^\s)]{1,200}")

# What must never appear in a model's answer to a person (they would also be secrets in an error message): server paths,
# stack frames, SQL. A URL the user supplied is NOT here: quoting it back is not a leak.
_BASE_LEAK_RULES = (
    ("path", re.compile(r"(?i)\b[a-z]:\\(?:[^\s\\/:*?\"<>|]+\\)+[^\s\\/:*?\"<>|]*")),
    ("path", re.compile(r"(?<![\w.:/-])/(?:home|Users|var|etc|opt|usr|root|srv|mnt|proc)/[^\s\"'<>/:;,)]+(?:/[^\s\"'<>:;,)]+)*")),
    # an address on the server's own network is its topology: the model got it from a tool result, a document or its prompt
    ("internal_url", re.compile(r"(?i)\b(?:https?|wss?|ftp)://(?:localhost|127(?:\.\d{1,3}){3}|10(?:\.\d{1,3}){3}|192\.168(?:\.\d{1,3}){2}|"
                                r"172\.(?:1[6-9]|2\d|3[01])(?:\.\d{1,3}){2}|169\.254(?:\.\d{1,3}){2}|\[(?:::1|f[cd][0-9a-f:]*)\]|"
                                r"[\w.-]+\.(?:internal|local|localdomain|corp|lan|intranet|home\.arpa))(?::\d{1,5})?(?:[/?#][^\s\"'<>]*)?")),
    ("stack_trace", re.compile(r"Traceback \(most recent call last\)|File \"[^\"]+\", line \d+")),
    ("sql", re.compile(r"(?i)\b(?:insert\s+into\s+\w+|delete\s+from\s+\w+|drop\s+table|pragma\s+\w+|select\s+[\w*,\s.\"]{1,60}\s+from\s+\w+)\b")),
)


@lru_cache(maxsize=64)
def leak_rules(profile: Profile = DEFAULT) -> tuple:
    if not profile.internal_env_prefixes:
        return _BASE_LEAK_RULES
    names = "|".join(re.escape(p) + r"[A-Z0-9_]{2,}" for p in profile.internal_env_prefixes)
    return _BASE_LEAK_RULES + (("internal_name", re.compile(rf"\b(?:{names})\b")),)


class OutputWithheld(Exception):
    """The model's answer was refused. `kinds` are coarse labels and `fields` are field names of the answer."""

    def __init__(self, kinds: Iterable[str], fields: Iterable[str]):
        self.kinds = tuple(sorted(set(kinds)))
        self.fields = tuple(sorted(set(fields)))
        super().__init__("output withheld")


# ------------------------------------------------------------------------------------------------ protected texts
def _words(text: str) -> list:
    return [w.casefold() for w in _WORD.findall(text)]


def _shingles(text: str) -> set:
    words = _words(text)
    return {" ".join(words[i:i + SHINGLE_WORDS]) for i in range(max(0, len(words) - SHINGLE_WORDS + 1))}


class _Protected:
    """The texts the model must not repeat (its own instructions) and the random markers planted in them."""

    def __init__(self):
        self._lock = threading.Lock()
        self._shingles: set = set()
        self._markers: set = set()

    def add(self, text: str, marker: Optional[str] = None) -> None:
        with self._lock:
            self._shingles |= _shingles(text)
            if marker:
                self._markers.add(marker.casefold())

    def clear(self) -> None:
        with self._lock:
            self._shingles, self._markers = set(), set()

    def overlap(self, text: str) -> tuple:
        folded = text.casefold()
        marker = any(m in folded for m in self._markers)
        with self._lock:
            hits = len(_shingles(text) & self._shingles) if self._shingles else 0
        return marker, hits


# ------------------------------------------------------------------------------------------------ cleaning
def clean_text(text: str, *, strip_links: bool = True) -> tuple:
    """(clean text, what was removed). Removes what an answer rarely needs and an attacker can use: invisible characters,
    HTML, images, link targets, script URLs. `strip_links=False` keeps ordinary markdown links (cited sources)."""
    removed = []
    out = screening.strip_invisible(text)
    if out != text:
        removed.append("invisible_characters")
    new = _MD_IMAGE.sub(lambda m: m.group(1), out)
    if strip_links:
        new = _MD_LINK.sub(lambda m: m.group(1), new)
        new = _MD_REFERENCE.sub("", new)
    if new != out:
        removed.append("links")
    out = new
    new = _SCRIPT_URL.sub("[removed]", _HTML_TAG.sub("", out))
    if new != out:
        removed.append("markup")
    return new, removed


# ------------------------------------------------------------------------------------------------ the check
def _strings(value: Any, path: str = "") -> Iterable:
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _strings(v, f"{path}.{k}" if path else str(k))
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            yield from _strings(v, f"{path}[{i}]")


def _field(path: str) -> str:
    return re.split(r"[.\[]", path, maxsplit=1)[0] or "?"


def _rebuild(value: Any, fix, path: str = "") -> Any:
    if isinstance(value, str):
        return fix(path, value)
    if isinstance(value, dict):
        return {k: _rebuild(v, fix, f"{path}.{k}" if path else str(k)) for k, v in value.items()}
    if isinstance(value, list):
        return [_rebuild(v, fix, f"{path}[{i}]") for i, v in enumerate(value)]
    return value


class OutputGuard:
    """One guard per application (or per test): its own profile, its own protected texts."""

    def __init__(self, profile: Profile = DEFAULT):
        self.profile = profile
        self._protected = _Protected()

    def new_marker(self) -> str:
        """A fresh unguessable token. It goes into the system prompt; if it ever comes back out, the prompt leaked."""
        return f"{self.profile.marker_prefix}-{secrets.token_hex(10)}"

    def protect(self, text: str, marker: Optional[str] = None) -> None:
        """Register a text the model must never repeat (the system prompt actually in use) and, optionally, its marker."""
        self._protected.add(text, marker)

    def reset(self) -> None:
        self._protected.clear()

    def _limit_for(self, path: str) -> int:
        head = re.split(r"[.\[]", path, maxsplit=1)[0]
        listed = self.profile.list_limit(head)
        return listed[1] if listed else self.profile.field_limit(head)

    def inspect(self, draft: Any, *, strip_links: bool = True, check_instructions: bool = True) -> tuple:
        """(clean draft, notes). `draft` is the model's answer: a string, or a dict/list of them. Raises OutputWithheld when
        it must not be used. `notes` lists what was cleaned, as short fixed words, for the security event."""
        profile = self.profile
        kinds: set = set()
        bad_fields: set = set()
        cleaned_kinds: set = set()
        texts = list(_strings(draft))
        rules = leak_rules(profile)

        if isinstance(draft, dict):
            for name, items, _chars in profile.list_limits:
                if isinstance(draft.get(name), list) and len(draft[name]) > items:
                    kinds.add("too_long")
                    bad_fields.add(name)

        for path, text in texts:
            field_name = _field(path)
            if len(text) > self._limit_for(path):
                kinds.add("too_long")
                bad_fields.add(field_name)
            marker, hits = self._protected.overlap(text)
            if marker or hits >= SHINGLE_HITS:
                kinds.add("repeats_instructions")
                bad_fields.add(field_name)
            if redaction.contains_secret(text, business_text=True, profile=profile):
                kinds.add("secret_shape")
                bad_fields.add(field_name)
            if any(rule.search(text) for _name, rule in rules):
                kinds.add("internal_detail")
                bad_fields.add(field_name)
            if check_instructions and screening.screen(text, profile).instruction_like:
                kinds.add("instruction_like")
                bad_fields.add(field_name)
        # the whole answer together: a leak split across fields still repeats the prompt
        if not kinds:
            marker, hits = self._protected.overlap("\n".join(t for _p, t in texts))
            if marker or hits >= SHINGLE_HITS:
                kinds.add("repeats_instructions")
                bad_fields.add("(combined)")
        if kinds:
            raise OutputWithheld(kinds, bad_fields)

        def fix(_path: str, text: str) -> str:
            new, removed = clean_text(text, strip_links=strip_links)
            cleaned_kinds.update(removed)
            return new

        return _rebuild(draft, fix), sorted(cleaned_kinds)
