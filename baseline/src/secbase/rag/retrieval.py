"""Retrieval that cannot return another tenant's text, however the question is worded.

The rule is: who may read what is decided by the SERVER from the authenticated caller, in three places, so that one bug is not
a leak.

  1. the filter the backend receives always carries the caller's tenant, applied last; a request can add narrowing filters
     from a short allow-list but can never name or replace the tenant, the ACL or the quarantine flag;
  2. every chunk the backend returns is checked again here (tenant, ACL, quarantine). A chunk that fails is dropped and
     recorded as RAG_TENANT_VIOLATION: it means the index or the backend is wrong, or someone is probing;
  3. no caller, no tenant: the call is refused (fail closed), never answered with "everything".

The caller is told nothing about what was dropped: the answer to "is there a document I may not see" is the same as to "is there
no such document".

A backend is anything with `search(query, *, k, filters) -> sequence of Chunk`. For strong isolation prefer one index (or one
namespace) per tenant and let the backend honour `filters["tenant_id"]` by construction; a shared index with a metadata filter
is only as strong as the backend's filter, which is why step 2 exists. See docs/RAG_SECURITY.md.
"""
import re
from collections import OrderedDict
from dataclasses import dataclass
from typing import Any, Mapping, Optional, Protocol, Sequence

from ..core import events, screening
from ..profile import DEFAULT, Profile
from .chunks import ID_PATTERN, Chunk


class RetrievalDenied(Exception):
    """Refused before any search ran. `reason` is a fixed word for the security event."""

    def __init__(self, reason: str):
        self.reason = reason
        super().__init__("retrieval refused")


@dataclass(frozen=True)
class Caller:
    """The authenticated caller, as the server knows them (never built from a request body)."""
    id: str
    tenant_id: str
    groups: tuple = ()


class Backend(Protocol):
    def search(self, query: str, *, k: int, filters: Mapping[str, Any]) -> Sequence[Chunk]: ...


def may_read(chunk: Chunk, caller: Caller) -> bool:
    if chunk.quarantined or chunk.tenant_id != caller.tenant_id:
        return False
    return not chunk.acl or caller.id in chunk.acl or bool(set(chunk.acl) & set(caller.groups))


class SecureRetriever:
    def __init__(self, backend: Backend, *, log: Optional[events.SecurityLog] = None, profile: Profile = DEFAULT,
                 allowed_filter_keys: frozenset = frozenset({"doc_id", "origin"}), max_k: int = 10, over_fetch: int = 3,
                 max_query_chars: int = 2000):
        self.backend, self.log, self.profile = backend, log, profile
        self.allowed_filter_keys, self.max_k, self.over_fetch, self.max_query = allowed_filter_keys, max_k, over_fetch, max_query_chars
        self.violations = 0                 # chunks the backend returned that the caller may not read (should stay 0)

    def _deny(self, caller: Optional[Caller], reason: str, correlation_id: str) -> RetrievalDenied:
        if self.log:
            self.log.record(events.AUTHZ_DENIED, correlation_id=correlation_id, principal_id=getattr(caller, "id", None),
                            reason=reason, stage="retrieval")
        return RetrievalDenied(reason)

    def retrieve(self, caller: Optional[Caller], query: Any, *, k: int = 5, filters: Optional[Mapping] = None,
                 correlation_id: str = "") -> list:
        if caller is None or not isinstance(caller, Caller) or not ID_PATTERN.fullmatch(str(caller.tenant_id or "")) \
                or not ID_PATTERN.fullmatch(str(caller.id or "")):
            raise self._deny(caller, "no_caller", correlation_id)
        if not isinstance(query, str) or not query.strip() or len(query) > self.max_query or "\x00" in query:
            raise self._deny(caller, "bad_query", correlation_id)
        if not isinstance(k, int) or isinstance(k, bool) or not 1 <= k <= self.max_k:
            raise self._deny(caller, "bad_k", correlation_id)
        user_filters = dict(filters or {})
        extra = set(user_filters) - self.allowed_filter_keys
        if extra:
            raise self._deny(caller, "filter_key", correlation_id)
        for key, value in user_filters.items():
            if not isinstance(value, (str, int)) or isinstance(value, bool) or (isinstance(value, str) and len(value) > 64):
                raise self._deny(caller, f"filter_value:{key}", correlation_id)
        found = screening.screen(query, self.profile)
        if self.log and found:
            self.log.record(events.SUSPICIOUS_INPUT, correlation_id=correlation_id, principal_id=caller.id, stage="query",
                            categories=sorted(found.categories))
        server_filters = {**user_filters, "tenant_id": caller.tenant_id}                 # applied last: nothing can override it
        try:
            raw = list(self.backend.search(query, k=min(self.max_k * self.over_fetch, k * self.over_fetch), filters=server_filters))
        except Exception:                                                              # noqa: BLE001 - the store's error text is not for the caller
            if self.log:
                self.log.record(events.INTERNAL_ERROR, correlation_id=correlation_id, principal_id=caller.id, stage="retrieval")
            raise RetrievalDenied("backend_error") from None
        out, seen = [], set()
        for chunk in raw:
            if chunk.id in seen:
                continue
            seen.add(chunk.id)
            if not may_read(chunk, caller):
                if chunk.tenant_id != caller.tenant_id:
                    self.violations += 1
                    if self.log:
                        self.log.record(events.RAG_TENANT_VIOLATION, correlation_id=correlation_id, principal_id=caller.id,
                                        chunk=chunk.id)
                continue
            out.append(chunk)
            if len(out) == k:
                break
        return out


# ------------------------------------------------------------------------------------------------ a reference backend
_WORDS = re.compile(r"[^\W_]{2,}", re.UNICODE)


class InMemoryBackend:
    """A small keyword-overlap index, honest about being a reference: it is what the tests and the examples use. It honours
    `filters` exactly (every key must match). A real backend (Chroma, FAISS, pgvector, ...) must do the same or the second
    check in SecureRetriever will start recording violations."""

    def __init__(self):
        self._chunks: list = []

    def add(self, chunks: Sequence[Chunk]) -> None:
        self._chunks.extend(chunks)

    def __len__(self) -> int:
        return len(self._chunks)

    def search(self, query: str, *, k: int, filters: Mapping[str, Any]) -> list:
        terms = {w.casefold() for w in _WORDS.findall(query)}
        scored = []
        for c in self._chunks:
            if any(getattr(c, key, None) != value for key, value in filters.items()):
                continue
            score = len(terms & {w.casefold() for w in _WORDS.findall(c.text)})
            if score:
                scored.append((score, c.seq, c))
        scored.sort(key=lambda t: (-t[0], t[1]))
        return [c for _s, _q, c in scored[:k]]


class LeakyBackend(InMemoryBackend):
    """A deliberately broken backend that ignores the tenant filter: the test double that proves SecureRetriever's second check."""

    def search(self, query: str, *, k: int, filters: Mapping[str, Any]) -> list:
        return super().search(query, k=k, filters={})


# ------------------------------------------------------------------------------------------------ a cache that cannot cross tenants
class TenantCache:
    """A small LRU for retrieval results whose key includes the tenant and the ACL identity of the caller. A cache keyed by the
    query alone is the classic way one tenant is served another tenant's answer."""

    def __init__(self, max_items: int = 512):
        self._items: "OrderedDict[tuple, Any]" = OrderedDict()
        self._max = max_items

    @staticmethod
    def key(caller: Caller, query: str, filters: Optional[Mapping] = None) -> tuple:
        return (caller.tenant_id, caller.id, tuple(sorted(caller.groups)), query, tuple(sorted((filters or {}).items())))

    def get(self, caller: Caller, query: str, filters: Optional[Mapping] = None):
        k = self.key(caller, query, filters)
        if k in self._items:
            self._items.move_to_end(k)
            return self._items[k]
        return None

    def put(self, caller: Caller, query: str, value: Any, filters: Optional[Mapping] = None) -> None:
        self._items[self.key(caller, query, filters)] = value
        while len(self._items) > self._max:
            self._items.popitem(last=False)
