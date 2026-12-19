"""Append-only audit log. Every approval, rejection and new version leaves a record.

record() never commits: call it inside the same `with conn:` block as the action it describes,
so the action and its audit row land together or not at all. The one exception is a *refused*
approval, which has no action to roll back and is recorded in its own transaction.
"""
import json

from .db import now
from .hardening.context import current_request_id

EVENTS = ("VERSION_CREATED", "DRAFT_APPROVED", "DRAFT_REJECTED", "PROPOSAL_APPROVED",
          "PROPOSAL_REJECTED", "APPROVAL_REFUSED", "REVIEW_CREATED", "REVIEW_APPROVED", "REVIEW_REJECTED")


def record(conn, event_type: str, product_id: int, actor: str, entity_type: str,
           entity_id: int | None, version: int | None = None, detail: dict | None = None) -> int:
    if event_type not in EVENTS:
        raise ValueError(f"unknown audit event {event_type}")
    if event_type == "APPROVAL_REFUSED":      # a refusal without its reason is useless as an audit record
        reason = (detail or {}).get("reason")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError("APPROVAL_REFUSED needs a non-empty detail['reason']")
    audit_id = conn.execute(
        """INSERT INTO audit_log(created_at, event_type, product_id, actor, entity_type, entity_id, version, detail_json)
           VALUES (?,?,?,?,?,?,?,?)""",
        (now(), event_type, product_id, actor, entity_type, entity_id, version,
         json.dumps(detail or {}, sort_keys=True)),
    ).lastrowid
    request_id = current_request_id()          # None outside an API request (scripts, tests calling the service directly)
    if request_id:                             # same transaction as the event: both land, or neither does
        conn.execute("INSERT INTO audit_request(audit_id, request_id) VALUES (?,?)", (audit_id, request_id))
    return audit_id


def list_log(conn, product_id: int, event_type: str | None = None) -> list[dict]:
    q, args = ("SELECT a.*, r.request_id AS request_id FROM audit_log a "
               "LEFT JOIN audit_request r ON r.audit_id = a.id WHERE a.product_id=?"), [product_id]
    if event_type:
        q, args = q + " AND a.event_type=?", args + [event_type]
    out = []
    for r in conn.execute(q + " ORDER BY a.id", args):
        d = dict(r)
        d["detail"] = json.loads(d.pop("detail_json"))
        out.append(d)
    return out


def reconcile(conn, product_id: int) -> dict:
    """Check the audit log against the records it should describe: every decision version has a VERSION_CREATED
    event with the same content hash, and every decided review / draft / proposal has its decision event.
    Detects a missing or removed audit row (e.g. made outside the app with triggers dropped)."""
    events = list_log(conn, product_id)
    have = {(e["event_type"], e["entity_type"], e["entity_id"], e["version"]) for e in events}
    hashes = {(e["version"], e["detail"].get("content_hash")) for e in events if e["event_type"] == "VERSION_CREATED"}
    missing, checked = [], {"versions": 0, "reviews": 0, "drafts": 0, "proposals": 0}

    for v in conn.execute("SELECT version, content_hash FROM decision_versions WHERE product_id=?", (product_id,)):
        checked["versions"] += 1
        if (v["version"], v["content_hash"]) not in hashes:
            missing.append(f"VERSION_CREATED for version {v['version']}")
    for r in conn.execute("SELECT id, status, approved_version FROM decision_reviews WHERE product_id=?", (product_id,)):
        checked["reviews"] += 1
        if ("REVIEW_CREATED", "review", r["id"], None) not in have:
            missing.append(f"REVIEW_CREATED for review {r['id']}")
        if r["status"] == "APPROVED" and ("REVIEW_APPROVED", "review", r["id"], r["approved_version"]) not in have:
            missing.append(f"REVIEW_APPROVED for review {r['id']}")
        if r["status"] == "REJECTED" and ("REVIEW_REJECTED", "review", r["id"], None) not in have:
            missing.append(f"REVIEW_REJECTED for review {r['id']}")
    for table, kind, label in (("decision_drafts", "draft", "DRAFT"), ("proposals", "proposal", "PROPOSAL")):
        for r in conn.execute(f"SELECT id, status FROM {table} WHERE product_id=? AND status<>'PENDING'", (product_id,)):
            checked[kind + "s"] += 1
            event = f"{label}_{r['status']}"
            if not any(e["event_type"] == event and e["entity_id"] == r["id"] for e in events):
                missing.append(f"{event} for {kind} {r['id']}")
    return {"product_id": product_id, "ok": not missing, "checked": checked, "missing": missing}

