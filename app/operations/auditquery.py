"""Cross-product audit log query: safe filters and keyset pagination.

GET /audit/events answers "what did this person do", "what happened between these times", "which request caused this
event" across every product, without an operator touching SQL.

Why it is safe:
  * every filter value is a bound parameter; the SQL text is assembled only from fixed fragments chosen here, so no
    request value is ever part of the statement;
  * every filter is validated by the endpoint first (closed sets, length caps, no control characters, real ISO dates);
  * the page size is capped, so one call cannot dump the table;
  * pagination is keyset (`id < last` / `id > last`), which stays correct and fast while new events are being appended,
    unlike OFFSET, which skips or repeats rows when the table grows between pages.
"""
import json
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Optional

MAX_LIMIT = 200
DEFAULT_LIMIT = 50
ORDERS = ("asc", "desc")


@dataclass(frozen=True)
class AuditFilters:
    product_id: Optional[int] = None
    event_type: Optional[str] = None
    actor: Optional[str] = None
    entity_type: Optional[str] = None
    entity_id: Optional[int] = None
    request_id: Optional[str] = None
    since: Optional[datetime] = None
    until: Optional[datetime] = None

    def echo(self) -> dict:
        """The filters that were applied, for the response (so a client can see what its query meant)."""
        out = {}
        for name in ("product_id", "event_type", "actor", "entity_type", "entity_id", "request_id"):
            if getattr(self, name) is not None:
                out[name] = getattr(self, name)
        for name in ("since", "until"):
            if getattr(self, name) is not None:
                out[name] = utc_text(getattr(self, name))
        return out


_WHEN = re.compile(r"^\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d{3}(?:\d{3})?)?)?)?(?:Z|[+-]\d{2}:\d{2})?$")


def parse_when(value: str) -> datetime:
    """A strict ISO-8601 date or date-time: 2026-12-20, 2026-12-20T10:30, 2026-12-20T10:30:00Z, ...+05:30. Anything else
    (a bare number, a word, a month 13) is ValueError, so a filter never means something the caller did not write."""
    if not _WHEN.match(value):
        raise ValueError("expected an ISO-8601 date or date-time, e.g. 2026-12-20 or 2026-12-20T10:30:00Z")
    text = value.replace(" ", "T")
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    return datetime.fromisoformat(text)


def utc_text(moment: datetime) -> str:
    """The exact text format audit_log.created_at is stored in (UTC, seconds, +00:00), so string comparison is time
    comparison. A naive timestamp from a client is taken as UTC."""
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(timezone.utc).isoformat(timespec="seconds")


def query_events(conn, filters: AuditFilters, *, limit: int = DEFAULT_LIMIT, order: str = "desc",
                 cursor: Optional[int] = None) -> dict:
    if order not in ORDERS:
        raise ValueError("order must be 'asc' or 'desc'")
    limit = max(1, min(int(limit), MAX_LIMIT))
    where, args = [], []
    for column, value in (("a.product_id", filters.product_id), ("a.event_type", filters.event_type),
                          ("a.actor", filters.actor), ("a.entity_type", filters.entity_type),
                          ("a.entity_id", filters.entity_id), ("r.request_id", filters.request_id)):
        if value is not None:
            where.append(f"{column} = ?")                    # `column` is one of the literals above, never user input
            args.append(value)
    if filters.since is not None:
        where.append("a.created_at >= ?")
        args.append(utc_text(filters.since))
    if filters.until is not None:
        where.append("a.created_at <= ?")
        args.append(utc_text(filters.until))
    if cursor is not None:
        where.append("a.id < ?" if order == "desc" else "a.id > ?")
        args.append(cursor)
    sql = ("SELECT a.*, r.request_id AS request_id FROM audit_log a LEFT JOIN audit_request r ON r.audit_id = a.id"
           + (" WHERE " + " AND ".join(where) if where else "")
           + (" ORDER BY a.id DESC" if order == "desc" else " ORDER BY a.id ASC") + " LIMIT ?")
    rows = conn.execute(sql, args + [limit + 1]).fetchall()      # one extra row says whether another page exists
    page, more = rows[:limit], len(rows) > limit
    events = []
    for row in page:
        item = dict(row)
        item["detail"] = json.loads(item.pop("detail_json"))
        events.append(item)
    return {"events": events, "count": len(events), "order": order, "limit": limit,
            "has_more": more, "next_cursor": events[-1]["id"] if more and events else None,
            "filters": filters.echo()}
