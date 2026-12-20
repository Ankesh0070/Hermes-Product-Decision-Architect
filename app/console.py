"""Read-only queries behind the operator console (ui/console).

The per-product API answers "tell me about product 7". A console needs the other questions: "what is waiting for a
decision, across everything", "which decisions exist", "how is the system doing". These functions answer them from the
data already stored. They never write, they never run a model, and every list is bounded and keyset-paged (the same
approach as GET /audit/events), so one call cannot dump a table and paging stays correct while rows are being added.

Safety:
  * every filter value is a bound parameter; SQL text is built only from fixed fragments chosen here;
  * page sizes are capped (MAX_PAGE);
  * the confidence summary reads at most CONFIDENCE_BASIS reviews, so the overview stays cheap on a large database.
"""
import json
from datetime import datetime
from typing import Optional

from .db import now
from .operations.auditquery import utc_text

MAX_PAGE = 100
DEFAULT_PAGE = 25
CONFIDENCE_BASIS = 500
STATUSES = ("PENDING", "APPROVED", "REJECTED")
VALIDATION = ("VALID", "WARNING", "BLOCKED")
ORDERS = ("asc", "desc")


def _group_counts(conn, table: str, column: str, allowed: tuple) -> dict:
    """{value: count} for a fixed (table, column) pair taken from this module, never from a request."""
    out = {value: 0 for value in allowed}
    for row in conn.execute(f"SELECT {column} AS k, COUNT(*) AS n FROM {table} GROUP BY {column}"):
        out[row["k"]] = row["n"]
    return out


def _scalar(conn, sql: str) -> int:
    return conn.execute(sql).fetchone()[0]


def _confidence_summary(conn) -> dict:
    """Confidence labels and the average score over the newest reviews that carry an intelligence block."""
    labels = {"HIGH": 0, "MEDIUM": 0, "LOW": 0, "NONE": 0}
    scores, without_intelligence, seen = [], 0, 0
    for row in conn.execute("SELECT result_json FROM decision_reviews ORDER BY id DESC LIMIT ?", (CONFIDENCE_BASIS,)):
        seen += 1
        confidence = (json.loads(row["result_json"]).get("intelligence") or {}).get("confidence")
        if not confidence:
            without_intelligence += 1
            continue
        label = confidence.get("label", "NONE")
        labels[label if label in labels else "NONE"] += 1
        if label != "NONE":                       # NONE = evidence was BLOCKED, nothing was scored
            scores.append(float(confidence["score"]))
    return {"basis": f"newest {CONFIDENCE_BASIS} reviews at most", "reviews_considered": seen,
            "scored": len(scores), "labels": labels, "without_intelligence": without_intelligence,
            "average_score": round(sum(scores) / len(scores), 1) if scores else None,
            "lowest_score": min(scores) if scores else None}


def overview(conn) -> dict:
    """Headline numbers for the dashboard."""
    reviews = _group_counts(conn, "decision_reviews", "status", STATUSES)
    drafts = _group_counts(conn, "decision_drafts", "status", STATUSES)
    proposals = _group_counts(conn, "proposals", "status", STATUSES)
    by_source = {"reviews": _group_counts(conn, "decision_reviews", "validation_status", VALIDATION),
                 "draft_evidence": _group_counts(conn, "draft_evidence", "validation_status", VALIDATION)}
    evidence = {s: sum(src[s] for src in by_source.values()) for s in VALIDATION}
    kinds = {"reviews": reviews, "drafts": drafts, "proposals": proposals}
    return {
        "generated_at": now(),
        "totals": {"products": _scalar(conn, "SELECT COUNT(*) FROM products"),
                   "decision_versions": _scalar(conn, "SELECT COUNT(*) FROM decision_versions")},
        "pending": {"reviews": reviews["PENDING"], "drafts": drafts["PENDING"], "proposals": proposals["PENDING"],
                    "total": sum(k["PENDING"] for k in kinds.values())},
        "evidence": {**evidence, "total": sum(evidence.values()), "by_source": by_source},
        "decisions": {"approved": sum(k["APPROVED"] for k in kinds.values()),
                      "rejected": sum(k["REJECTED"] for k in kinds.values()), "by_kind": kinds},
        "confidence": _confidence_summary(conn),
    }


def _like(value: str) -> str:
    escaped = value.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
    return f"%{escaped}%"


def _page(rows: list, limit: int) -> tuple:
    """The rows to return and whether another page exists (the query asked for one row more than `limit`)."""
    return rows[:limit], len(rows) > limit


def _clamp(limit: int) -> int:
    return max(1, min(int(limit), MAX_PAGE))


_ORIGIN_SQL = ("CASE WHEN v.proposal_id IS NOT NULL THEN 'AI_PROPOSAL' WHEN v.review_id IS NOT NULL THEN 'REVIEW' "
               "WHEN EXISTS (SELECT 1 FROM decision_drafts d WHERE d.product_id = v.product_id "
               "AND d.approved_version = v.version) THEN 'HUMAN_DRAFT' ELSE 'BOOTSTRAP' END")


def list_decisions(conn, *, product_id: Optional[int] = None, verdict: Optional[str] = None,
                   approved_by: Optional[str] = None, query: Optional[str] = None, latest_only: bool = False,
                   since: Optional[datetime] = None, until: Optional[datetime] = None, limit: int = DEFAULT_PAGE,
                   order: str = "desc", cursor: Optional[int] = None) -> dict:
    """Approved decision versions across products, filtered and keyset-paged. `cursor` is the last id seen."""
    if order not in ORDERS:
        raise ValueError("order must be 'asc' or 'desc'")
    limit = _clamp(limit)
    where, args = [], []
    for column, value in (("v.product_id = ?", product_id), ("v.verdict = ?", verdict),
                          ("v.approved_by = ?", approved_by)):
        if value is not None:
            where.append(column)
            args.append(value)
    if query:
        where.append("(v.decision_text LIKE ? ESCAPE '\\' OR p.name LIKE ? ESCAPE '\\' OR v.metric_name LIKE ? ESCAPE '\\')")
        args += [_like(query)] * 3
    if latest_only:
        where.append("v.version = (SELECT MAX(m.version) FROM decision_versions m WHERE m.product_id = v.product_id)")
    if since is not None:
        where.append("v.approved_at >= ?")
        args.append(utc_text(since))
    if until is not None:
        where.append("v.approved_at <= ?")
        args.append(utc_text(until))
    if cursor is not None:
        where.append("v.id < ?" if order == "desc" else "v.id > ?")
        args.append(cursor)
    sql = ("SELECT v.id, v.product_id, p.name AS product_name, v.version, v.verdict, v.decision_text, v.metric_name, "
           "v.window_start, v.window_end, v.baseline_numerator, v.baseline_denominator, v.approved_by, v.approved_at, "
           "v.change_summary, v.content_hash, "
           f"{_ORIGIN_SQL} AS origin, "
           "(v.version = (SELECT MAX(m.version) FROM decision_versions m WHERE m.product_id = v.product_id)) AS is_latest "
           "FROM decision_versions v JOIN products p ON p.id = v.product_id"
           + (" WHERE " + " AND ".join(where) if where else "")
           + (" ORDER BY v.id DESC" if order == "desc" else " ORDER BY v.id ASC") + " LIMIT ?")
    page, more = _page(conn.execute(sql, args + [limit + 1]).fetchall(), limit)
    decisions = []
    for row in page:
        item = dict(row)
        item["is_latest"] = bool(item["is_latest"])
        item["baseline_rate"] = item["baseline_numerator"] / item["baseline_denominator"]
        decisions.append(item)
    echo = {k: v for k, v in (("product_id", product_id), ("verdict", verdict), ("approved_by", approved_by),
                              ("q", query), ("latest_only", latest_only or None),
                              ("since", utc_text(since) if since else None),
                              ("until", utc_text(until) if until else None)) if v is not None}
    return {"decisions": decisions, "count": len(decisions), "order": order, "limit": limit, "has_more": more,
            "next_cursor": decisions[-1]["id"] if more and decisions else None, "filters": echo}


def list_review_queue(conn, *, status: Optional[str] = None, validation_status: Optional[str] = None,
                      product_id: Optional[int] = None, limit: int = DEFAULT_PAGE, order: str = "desc",
                      cursor: Optional[int] = None) -> dict:
    """Reviews across products as compact queue rows (the full review is GET /reviews/{id}). `counts` is the size of
    each status over the whole table, so a client can label its tabs without a second call."""
    if order not in ORDERS:
        raise ValueError("order must be 'asc' or 'desc'")
    limit = _clamp(limit)
    where, args = [], []
    for column, value in (("r.status = ?", status), ("r.validation_status = ?", validation_status),
                          ("r.product_id = ?", product_id)):
        if value is not None:
            where.append(column)
            args.append(value)
    if cursor is not None:
        where.append("r.id < ?" if order == "desc" else "r.id > ?")
        args.append(cursor)
    sql = ("SELECT r.id, r.product_id, p.name AS product_name, r.base_version, r.submitted_by, r.source, r.metric_name, "
           "r.validation_status, r.status, r.created_at, r.decided_by, r.decided_at, r.approved_version, r.issues_json, "
           "r.result_json FROM decision_reviews r JOIN products p ON p.id = r.product_id"
           + (" WHERE " + " AND ".join(where) if where else "")
           + (" ORDER BY r.id DESC" if order == "desc" else " ORDER BY r.id ASC") + " LIMIT ?")
    page, more = _page(conn.execute(sql, args + [limit + 1]).fetchall(), limit)
    reviews = []
    for row in page:
        item = dict(row)
        result = json.loads(item.pop("result_json"))
        item["issue_count"] = len(json.loads(item.pop("issues_json")))
        intel = result.get("intelligence") or {}
        confidence = intel.get("confidence") or {}
        item.update(gate=result.get("gate"), recommendation=result.get("recommendation"),
                    summary=result.get("summary"),
                    confidence={"score": confidence.get("score"), "label": confidence.get("label")} if confidence else None,
                    severity=(intel.get("severity") or {}).get("level"))
        reviews.append(item)
    return {"reviews": reviews, "count": len(reviews), "order": order, "limit": limit, "has_more": more,
            "next_cursor": reviews[-1]["id"] if more and reviews else None,
            "counts": _group_counts(conn, "decision_reviews", "status", STATUSES),
            "filters": {k: v for k, v in (("status", status), ("validation_status", validation_status),
                                          ("product_id", product_id)) if v is not None}}
