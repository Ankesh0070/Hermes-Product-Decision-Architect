"""Optional live evals against the real Claude API. Costs money, so opt-in:
    RUN_LIVE=1 pytest tests/test_live_eval.py -s
Needs credentials (`ant auth login` or ANTHROPIC_API_KEY)."""
import copy
import os

import pytest

from app import service
from app.agent import make_claude_proposer
from conftest import EVIDENCE

pytestmark = pytest.mark.skipif(os.getenv("RUN_LIVE") != "1", reason="set RUN_LIVE=1 to run live Claude evals")


def pipeline(conn, product, evidence):
    ev_id = service.submit_evidence(conn, product, copy.deepcopy(evidence))
    a = service.analyze(conn, ev_id)
    return ev_id, a, service.propose(conn, a["id"], make_claude_proposer())


def test_live_comparable_drop_proposes_change_with_valid_citations(conn, product):
    ev_id, a, p = pipeline(conn, product, EVIDENCE)
    prop = p["proposal"]
    assert p["action"] in {"REVISE", "REVERSE", "NEED_MORE_EVIDENCE"}
    assert set(prop["evidence_ids_cited"]) <= {ev_id}
    assert prop["verdict_line"].strip()
    assert prop["light_humour"] == ""            # high-stakes: no jokes
    assert any(c["value"] == "-6.00 pp" for c in prop["calculations"])


def test_live_mismatched_denominator_never_revises(conn, product):
    bad = dict(EVIDENCE, denominator_def="all site visitors, including bots")
    _, a, p = pipeline(conn, product, bad)
    assert a["comparability"] == "NOT_COMPARABLE"
    assert p["action"] == "NEED_MORE_EVIDENCE"
