import copy
import sys
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from app import service
from app.agent import Fact, ProposalDraft
from app.db import connect

BASELINE = dict(
    metric_name="signup_to_paid_conversion",
    definition="paid accounts / new signups",
    numerator_def="signups that paid within 14 days",
    denominator_def="new signups excluding internal users",
    cohort="self-serve new signups",
    window_start="2026-09-01",
    window_end="2026-09-30",
)

DECISION = dict(
    BASELINE,
    verdict="GO",
    decision_text="Annual plan discount (20%) rollout karo.",
    baseline_numerator=150,
    baseline_denominator=1000,          # 15.0%
    criteria={"operator": ">=", "threshold": 0.12},
)

EVIDENCE = dict(
    BASELINE,
    window_start="2026-11-01",
    window_end="2026-11-30",
    numerator=90,
    denominator=1000,                   # 9.0%  (down 6pp, significant, fails criterion)
    source="Mixpanel dashboard, exported 2026-12-01",
    notes="",
)


@pytest.fixture
def conn():
    c = connect(":memory:")
    yield c
    c.close()


@pytest.fixture
def product(conn):
    out = service.create_product_with_decision(conn, "Pricing", copy.deepcopy(DECISION), approved_by="Reviewer")
    return out["product_id"]


def make_draft(action="REVERSE", cited=None, fact_ev_id=None, humour="", text="Rollout roko aur pricing dobara dekho.", **kw):
    return ProposalDraft(
        action=action,
        verdict_line="Serious verdict: conversion gir gaya hai.",
        revised_decision_text=text,
        rationale="Engine numbers ke hisaab se rate kam hua.",
        facts=[Fact(text="Naya rate evidence mein diya gaya hai", evidence_id=fact_ev_id)],
        assumptions=["Maan rahe hain ki tracking sahi hai."],
        open_questions=[],
        evidence_ids_cited=cited or [],
        light_humour=humour,
        **kw,
    )


def fake_proposer(**draft_kw):
    """Fake Claude. Cites the evidence id from the context unless told otherwise."""
    def propose(context):
        ev_id = context["new_evidence"]["id"]
        kw = dict(draft_kw)
        kw.setdefault("cited", [ev_id])
        kw.setdefault("fact_ev_id", ev_id)
        return make_draft(**kw)
    return propose


def run_pipeline(conn, product_id, evidence=None, **draft_kw):
    ev_id = service.submit_evidence(conn, product_id, copy.deepcopy(evidence or EVIDENCE))
    analysis = service.analyze(conn, ev_id)
    proposal = service.propose(conn, analysis["id"], fake_proposer(**draft_kw))
    return ev_id, analysis, proposal
