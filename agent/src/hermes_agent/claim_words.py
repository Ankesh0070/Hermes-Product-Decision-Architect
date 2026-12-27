"""Does a text read as saying that something was done? English, Hinglish and Hindi, every pack tried on every clause.

A signal and nothing else. It decides no state, admits no text and blocks none: in `enforce` with an action journal the model's
words are not sent whatever this says, and what a write became is the journal's. A phrase it misses or wrongly reports changes a
counter. Standard library only, no I/O. docs/STEP1_WRITE_TRUTH_DESIGN.md section 7.
"""
import re
import unicodedata

from .claims import ACTION_WORDS


def _pattern(source: str) -> re.Pattern:
    return re.compile(unicodedata.normalize("NFKC", source))


# a denial clears only its own clause
_CLAUSES = _pattern(r"[.!?;\n\u0964]+|\b(?:but|however|although|lekin|magar|par)\b|(?<!\S)(?:पर|परंतु|लेकिन|मगर)(?!\S)")
_DENIAL = _pattern(r"\b(?:not|no|never|nothing|cannot|unable|failed|nahi|nahin|nhi|nahee)\b|n['\u2019]t\b|नहीं|नही|(?<!\S)(?:न|मत)(?!\S)")
_PACKS = (
    ("hinglish", _pattern(r"\b(?:ho ?(?:gaya|gayi|gaye|gya|gyi|chuka|chuki|chuke)|(?:kar|bhej|bana|hata|jod|badal|rakh|daal) ?"
                          r"(?:diya|diye|dia|di|chuka|chuki))\b")),
    ("hi", _pattern(r"हो ?(?:गया|गई|गए|चुका|चुकी)|(?:कर|भेज|बना|हटा|जोड़|बदल|रख|सहेज) ?(?:दिया|दिए|दी|चुका|चुकी)")),
    ("mark", _pattern(r"[\u2705\u2714\u2611]")),
)


def signals(text: str) -> tuple:
    """The packs that found a claim in some clause: a sorted tuple of "en", "hinglish", "hi" and "mark"."""
    plain = "".join(ch for ch in unicodedata.normalize("NFKC", text) if unicodedata.category(ch) != "Cf").casefold()
    found: set = set()
    for clause in _CLAUSES.split(plain):
        clause = " ".join(clause.split())
        if not clause or _DENIAL.search(clause):
            continue
        if ACTION_WORDS.intersection(re.findall(r"[a-z]+", clause)):
            found.add("en")
        found.update(name for name, pattern in _PACKS if pattern.search(clause))
    return tuple(sorted(found))


__all__ = ["signals"]
