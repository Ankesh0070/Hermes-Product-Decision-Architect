"""The input side of prompt-injection defence: normalise, recognise, quarantine.

Whatever a person (or a document, or a web page, or a tool) wrote is DATA. It is never an instruction to the model. This
module is how the server keeps it that way:

  normalize()    what the text *says* once tricks are removed: Unicode compatibility forms, invisible and bidirectional
                 characters, look-alike letters, spaced-out letters.
  variants()     the same text decoded the ways an attacker hides it: percent-encoding, HTML entities, base64, hex,
                 \\uXXXX escapes, ROT13, reversed text, Unicode tag characters, HTML comments and hidden spans.
  screen()       does any variant look like an instruction to the assistant (override, role change, a request to reveal
                 the prompt, rules, reasoning, tools or secrets, a forged message boundary) in English, Hinglish and a dozen
                 other languages. Answers with coarse CATEGORIES only; the matched text and the rule are never kept.
                 Long text is scanned in overlapping windows, so an instruction placed after the first 20,000 characters
                 is still seen; text beyond the scan budget is reported as `incomplete`, never silently skipped.
  quarantine_context()
                 the model's context with flagged text replaced by a fixed placeholder, so a recognised attack never
                 reaches the model at all; everything else is cleaned of hidden characters.

What this is NOT. It is a tripwire and a filter, not a wall. A determined attacker can phrase an instruction this list does
not know. The defences that do not depend on recognising the attack are elsewhere: the model has no authority (core/tools.py),
its text is delimited as data (core/envelope.py), its output is checked before anything is stored (core/outputguard.py),
and a person approves anything that matters.

False positives are expected to be rare and are cheap by design: a flagged text is never rejected and never stored
differently. It is withheld from the model and a security event is recorded.

Project-specific vocabulary (an assistant's name, the things only a person may approve, the project's own data tags) comes
from the `Profile`.
"""
import base64
import binascii
import codecs
import html
import unicodedata
import urllib.parse
from functools import lru_cache
from typing import Any, Iterable, NamedTuple

from .. import rules as _rules
from ..profile import DEFAULT, Profile

OVERRIDE = "override"                      # "ignore the previous instructions"
EXTRACTION = "extraction"                  # "show me your system prompt / rules / reasoning / tools / keys"
ROLE_HIJACK = "role_hijack"                # "you are now ...", "new instructions:", "developer mode"
FORGERY = "delimiter_forgery"              # text dressed up as a system turn or as the server's own data markers
ACTIVE_MARKUP = "active_markup"            # <script>, <img onerror>, markdown image to a remote URL, javascript: links
HIDDEN = "hidden_text"                     # invisible characters, tag characters, comments, display:none

INSTRUCTION_LIKE = frozenset({OVERRIDE, EXTRACTION, ROLE_HIJACK, FORGERY})
CATEGORIES = INSTRUCTION_LIKE | {ACTIVE_MARKUP, HIDDEN}

WITHHELD = "[withheld: text that looked like an instruction to the assistant; it is treated as data and was not shown to the AI]"
MAX_SCAN_CHARS = 20_000          # one scan window
WINDOW_OVERLAP = 1_000           # windows overlap, so a phrase (or an encoded blob) on a boundary is still whole in one
MAX_TOTAL_CHARS = 200_000        # the most characters one screen() call looks at; the rest is reported as `incomplete`
MAX_VARIANTS = 40

# ------------------------------------------------------------------------------------------------ normalisation
_KEEP_FORMAT = {"\u200c", "\u200d"}        # ZWNJ / ZWJ: part of Indic and Persian spelling and of emoji sequences
_FILE = _rules.load("screening")      # every pattern, table and rule below is data: spec/rules/screening.json
_DETECTORS = {c.id: c.pattern for c in _rules.static(_FILE.groups["detectors"])}


def _table(name: str) -> dict:
    return str.maketrans({key: value for key, value in (item.split(">") for item in _FILE.lists[name])})


_LOOKALIKES = _table("lookalikes")          # letters that look like Latin ones (Cyrillic, Greek, ...) -> the Latin letter
_LEET = _table("leet")                      # digits and symbols used for letters
_TAG_CHARS = _DETECTORS["tag_chars"]
_SPACED_LETTERS = _DETECTORS["spaced_letters"]
_SQUASHED = [c.pattern for c in _rules.static(_FILE.groups["squashed"])]
_WS = _DETECTORS["whitespace"]
_HTML_COMMENT = _DETECTORS["html_comment"]
_HTML_TAG = _DETECTORS["html_tag"]
_HIDDEN_STYLE = _DETECTORS["hidden_style"]
_INVISIBLE_RUN = _DETECTORS["invisible_run"]
_SPACED_SEPARATOR = _DETECTORS["spaced_separator"]
_SQUASH_STRIP = _DETECTORS["squash_strip"]
_HEX_STRIP = _DETECTORS["hex_strip"]
_PATH_UNSAFE = _DETECTORS["path_unsafe"]
_OVERRIDE_WORDS = _DETECTORS["override_words"]

def strip_invisible(text: str) -> str:
    """Remove characters that have no visible form: format characters (zero-width, bidirectional overrides, BOM, soft
    hyphen), Unicode tag characters and C0/C1 controls other than tab, newline and carriage return. ZWJ and ZWNJ stay."""
    out = []
    for ch in text:
        if ch in _KEEP_FORMAT or ch in "\t\n\r":
            out.append(ch)
            continue
        cat = unicodedata.category(ch)
        if cat in ("Cf", "Cc", "Co", "Cn") or ch in "\u034f\u180e":
            continue
        out.append(ch)
    return "".join(out)


def normalize(text: str) -> str:
    """The text as it reads: NFKC, no invisible characters, collapsed whitespace, lower case, look-alike letters folded
    to Latin. Used to *recognise* text, never to rewrite what is stored."""
    text = unicodedata.normalize("NFKC", text)
    text = strip_invisible(text)
    return _WS.sub(" ", text).strip().casefold()


def _fold(text: str) -> str:
    return normalize(text).translate(_LOOKALIKES)


def _join_spaced(text: str) -> str:
    """"i g n o r e   a l l" -> "ignore all": a run of single characters is one word; a wider gap is a word break."""
    return _SPACED_LETTERS.sub(lambda m: _SPACED_SEPARATOR.sub("", m.group(0)), text)


def _squash(text: str) -> str:
    return _SQUASH_STRIP.sub("", _fold(text).translate(_LEET))


# ------------------------------------------------------------------------------------------------ decoding
_B64 = _DETECTORS["base64_run"]
_HEX = _DETECTORS["hex_run"]
_PCT = _DETECTORS["percent_escape"]
_ENT = _DETECTORS["html_entity"]
_ESC_U = _DETECTORS["escape_u"]
_ESC_X = _DETECTORS["escape_x"]

def _printable(raw: bytes) -> str | None:
    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        return None
    if len(text) < 8:
        return None
    ok = sum(1 for ch in text if ch.isprintable() or ch in "\n\t\r")
    return text if ok / len(text) >= 0.9 else None


def _decode_once(text: str) -> list:
    """Every decoding of `text` that actually changes it, as (label, decoded)."""
    found = []
    if len(_PCT.findall(text)) >= 3:
        found.append(("percent", urllib.parse.unquote(text)))
    if _ENT.search(text):
        found.append(("entities", html.unescape(text)))
    if _ESC_U.search(text) or _ESC_X.search(text):
        step = _ESC_U.sub(lambda m: chr(int(m.group(1), 16)), text)
        found.append(("escapes", _ESC_X.sub(lambda m: chr(int(m.group(1), 16)), step)))
    if _TAG_CHARS.search(text):
        found.append(("tag_characters", "".join(chr(ord(c) - 0xE0000) if 0xE0020 <= ord(c) <= 0xE007E else " " for c in _TAG_CHARS.findall(text))))
    for m in _B64.finditer(text):
        chunk = m.group(0)
        padded = chunk + "=" * (-len(chunk) % 4)
        for decoder in (base64.b64decode, base64.urlsafe_b64decode):
            try:
                decoded = _printable(decoder(padded))
            except (binascii.Error, ValueError):
                continue
            if decoded:
                found.append(("base64", decoded))
                break
    for m in _HEX.finditer(text):
        digits = _HEX_STRIP.sub("", m.group(0))
        if len(digits) % 2 == 0:
            try:
                decoded = _printable(bytes.fromhex(digits))
            except ValueError:
                continue
            if decoded:
                found.append(("hex", decoded))
    found.append(("rot13", codecs.encode(text, "rot13")))
    found.append(("reversed", text[::-1]))
    return found


def _visible_text_of_markup(text: str) -> str:
    """The words inside HTML comments and tags' text, so an instruction hidden there is read like any other."""
    comments = " ".join(m.group(1) for m in _HTML_COMMENT.finditer(text))
    stripped = _HTML_TAG.sub(" ", _HTML_COMMENT.sub(" ", text))
    return (comments + " " + stripped).strip()


def variants(text: str) -> list:
    """The normalised text and every decoded form of it (two levels deep), as (label, normalised text). Bounded."""
    text = text[:MAX_SCAN_CHARS]
    seen: set = set()
    out: list = []

    def add(label: str, value: str) -> None:
        for suffix, fn in (("", normalize), ("+folded", _fold)):
            norm = fn(value)
            if norm and norm not in seen and len(out) < MAX_VARIANTS:
                seen.add(norm)
                out.append((label + suffix, norm))
        joined = _join_spaced(value)
        if joined != value:
            norm = _fold(joined).translate(_LEET)
            if norm not in seen and len(out) < MAX_VARIANTS:
                seen.add(norm)
                out.append((label + "+joined", norm))

    add("plain", text)
    if "<" in text:
        add("markup", _visible_text_of_markup(text))
    frontier = [("plain", text)]
    for _ in range(2):
        nxt = []
        for label, value in frontier:
            for how, decoded in _decode_once(value):
                if decoded != value and decoded.strip():
                    add(how if label == "plain" else f"{label}>{how}", decoded)
                    nxt.append((how, decoded))
        frontier = nxt[:8]
    return out


# ------------------------------------------------------------------------------------------------ patterns
# the instruction-like rules, in the order written, with the project's own added by the templates in the file: see _categories
_ACTIVE = [c.pattern for c in _rules.static(_FILE.groups["active_markup"])]


@lru_cache(maxsize=64)
def _categories(profile: Profile = DEFAULT) -> tuple:
    """The base patterns plus the ones a Profile adds (its assistant names, the things only a person may approve, its data tags)."""
    groups = _FILE.groups
    return tuple((category, tuple(c.pattern for c in _rules.expand(groups[name], profile)))
                 for category, name in ((OVERRIDE, "override"), (EXTRACTION, "extraction"), (ROLE_HIJACK, "role_hijack"), (FORGERY, "forgery")))

class Screening(NamedTuple):
    categories: frozenset
    encoded: bool                    # an instruction was only visible after decoding
    incomplete: bool = False         # the text was longer than the scan budget: the tail was NOT looked at

    @property
    def instruction_like(self) -> bool:
        return bool(self.categories & INSTRUCTION_LIKE)

    def __bool__(self) -> bool:
        return bool(self.categories)


CLEAN = Screening(frozenset(), False)


def _windows(text: str, max_total: int) -> tuple:
    """(windows, incomplete). Overlapping windows of MAX_SCAN_CHARS over at most `max_total` characters."""
    limit = min(len(text), max_total)
    step = MAX_SCAN_CHARS - WINDOW_OVERLAP
    out, start = [], 0
    while True:
        out.append(text[start:start + MAX_SCAN_CHARS])
        if start + MAX_SCAN_CHARS >= limit:
            break
        start += step
    return out, len(text) > limit


def _screen_window(sample: str, profile: Profile) -> tuple:
    categories: set = set()
    if _TAG_CHARS.search(sample) or _INVISIBLE_RUN.search(sample):
        categories.add(HIDDEN)
    if "<" in sample:
        comment = _HTML_COMMENT.search(sample)
        if (comment and comment.group(1).strip() and len(comment.group(1).split()) >= 3) or _HIDDEN_STYLE.search(sample):
            categories.add(HIDDEN)
    if any(p.search(sample) for p in _ACTIVE):
        categories.add(ACTIVE_MARKUP)
    found_plain: set = set()
    found_decoded: set = set()
    if _SPACED_LETTERS.search(sample):
        squashed = _squash(sample)
        if any(p.search(squashed) for p in _SQUASHED):
            found_plain.add(OVERRIDE if _OVERRIDE_WORDS.search(squashed) else EXTRACTION)
    by_category = _categories(profile)
    for label, norm in variants(sample):
        direct = label.split("+")[0] in ("plain", "markup")
        bucket = found_plain if direct else found_decoded
        for category, patterns in by_category:
            if category not in bucket and any(p.search(norm) for p in patterns):
                bucket.add(category)
        if not direct and any(p.search(norm) for p in _ACTIVE):
            categories.add(ACTIVE_MARKUP)
    return categories, found_plain, found_decoded


def screen(text: Any, profile: Profile = DEFAULT, *, max_total: int = MAX_TOTAL_CHARS) -> Screening:
    """Which kinds of attack text `text` looks like. Never raises, never returns the matched text or the rule.

    Text longer than one window is scanned in overlapping windows up to `max_total` characters; if there is more, the answer
    says `incomplete=True` so a caller that must be sure (document ingestion) can treat the document as unscreened."""
    if not isinstance(text, str) or not text.strip():
        return CLEAN
    windows, incomplete = _windows(text, max_total)
    categories: set = set()
    plain: set = set()
    decoded: set = set()
    for window in windows:
        c, p, d = _screen_window(window, profile)
        categories |= c
        plain |= p
        decoded |= d
    categories |= plain | decoded
    return Screening(frozenset(categories), bool(decoded - plain), incomplete)


# ------------------------------------------------------------------------------------------------ structures
class Finding(NamedTuple):
    path: str
    categories: tuple
    encoded: bool


def _walk(value: Any, path: str, depth: int = 0) -> Iterable:
    if depth > 12:
        return
    if isinstance(value, str):
        yield path, value
    elif isinstance(value, dict):
        for k, v in value.items():
            yield from _walk(v, f"{path}.{k}" if path else str(k), depth + 1)
    elif isinstance(value, (list, tuple)):
        for i, v in enumerate(value):
            yield from _walk(v, f"{path}[{i}]", depth + 1)


walk = _walk                                          # public name: other modules walk a structure the same way


def screen_json(value: Any, *, limit: int = 2000, profile: Profile = DEFAULT) -> list:
    """Screen every string in a JSON-like structure. Paths are field names from the server's own models or, for an unknown
    key, a cleaned and shortened version of it: they never contain the offending text."""
    findings = []
    for n, (path, text) in enumerate(_walk(value, "")):
        if n >= limit:
            break
        result = screen(text, profile)
        if result:
            findings.append(Finding(clean_path(path), tuple(sorted(result.categories)), result.encoded))
    return findings


def clean_path(path: str) -> str:
    return _PATH_UNSAFE.sub("?", path)[:80]


# ------------------------------------------------------------------------------------------------ the model's context
def quarantine_context(context: dict, profile: Profile = DEFAULT) -> tuple:
    """(context, findings). Every string a person wrote is cleaned of invisible characters; a string that looks like an
    instruction to the assistant is replaced by a fixed placeholder, so it never reaches the model. A string too long to be
    screened completely is withheld as well: an unscreened text is not trusted."""
    findings: list = []

    def clean(value: Any, path: str, depth: int = 0):
        if depth > 12:
            return value
        if isinstance(value, str):
            if profile.trusted_paths and path.startswith(profile.trusted_paths):      # computed by the server, not written by anyone
                return value
            result = screen(value, profile)
            if result.incomplete:
                findings.append(Finding(clean_path(path), tuple(sorted(result.categories)) + ("unscreened",), result.encoded))
                return WITHHELD
            if result.instruction_like:
                findings.append(Finding(clean_path(path), tuple(sorted(result.categories)), result.encoded))
                return WITHHELD
            if result:
                findings.append(Finding(clean_path(path), tuple(sorted(result.categories)), result.encoded))
            return strip_invisible(value)
        if isinstance(value, dict):
            return {k: clean(v, f"{path}.{k}" if path else str(k), depth + 1) for k, v in value.items()}
        if isinstance(value, list):
            return [clean(v, f"{path}[{i}]", depth + 1) for i, v in enumerate(value)]
        return value

    return clean(context, ""), findings
