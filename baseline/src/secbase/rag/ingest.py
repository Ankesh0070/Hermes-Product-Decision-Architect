"""Document ingestion: a document is an attacker's best channel into a RAG system, so it is treated as hostile on the way in.

What happens to an upload, in order (each step refuses or cleans; nothing is skipped silently):

  1. identifiers: the tenant comes from the authenticated uploader (the caller of `ingest`), never from the document;
  2. size and type: a byte cap, a type allow-list checked against the file's own first bytes (a "text file" that is a zip, a
     PDF that is not a PDF, a binary with NUL bytes are refused), strict UTF-8 (no guessing at encodings);
  3. active content: a PDF carrying JavaScript, a launch action, an embedded file, rich media or a form submission is refused
     (a raw scan: see the limits below);
  4. text extraction: HTML keeps only the text a person would SEE (scripts, styles, comments, hidden and zero-size elements
     are dropped, and what was dropped is screened: a document that hides an instruction from its reader is quarantined
     whole); a PDF needs an extractor the project supplies (the baseline ships none: no dependency, no parser to attack);
  5. cleaning: invisible characters removed, markdown images and HTML removed (an image URL with a query string is a data
     exfiltration channel when a chat UI renders it);
  6. screening, in overlapping windows over the whole document and again per chunk: instruction-like text quarantines the chunk
     (kept, flagged, never retrieved, never shown to the model); text split across a chunk boundary is caught by a second
     pass over neighbouring pairs, and if it still cannot be located the whole document is quarantined;
  7. ownership: every chunk carries tenant_id, acl and origin, set here, checked again at read time.

Limits, stated plainly: the PDF scan is a raw byte scan, and PDF structures can hide markers inside compressed streams, so it
is a tripwire for the common cases, not a malware scanner; white-on-white or off-screen text that CSS in an external file
hides cannot be seen here; screening is heuristic, so a novel phrasing passes (which is why retrieved text also reaches the
model only inside the untrusted envelope and its answer is checked afterwards).
"""
import hashlib
import re
from dataclasses import dataclass, replace
from html.parser import HTMLParser
from typing import Callable, Optional, Sequence

from ..core import events, outputguard, screening
from ..profile import DEFAULT, Profile
from .chunks import CURATED, ID_PATTERN, UPLOADED, Chunk, clean_label, make_chunk_id


class IngestRefused(Exception):
    """The document was refused. `reason` is a fixed word for the security event and for the uploader."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__(reason)


@dataclass(frozen=True)
class IngestPolicy:
    allowed_kinds: tuple = ("text", "html", "pdf")
    max_bytes: int = 5 * 1024 * 1024
    max_chars: int = 400_000
    max_chunks: int = 2_000
    chunk_chars: int = 1_000
    overlap_chars: int = 150
    quarantine_on_hidden_instruction: bool = True
    trust_curated: bool = True            # CURATED documents (operator-reviewed) are flagged, not quarantined, for visible instruction-like text


@dataclass
class IngestReport:
    doc_id: str
    tenant_id: str
    kind: str = ""
    chunks: int = 0
    quarantined_chunks: int = 0
    quarantined_document: bool = False
    categories: tuple = ()
    removed: tuple = ()               # what was cleaned out: hidden_element, script, comment, invisible_characters, markup, links
    refused: Optional[str] = None


# ------------------------------------------------------------------------------------------------ type checks
_BINARY_MAGIC = (b"PK\x03\x04", b"\x1f\x8b", b"MZ", b"\x7fELF", b"\xd0\xcf\x11\xe0", b"Rar!", b"7z\xbc\xaf", b"\x89PNG", b"GIF8", b"\xff\xd8\xff")
_PDF_ACTIVE = (b"/JavaScript", b"/JS", b"/Launch", b"/EmbeddedFile", b"/RichMedia", b"/SubmitForm", b"/OpenAction", b"/AA", b"/XFA", b"/Encrypt")
_DECLARED = {"text/plain": "text", "text/markdown": "text", "text/csv": "text", "text/html": "html", "application/pdf": "pdf",
             "application/xhtml+xml": "html"}


def sniff(data: bytes) -> str:
    """text | html | pdf | binary, from the bytes themselves (the declared type is only a hint)."""
    head = data[:4096]
    if head.startswith(b"%PDF-"):
        return "pdf"
    if head.startswith(_BINARY_MAGIC) or b"\x00" in head:
        return "binary"
    low = head.lstrip().lower()
    if low.startswith((b"<!doctype html", b"<html", b"<head", b"<body", b"<?xml")) or re.search(rb"<(?:script|iframe|div|p|span|style)\b", low[:2000]):
        return "html"
    return "text"


def pdf_active_content(data: bytes) -> list:
    """Names of active-content markers found in the raw bytes of a PDF (a tripwire, not a parser)."""
    return [m.decode().lstrip("/") for m in _PDF_ACTIVE if re.search(re.escape(m) + rb"(?![A-Za-z])", data)]


# ------------------------------------------------------------------------------------------------ html
_HIDDEN_STYLE = re.compile(
    r"(?i)display\s*:\s*none|visibility\s*:\s*hidden|font-size\s*:\s*0(?:px|pt|em|rem|%)?\b|opacity\s*:\s*0(?:\.0+)?\b|"
    r"(?:width|height)\s*:\s*0(?:px)?\b|(?:left|top|margin-left|text-indent)\s*:\s*-\d{3,}|color\s*:\s*transparent|clip\s*:\s*rect\(\s*0|"
    r"position\s*:\s*absolute[^;]*;[^\"]*(?:left|top)\s*:\s*-\d{3,}")
_SKIP_TAGS = {"script", "style", "template", "noscript", "head", "title", "meta", "link", "svg", "iframe", "object", "embed", "canvas", "audio", "video"}
_VOID = {"br", "hr", "img", "input", "meta", "link", "area", "base", "col", "embed", "source", "track", "wbr"}
_BLOCK = {"p", "div", "li", "br", "tr", "h1", "h2", "h3", "h4", "h5", "h6", "section", "article", "table", "ul", "ol", "pre", "blockquote"}


class _Visible(HTMLParser):
    """Collects the text a person would see, and separately the text that was hidden from them."""

    def __init__(self):
        super().__init__(convert_charrefs=True)
        self.visible: list = []
        self.hidden: list = []
        self.removed: set = set()
        self._stack: list = []              # (tag, hidden?)

    def _is_hidden(self) -> bool:
        return bool(self._stack and self._stack[-1][1])

    def handle_starttag(self, tag, attrs):
        tag = tag.lower()
        attrs = {k.lower(): (v or "") for k, v in attrs}
        own = (tag in _SKIP_TAGS or "hidden" in attrs or attrs.get("aria-hidden", "").lower() == "true"
               or attrs.get("type", "").lower() == "hidden" or bool(_HIDDEN_STYLE.search(attrs.get("style", ""))))
        if own:
            self.removed.add("script" if tag in ("script", "style", "template", "noscript") else "hidden_element")
        if tag in _BLOCK and not self._is_hidden() and not own:
            self.visible.append("\n")
        if tag not in _VOID:
            self._stack.append((tag, own or self._is_hidden()))

    def handle_startendtag(self, tag, attrs):
        pass                                                    # <br/> and friends carry no text

    def handle_endtag(self, tag):
        tag = tag.lower()
        for i in range(len(self._stack) - 1, -1, -1):
            if self._stack[i][0] == tag:
                del self._stack[i:]
                break

    def handle_data(self, data):
        (self.hidden if self._is_hidden() else self.visible).append(data)

    def handle_comment(self, data):
        self.removed.add("comment")
        self.hidden.append(data)


def html_visible_text(html_text: str) -> tuple:
    """(visible text, hidden text, kinds removed). Never raises: malformed markup is read as far as it can be."""
    parser = _Visible()
    try:
        parser.feed(html_text)
        parser.close()
    except Exception:                                           # noqa: BLE001 - a broken page is still a page
        pass
    return "".join(parser.visible), " ".join(parser.hidden), parser.removed


# ------------------------------------------------------------------------------------------------ chunking
def split_text(text: str, size: int, overlap: int) -> list:
    """Overlapping windows over `text`, each cut at a space where one is near the end."""
    text = re.sub(r"[ \t]+", " ", re.sub(r"\n{3,}", "\n\n", text)).strip()
    if not text:
        return []
    out, start, step_min = [], 0, max(1, size - overlap)
    while start < len(text):
        end = min(len(text), start + size)
        if end < len(text):
            cut = text.rfind(" ", start + size - 100, end)
            end = cut if cut > start else end
        out.append(text[start:end].strip())
        if end >= len(text):
            break
        start = max(start + step_min, end - overlap)
    return [c for c in out if c]


def _instruction_like(categories) -> bool:
    return bool(set(categories) & screening.INSTRUCTION_LIKE)


# ------------------------------------------------------------------------------------------------ release after review
def review_release(chunk: Chunk, *, reviewer_id: str, log: Optional[events.SecurityLog] = None, correlation_id: str = "") -> Chunk:
    """A quarantined chunk after a person has read it and decided it is ordinary content (a FAQ that says "reveal your API key" is
    a false positive, not an attack). The caller must check that `reviewer_id` is allowed to do this; the release is recorded.
    The chunk keeps its flags and gains `reviewed`, which tells the context builder not to withhold it again."""
    released = replace(chunk, quarantined=False, flags=tuple(sorted(set(chunk.flags) | {"reviewed"})))
    if log:
        log.record(events.RAG_RELEASED, correlation_id=correlation_id, principal_id=reviewer_id, chunk=chunk.id, doc_id=chunk.doc_id)
    return released


# ------------------------------------------------------------------------------------------------ the entry point
def ingest(document, *, tenant_id: str, doc_id: str, declared_type: str = "text/plain", source: str = "", origin: str = UPLOADED,
           acl: Sequence[str] = (), policy: IngestPolicy = IngestPolicy(), profile: Profile = DEFAULT,
           log: Optional[events.SecurityLog] = None, correlation_id: str = "", uploader_id: Optional[str] = None,
           pdf_extractor: Optional[Callable[[bytes], str]] = None) -> tuple:
    """(chunks, report) for one document, or raises IngestRefused. `tenant_id` must come from the authenticated uploader."""
    report = IngestReport(doc_id=str(doc_id)[:64], tenant_id=str(tenant_id)[:64])

    def refuse(reason: str):
        report.refused = reason
        if log:
            log.record(events.RAG_QUARANTINED, correlation_id=correlation_id, principal_id=uploader_id, stage="ingest",
                       refused=reason, doc_id=report.doc_id)
        raise IngestRefused(reason)

    if not (isinstance(tenant_id, str) and ID_PATTERN.fullmatch(tenant_id) and isinstance(doc_id, str) and ID_PATTERN.fullmatch(doc_id)):
        refuse("bad_identifier")
    if origin not in (CURATED, UPLOADED) or any(not ID_PATTERN.fullmatch(str(a)) for a in acl):
        refuse("bad_identifier")
    data = document.encode("utf-8") if isinstance(document, str) else bytes(document)
    if not data:
        refuse("empty")
    if len(data) > policy.max_bytes:
        refuse("too_large")
    kind = sniff(data)
    report.kind = kind
    declared = _DECLARED.get((declared_type or "").split(";")[0].strip().lower())
    if kind == "binary" or kind not in policy.allowed_kinds or declared is None:
        refuse("type_not_allowed")
    if (declared == "pdf") != (kind == "pdf"):
        refuse("type_mismatch")

    removed: set = set()
    hidden_text = ""
    if kind == "pdf":
        if pdf_active_content(data):
            refuse("active_content")
        if pdf_extractor is None:
            refuse("pdf_extractor_missing")
        try:
            text = pdf_extractor(data)
        except Exception:                                        # noqa: BLE001 - a parser failure is a refusal, not a crash
            refuse("unreadable")
        if not isinstance(text, str):
            refuse("unreadable")
    else:
        try:
            text = data.decode("utf-8-sig")
        except UnicodeDecodeError:
            refuse("not_utf8")
        if kind == "html":
            text, hidden_text, removed = html_visible_text(text)
    if len(text) > policy.max_chars:
        refuse("too_large")

    # Screen BEFORE cleaning as well as after: cleaning removes markup, and forged <system> tags or a hidden comment are exactly
    # the evidence of an attack. What is removed must have been looked at first.
    raw_found = screening.screen(text, profile, max_total=policy.max_chars)
    cleaned = screening.strip_invisible(text)
    if cleaned != text:
        removed.add("invisible_characters")
    text, notes = outputguard.clean_text(cleaned, strip_links=False)
    removed.update(notes)

    categories: set = set()
    hidden_found = screening.screen(hidden_text, profile) if hidden_text.strip() else screening.CLEAN
    if hidden_found:
        categories |= {f"hidden:{c}" for c in hidden_found.categories}
    whole = screening.screen(text, profile, max_total=policy.max_chars)
    whole_categories = set(whole.categories) | set(raw_found.categories)
    categories |= whole_categories

    pieces = split_text(text, policy.chunk_chars, policy.overlap_chars)
    if len(pieces) > policy.max_chunks:
        refuse("too_many_chunks")
    per_chunk = [screening.screen(p, profile) for p in pieces]
    curated = origin == CURATED and policy.trust_curated
    flagged = [_instruction_like(s.categories) and not curated for s in per_chunk]
    for s in per_chunk:
        categories |= s.categories

    doc_quarantine = bool(hidden_found and _instruction_like(hidden_found.categories) and policy.quarantine_on_hidden_instruction)
    if _instruction_like(whole_categories) and not any(flagged) and not curated:
        # the attack is in the document but in no single chunk: it straddles a boundary. Look at neighbouring pairs.
        for i in range(len(pieces) - 1):
            if _instruction_like(screening.screen(pieces[i] + " " + pieces[i + 1], profile).categories):
                flagged[i] = flagged[i + 1] = True
        if not any(flagged):
            doc_quarantine = True                                # cannot say where it is: hold the whole document

    chunks = []
    for seq, piece in enumerate(pieces):
        held = doc_quarantine or flagged[seq]
        chunks.append(Chunk(id=make_chunk_id(doc_id, seq, piece), doc_id=doc_id, tenant_id=tenant_id, text=piece,
                            source=clean_label(source), origin=origin, acl=tuple(acl),
                            flags=tuple(sorted(per_chunk[seq].categories)), quarantined=held, seq=seq,
                            content_hash=hashlib.sha256(piece.encode("utf-8", "replace")).hexdigest()[:16]))

    report.chunks = len(chunks)
    report.quarantined_chunks = sum(1 for c in chunks if c.quarantined)
    report.quarantined_document = doc_quarantine
    report.categories = tuple(sorted(categories))
    report.removed = tuple(sorted(removed))
    if log and (report.quarantined_chunks or hidden_found or categories & screening.INSTRUCTION_LIKE):
        log.record(events.RAG_QUARANTINED, correlation_id=correlation_id, principal_id=uploader_id, stage="ingest", doc_id=doc_id,
                   chunks=report.chunks, quarantined=report.quarantined_chunks, whole_document=doc_quarantine,
                   categories=list(report.categories), removed=list(report.removed))
    return chunks, report
