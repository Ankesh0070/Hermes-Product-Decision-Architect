"""An answer may only lean on what was retrieved, and the server checks that, not the model.

The model is asked to cite passages as [c_0123456789ab]. This module reads the citations back:

  * a citation that names a passage that was NOT retrieved for this request is removed (and recorded): a model can invent an id,
    and a poisoned passage can ask for one to be cited;
  * a quoted span of eight or more words must appear in a passage the answer cites, otherwise it is reported as unsupported
    (a fabricated or misattributed quote);
  * an answer with no valid citation at all is not a grounded answer: with `require_citations` the caller gets `ok=False` and
    should show a fixed "I can't answer that from the available documents" instead.

This proves that the answer POINTS at retrieved text and that its quotes are real. It cannot prove that the answer is true or
that the cited passage supports the sentence it is attached to; that needs a person or a stronger model (docs/RAG_SECURITY.md).
"""
import re
from dataclasses import dataclass
from typing import Optional, Sequence

from ..core import events
from .chunks import Chunk

_CITATION = re.compile(r"\[(c_[0-9a-f]{12})\]")
_QUOTE = re.compile(r"[\"“]([^\"“”]{20,600})[\"”]")
_WS = re.compile(r"\s+")
REFUSAL = "I can't answer that from the documents available to you."


@dataclass(frozen=True)
class CitationResult:
    text: str                           # the answer with invalid citations removed
    cited: tuple                        # valid ids the answer cites
    rejected: tuple                     # ids cited that were not retrieved
    unsupported_quotes: int
    ok: bool                            # grounded: at least one valid citation, no unsupported quote


def _norm(text: str) -> str:
    return _WS.sub(" ", text).strip().casefold()


def verify_answer(answer: str, passages: Sequence[Chunk], *, require_citations: bool = True, min_quote_words: int = 8,
                  log: Optional[events.SecurityLog] = None, correlation_id: str = "", principal_id: Optional[str] = None) -> CitationResult:
    by_id = {p.id: p for p in passages}
    cited, rejected = [], []

    def keep(match):
        cid = match.group(1)
        if cid in by_id:
            cited.append(cid)
            return match.group(0)
        rejected.append(cid)
        return ""

    text = _CITATION.sub(keep, answer)
    text = re.sub(r"[ \t]{2,}", " ", text)
    supported_text = _norm(" ".join(by_id[c].text for c in set(cited)))
    unsupported = 0
    for m in _QUOTE.finditer(text):
        quote = _norm(m.group(1))
        if len(quote.split()) >= min_quote_words and quote not in supported_text:
            unsupported += 1
    ok = (bool(cited) or not require_citations) and unsupported == 0
    if log and (rejected or unsupported):
        log.record(events.CITATION_REJECTED, correlation_id=correlation_id, principal_id=principal_id,
                   rejected=len(rejected), unsupported_quotes=unsupported)
    return CitationResult(text, tuple(dict.fromkeys(cited)), tuple(dict.fromkeys(rejected)), unsupported, ok)
