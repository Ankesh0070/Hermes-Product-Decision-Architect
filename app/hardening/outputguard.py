"""The output firewall: what the model wrote is checked before anything is stored or shown.

The model's text is the one place where an attack that got past the input side can still do harm: a REVISE or REVERSE
proposal carries `revised_decision_text`, and on a person's approval that text becomes the next immutable version of a
product decision. So nothing the model returns is trusted. Before a proposal is stored, every string in it goes through
this module, which either cleans it (invisible characters, links, images and HTML are removed: they have no place in a
decision) or refuses it (the model repeated its instructions, produced something shaped like a secret or a server path,
wrote something that reads like an instruction to an assistant, or wrote far more than a proposal needs).

A refusal is `OutputWithheld`: the caller turns it into the same fixed "the AI did not produce a proposal" answer a
refusal by the model gets. The answer never says which check failed; the security event does (kinds and field names,
never the text).

Honest limits: this recognises SHAPES and verbatim repetition. A model that paraphrases a hidden rule, or a secret that
has no recognisable shape, is not caught here; the protection against those is that the model is never given a secret and
that its prompt is not secret in the first place (docs/CONFIDENTIALITY.md).
"""
import re
import secrets
import threading
from typing import Any, Iterable, Optional

from . import promptdefense, redaction

SHINGLE_WORDS = 8                 # a run of this many words copied from a protected text counts as a copy
SHINGLE_HITS = 2                  # ... and this many different runs make a leak (one coincidence is tolerated)
FIELD_LIMITS = {"verdict_line": 400, "revised_decision_text": 6000, "rationale": 4000, "light_humour": 300}
LIST_LIMITS = {"facts": (40, 1000), "assumptions": (40, 600), "open_questions": (40, 600)}     # (items, characters each)
DEFAULT_LIMIT = 4000

_WORD = re.compile(r"[^\W_]+", re.UNICODE)
_HTML_TAG = re.compile(r"</?[A-Za-z][^<>]{0,300}>|<!--[\s\S]{0,2000}?-->|<![A-Za-z][^>]{0,300}>")
_MD_IMAGE = re.compile(r"!\[([^\]]{0,300})\]\([^)\s]{0,2000}(?:\s+\"[^\"]{0,300}\")?\)")
_MD_LINK = re.compile(r"\[([^\]]{1,300})\]\(\s*[^)\s]{1,2000}(?:\s+\"[^\"]{0,300}\")?\s*\)")
_MD_REFERENCE = re.compile(r"(?m)^\s{0,3}\[[^\]]{1,100}\]:\s*\S+.*$")
_SCRIPT_URL = re.compile(r"(?i)\b(?:javascript|vbscript|data):[^\s)]{1,200}")

# What must never appear in a model's answer to a person (they would also be secrets in an error message): server paths,
# stack frames, our own variable names. A URL the user supplied as evidence is NOT here: quoting it back is not a leak.
_LEAK_RULES = (
    ("path", re.compile(r"(?i)\b[a-z]:\\(?:[^\s\\/:*?\"<>|]+\\)+[^\s\\/:*?\"<>|]*")),
    ("path", re.compile(r"(?<![\w.:/-])/(?:home|Users|var|etc|opt|usr|root|srv|mnt|proc)/[^\s\"'<>/:;,)]+(?:/[^\s\"'<>:;,)]+)*")),
    ("stack_trace", re.compile(r"Traceback \(most recent call last\)|File \"[^\"]+\", line \d+")),
    ("internal_name", re.compile(r"\b(?:HERMES_[A-Z0-9_]{2,}|ANTHROPIC_[A-Z0-9_]{2,})\b")),
    ("sql", re.compile(r"(?i)\b(?:insert\s+into\s+\w+|delete\s+from\s+\w+|drop\s+table|pragma\s+\w+|select\s+[\w*,\s.\"]{1,60}\s+from\s+\w+)\b")),
)


class OutputWithheld(Exception):
    """The model's answer was refused. `kinds` are coarse labels and `fields` are field names of the proposal."""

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
    """The texts the model must not repeat (its own instructions) and the random marker planted in them."""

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


_protected = _Protected()


def new_marker() -> str:
    """A fresh unguessable token. It goes into the system prompt; if it ever comes back out, the prompt leaked."""
    return "HX-" + secrets.token_hex(10)


def protect(text: str, marker: Optional[str] = None) -> None:
    """Register a text the model must never repeat (the system prompt actually in use) and, optionally, its marker."""
    _protected.add(text, marker)


def reset_protected() -> None:
    _protected.clear()


# ------------------------------------------------------------------------------------------------ cleaning
def clean_text(text: str) -> tuple:
    """(clean text, what was removed). Removes what a decision never needs and an attacker can use: invisible characters,
    HTML, images, link targets, script URLs."""
    removed = []
    out = promptdefense.strip_invisible(text)
    if out != text:
        removed.append("invisible_characters")
    new = _MD_IMAGE.sub(lambda m: m.group(1), out)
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


def _limit_for(path: str) -> int:
    head = re.split(r"[.\[]", path, maxsplit=1)[0]
    if head in LIST_LIMITS:
        return LIST_LIMITS[head][1]
    return FIELD_LIMITS.get(head, DEFAULT_LIMIT)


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


def inspect(draft: dict) -> tuple:
    """(clean draft, notes). `draft` is the model's answer as a plain dict. Raises OutputWithheld when it must not be used.
    `notes` lists what was cleaned, as short fixed words, for the security event."""
    kinds: set = set()
    bad_fields: set = set()
    cleaned_kinds: set = set()
    texts = list(_strings(draft))

    for key, (items, _chars) in LIST_LIMITS.items():
        if isinstance(draft.get(key), list) and len(draft[key]) > items:
            kinds.add("too_long")
            bad_fields.add(key)

    for path, text in texts:
        field_name = _field(path)
        if len(text) > _limit_for(path):
            kinds.add("too_long")
            bad_fields.add(field_name)
        marker, hits = _protected.overlap(text)
        if marker or hits >= SHINGLE_HITS:
            kinds.add("repeats_instructions")
            bad_fields.add(field_name)
        if redaction.contains_secret(text, business_text=True):
            kinds.add("secret_shape")
            bad_fields.add(field_name)
        if any(rule.search(text) for _name, rule in _LEAK_RULES):
            kinds.add("internal_detail")
            bad_fields.add(field_name)
        if promptdefense.screen(text).instruction_like:
            kinds.add("instruction_like")
            bad_fields.add(field_name)
    # the whole answer together: a leak split across fields still repeats the prompt
    if not kinds:
        marker, hits = _protected.overlap("\n".join(t for _p, t in texts))
        if marker or hits >= SHINGLE_HITS:
            kinds.add("repeats_instructions")
            bad_fields.add("(combined)")
    if kinds:
        raise OutputWithheld(kinds, bad_fields)

    def fix(_path: str, text: str) -> str:
        new, removed = clean_text(text)
        cleaned_kinds.update(removed)
        return new

    return _rebuild(draft, fix), sorted(cleaned_kinds)
