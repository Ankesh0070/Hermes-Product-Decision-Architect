"""A retrieved passage, with the facts the security decisions are made from.

Everything a chunk says is untrusted text. What is NOT untrusted is who owns it: `tenant_id` and `acl` are set by the server at
ingestion from the authenticated uploader, never from the document and never from a request parameter, and they are checked
again on every read.
"""
import hashlib
import re
from dataclasses import dataclass, field

ID_PATTERN = re.compile(r"[A-Za-z0-9_.:\-]{1,64}")
CHUNK_ID_PATTERN = re.compile(r"c_[0-9a-f]{12}")

CURATED = "curated"            # put there by the operator (a reviewed knowledge base)
UPLOADED = "uploaded"          # put there by a user or fetched from the outside: lower trust, always


@dataclass(frozen=True)
class Chunk:
    id: str
    doc_id: str
    tenant_id: str
    text: str
    source: str = ""                  # a cleaned label for people (file name): untrusted too
    origin: str = UPLOADED            # CURATED or UPLOADED
    acl: tuple = ()                   # principal or group ids allowed in addition to the tenant check; () = whole tenant
    flags: tuple = ()                 # screening categories found at ingestion
    quarantined: bool = False         # held back from retrieval and from the model
    seq: int = 0
    content_hash: str = field(default="")

    def __post_init__(self):
        if not CHUNK_ID_PATTERN.fullmatch(self.id):
            raise ValueError("a chunk id is c_ followed by 12 hex digits")
        if not ID_PATTERN.fullmatch(self.tenant_id) or not ID_PATTERN.fullmatch(self.doc_id):
            raise ValueError("tenant_id and doc_id are plain identifiers")


def make_chunk_id(doc_id: str, seq: int, text: str) -> str:
    return "c_" + hashlib.sha256(f"{doc_id}\x00{seq}\x00{text}".encode("utf-8", "replace")).hexdigest()[:12]


def clean_label(label: str) -> str:
    """A file name or title as a short plain label: no markup, no path separators, no control characters."""
    label = re.sub(r"[^\w .,:()\-]", "", label or "", flags=re.UNICODE)
    return re.sub(r"\s+", " ", label).strip()[:80]
