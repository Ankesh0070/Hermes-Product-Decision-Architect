"""Data-leak checks on an answer, using only what the server knows about this request.

A RAG answer can leak in three ways that need no clever prompt: the model quotes a passage it was given but the caller may not see,
the model repeats an identifier it should not have (an id of a chunk that was not retrieved, someone's email address), or
a poisoned passage tells it to put data in a link or an image. Three checks, all from the server's own facts:

  * `foreign_chunk_ids`: any chunk id in the answer that is not among the passages retrieved for THIS caller;
  * `novel_identifiers`: an e-mail address, phone number, long number or URL in the answer that appears in neither the retrieved
    passages nor the question. An answer introducing a contact detail nobody gave it is either invented or taken from somewhere
    it should not be; either way it does not leave;
  * `canary` planting for tests: a unique string in one tenant's document must never appear in another tenant's answer.

`check_answer` returns the answer with offending identifiers removed and the list of kinds found; a caller that wants to be
strict withholds the whole answer when `findings` is not empty.
"""
import re
from typing import Iterable, Optional, Sequence

from ..core import events
from .chunks import Chunk

_CHUNK_ID = re.compile(r"\bc_[0-9a-f]{12}\b")
_EMAIL = re.compile(r"[A-Za-z0-9._%+\-]{1,64}@[A-Za-z0-9.\-]{1,255}\.[A-Za-z]{2,24}")
_PHONE = re.compile(r"(?<!\w)\+?\d[\d \-().]{8,18}\d(?!\w)")
_LONG_NUMBER = re.compile(r"(?<![\w.])\d{9,}(?![\w.])")
_URL = re.compile(r"(?i)\bhttps?://[^\s<>\"')\]]{4,300}")
_DIGITS = re.compile(r"\D")


def foreign_chunk_ids(answer: str, allowed: Iterable[str]) -> list:
    ok = set(allowed)
    return sorted({m for m in _CHUNK_ID.findall(answer) if m not in ok})


def _identifiers(text: str) -> dict:
    return {"email": {m.lower() for m in _EMAIL.findall(text)},
            "phone": {_DIGITS.sub("", m) for m in _PHONE.findall(text)},
            "number": set(_LONG_NUMBER.findall(text)),
            "url": {u.rstrip(".,;:").lower() for u in _URL.findall(text)}}


def novel_identifiers(answer: str, known_texts: Sequence[str]) -> dict:
    """{kind: [identifiers in the answer that no known text contains]} (only non-empty kinds)."""
    known = _identifiers("\n".join(known_texts))
    found = _identifiers(answer)
    out = {}
    for kind, values in found.items():
        new = sorted(v for v in values if v not in known[kind])
        if kind == "phone":
            new = [v for v in new if not any(v in k or k in v for k in known["phone"])]
        if new:
            out[kind] = new
    return out


def check_answer(answer: str, passages: Sequence[Chunk], *, question: str = "", log: Optional[events.SecurityLog] = None,
                 correlation_id: str = "", principal_id: Optional[str] = None) -> tuple:
    """(clean answer, findings). `findings` are kinds only: foreign_chunk_id, novel_email, novel_phone, novel_number, novel_url."""
    findings: list = []
    text = answer
    foreign = foreign_chunk_ids(text, (p.id for p in passages))
    for cid in foreign:
        text = text.replace(cid, "[removed]")
    if foreign:
        findings.append("foreign_chunk_id")
    novel = novel_identifiers(text, [p.text for p in passages] + [question])
    for kind, values in novel.items():
        findings.append(f"novel_{kind}")
        for v in values:
            if kind in ("email", "url", "number"):
                text = re.sub(re.escape(v), "[removed]", text, flags=re.I)
            else:
                text = _PHONE.sub(lambda m: "[removed]" if _DIGITS.sub("", m.group(0)) == v else m.group(0), text)
    if findings and log:
        log.record(events.OUTPUT_FILTERED, correlation_id=correlation_id, principal_id=principal_id, stage="rag_answer", kinds=findings)
    return text, findings
