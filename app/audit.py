"""Append-only audit log. Every approval, rejection and new version leaves a record.

record() never commits: call it inside the same `with conn:` block as the action it describes,
so the action and its audit row land together or not at all. The one exception is a *refused*
approval, which has no action to roll back and is recorded in its own transaction.
"""
import json

from .db import now

EVENTS = ("VERSION_CREATED", "DRAFT_APPROVED", "DRAFT_REJECTED", "PROPOSAL_APPROVED",
          "PROPOSAL_REJECTED", "APPROVAL_REFUSED", "REVIEW_CREATED", "REVIEW_APPROVED", "REVIEW_REJECTED")


def record(conn, event_type: str, product_id: int, actor: str, entity_type: str,
           entity_id: int | None, version: int | None = None, detail: dict | None = None) -> int:
    if event_type not in EVENTS:
        raise ValueError(f"unknown audit event {event_type}")
    return conn.execute(
        """INSERT INTO audit_log(created_at, event_type, product_id, actor, entity_type, entity_id, version, detail_json)
           VALUES (?,?,?,?,?,?,?,?)""",
        (now(), event_type, product_id, actor, entity_type, entity_id, version,
         json.dumps(detail or {}, sort_keys=True)),
    ).lastrowid


def list_log(conn, product_id: int, event_type: str | None = None) -> list[dict]:
    q, args = "SELECT * FROM audit_log WHERE product_id=?", [product_id]
    if event_type:
        q, args = q + " AND event_type=?", args + [event_type]
    out = []
    for r in conn.execute(q + " ORDER BY id", args):
        d = dict(r)
        d["detail"] = json.loads(d.pop("detail_json"))
        out.append(d)
    return out
