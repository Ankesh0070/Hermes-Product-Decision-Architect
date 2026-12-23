"""Refuses strings that are known to show a person something other than what a program receives. Passing is not proof that a
string reads as what it is.

Used on the arguments of a call that somebody has to approve. The answer is yes or no: nothing here rewrites a string, because
what is approved has to be what runs. It refuses

  * characters with no visible form: format and control characters (a line break is allowed), default-ignorable characters,
    variation selectors, fillers, blank glyphs, private-use and unassigned code points;
  * spaces that pass for another space: any space other than U+0020, a space at either end, a space before a line break;
  * two spellings that look the same: text that is not in NFC, a combining mark with nothing to sit on, the same mark twice,
    more than four marks in a row;
  * look-alike letters inside one word: Latin mixed with Cyrillic, Greek, Armenian, Cherokee, Coptic, full-width or
    mathematical letters;
  * letters and digits that are another form of ASCII ones (small roman numerals, full-width and mathematical forms,
    ligatures), and a short list of Latin letters that imitate ASCII ones;
  * digits of two different digit systems inside one word;
  * mixed direction: right-to-left letters and left-to-right letters in the same string.

The joiners and the emoji selectors are part of ordinary writing, so they pass in the places where writing uses them: a joiner
after a virama (Indic scripts), ZWNJ between two Arabic-script letters that would otherwise join (Persian, Urdu), ZWJ between two
emoji, and U+FE0E / U+FE0F after a symbol. With some fonts or emoji they then change nothing that can be seen.

It also misses look-alikes that are on none of its lists, a whole word in one script that imitates a word in another, and the
way digits and punctuation move around text that is right-to-left only. docs/AGENT_PLANNING.md lists the gaps.

These rules are what applies to text a person approves when the application has opted in to other than ASCII; the default
(`PlanPolicy.approval_text="ascii"`) refuses every non-ASCII character on top of them.
`ApprovalRequest.payload_json` shows every non-ASCII character as an escape.
"""
import unicodedata

# Default_Ignorable_Code_Point from the Unicode character database (the standard library does not expose the property)
_IGNORABLE = ((0x00AD, 0x00AD), (0x034F, 0x034F), (0x061C, 0x061C), (0x115F, 0x1160), (0x17B4, 0x17B5), (0x180B, 0x180F),
              (0x200B, 0x200F), (0x202A, 0x202E), (0x2060, 0x206F), (0x3164, 0x3164), (0xFE00, 0xFE0F), (0xFEFF, 0xFEFF),
              (0xFFA0, 0xFFA0), (0xFFF0, 0xFFF8), (0x1BCA0, 0x1BCA3), (0x1D173, 0x1D17A), (0xE0000, 0xE0FFF))
_BLANK = frozenset({0x2800, 0xFFFC, 0x13441, 0x13442, 0x16FE4, 0x1D159})       # drawn as nothing, though not "ignorable"
_ZWNJ, _ZWJ, _SELECTORS = "\u200c", "\u200d", "\ufe0e\ufe0f"
_VIRAMA = 9                                                                    # canonical combining class
_MAX_MARKS = 4
# Arabic-script letters that do not join the letter after them: a ZWNJ there changes nothing a person can see
_RIGHT_JOINING = ((0x0621, 0x0625), (0x0627, 0x0627), (0x0629, 0x0629), (0x062F, 0x0632), (0x0648, 0x0648), (0x0671, 0x0677),
                  (0x0688, 0x0699), (0x06C0, 0x06C0), (0x06C3, 0x06CB), (0x06CD, 0x06CD), (0x06CF, 0x06CF), (0x06D2, 0x06D3),
                  (0x06D5, 0x06D5), (0x06EE, 0x06EF), (0x0759, 0x075B), (0x076B, 0x076C), (0x0771, 0x0771), (0x0773, 0x0774),
                  (0x0778, 0x0779), (0x08AA, 0x08AC), (0x08AE, 0x08AE), (0x08B1, 0x08B2), (0x08B9, 0x08B9))
_EMOJI = ((0x2600, 0x27BF), (0x2B00, 0x2BFF), (0x1F000, 0x1FAFF))
_CONFUSABLE_SCRIPTS = frozenset({"LATIN", "CYRILLIC", "GREEK", "ARMENIAN", "CHEROKEE", "COPTIC", "FULLWIDTH", "MATHEMATICAL"})
# Latin letters that are drawn like an ASCII one and have no compatibility mapping to say so. A short list, not a complete one.
_IMITATORS = frozenset("\u0251\u0261\u01c0")                                    # alpha for a, script g for g, a click for l
_ORDINALS = frozenset("\u00aa\u00ba")                                           # Spanish ordinals: visibly raised, so allowed
_RIGHT_TO_LEFT = frozenset({"R", "AL"})                                         # Unicode bidirectional classes of strong letters


def _within(code: int, ranges: tuple) -> bool:
    return any(low <= code <= high for low, high in ranges)


def _arabic_letter(ch: str) -> bool:
    return unicodedata.name(ch, "").startswith("ARABIC LETTER") and ord(ch) not in (0x0621, 0x0674)


def _neighbour(text: str, index: int, step: int) -> str:
    """The nearest character in that direction that is not a non-spacing mark, or ""."""
    index += step
    while 0 <= index < len(text) and unicodedata.category(text[index]) == "Mn":
        index += step
    return text[index] if 0 <= index < len(text) else ""


def _emoji_before(text: str, index: int) -> bool:
    if index > 0 and text[index - 1] in _SELECTORS:
        index -= 1
    return index > 0 and (_within(ord(text[index - 1]), _EMOJI) and unicodedata.category(text[index - 1]) in ("So", "Sk"))


def _joiner_shows(text: str, index: int) -> bool:
    before = text[index - 1] if index else ""
    after = text[index + 1] if index + 1 < len(text) else ""
    if before and unicodedata.combining(before) == _VIRAMA:      # a ZWNJ there shows only if a letter of the script follows
        return text[index] == _ZWJ or (unicodedata.category(after or " ")[0] == "L" and not after.isascii())
    if text[index] == _ZWNJ:
        left, right = _neighbour(text, index, -1), _neighbour(text, index, 1)
        return bool(left and right) and _arabic_letter(left) and not _within(ord(left), _RIGHT_JOINING) and _arabic_letter(right)
    return _emoji_before(text, index) and bool(after) and _within(ord(after), _EMOJI) and unicodedata.category(after) == "So"


def _selector_shows(text: str, index: int) -> bool:
    before = text[index - 1] if index else ""
    if not before:
        return False
    if before in "0123456789#*":                                               # keycap: digit, selector, U+20E3
        return text[index + 1:index + 2] == "\u20e3"
    return unicodedata.category(before) == "So"


def _character_problem(text: str, index: int) -> bool:
    ch = text[index]
    if ch in (_ZWNJ, _ZWJ):
        return not _joiner_shows(text, index)
    if ch in _SELECTORS:
        return not _selector_shows(text, index)
    if ch == "\n" or ch == " ":
        return False
    code, category = ord(ch), unicodedata.category(ch)
    return category[0] in "CZ" or code in _BLANK or _within(code, _IGNORABLE)


def _marks_problem(text: str) -> bool:
    run, previous = 0, ""
    for ch in text:
        category = unicodedata.category(ch)
        if category[0] == "M" and ch not in _SELECTORS:
            run += 1
            if not previous or previous.isspace() or run > _MAX_MARKS or (category == "Mn" and ch == previous):
                return True
        else:
            run = 0
        previous = ch
    return False


def _mixed_word(text: str) -> bool:
    scripts: set = set()
    for ch in text + " ":
        kind = unicodedata.category(ch)[0]
        if kind == "L":
            script = unicodedata.name(ch, "?").split(" ")[0]
            if script in _CONFUSABLE_SCRIPTS:
                scripts.add(script)
        elif kind not in "MN" and ch not in (_ZWNJ, _ZWJ):                     # the word ends here (digits do not end it)
            if len(scripts) > 1:
                return True
            scripts = set()
    return False


def _ascii_imitation(ch: str) -> bool:
    if ch in _IMITATORS:
        return True
    category = unicodedata.category(ch)
    if ch.isascii() or ch in _ORDINALS or not (category[0] == "L" or category in ("Nd", "Nl")):
        return False
    plain = unicodedata.normalize("NFKC", ch)
    return plain != ch and plain.isascii() and plain.isalnum()


def _mixed_digits(text: str) -> bool:
    zeros: set = set()                                                          # one per digit system seen in this word
    for ch in text + " ":
        category = unicodedata.category(ch)
        if category == "Nd":
            zeros.add(ord(ch) - unicodedata.decimal(ch))
        elif category[0] not in "LMN" and ch not in (_ZWNJ, _ZWJ):
            if len(zeros) > 1:
                return True
            zeros = set()
    return False


def _mixed_direction(text: str) -> bool:
    kinds = {unicodedata.bidirectional(ch) for ch in text}
    return "L" in kinds and bool(kinds & _RIGHT_TO_LEFT)


def is_unambiguous(text: str) -> bool:
    if text != text.strip() or " \n" in text or unicodedata.normalize("NFC", text) != text:
        return False
    if any(_character_problem(text, i) for i in range(len(text))):
        return False
    if any(_ascii_imitation(ch) for ch in text):
        return False
    return not (_marks_problem(text) or _mixed_word(text) or _mixed_digits(text) or _mixed_direction(text))


__all__ = ["is_unambiguous"]
