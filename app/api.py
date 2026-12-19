from typing import Literal, Optional

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from . import config, service
from . import audit
from . import review as orchestrator
from . import decision_engine as engine
from . import evidence_validation as evval
from .agent import make_claude_proposer
from .db import connect, verify_chain

app = FastAPI(title="Hermes Product Decision Architect", version="0.1.0")

_state: dict = {}


def get_conn():
    if "conn" not in _state:
        _state["conn"] = connect(config.DB_PATH)
    return _state["conn"]


def get_proposer():
    """Overridable in tests via app.dependency_overrides."""
    if "proposer" not in _state:
        _state["proposer"] = make_claude_proposer()
    return _state["proposer"]


# ---------- request models ----------
class Criteria(BaseModel):
    operator: Literal[">=", ">", "<=", "<"]
    threshold: float


class MetricSpec(BaseModel):
    metric_name: str = Field(min_length=1)
    definition: str = Field(min_length=1)
    numerator_def: str = Field(min_length=1)
    denominator_def: str = Field(min_length=1)
    cohort: str = Field(min_length=1)
    window_start: str
    window_end: str


class DecisionIn(MetricSpec):
    verdict: Literal["GO", "NO_GO", "HOLD"]
    decision_text: str = Field(min_length=1)
    baseline_numerator: int = Field(ge=0)
    baseline_denominator: int = Field(gt=0)
    criteria: Optional[Criteria] = None


class ProductIn(BaseModel):
    name: str = Field(min_length=1)
    approved_by: str = Field(min_length=1)
    decision: DecisionIn


class EvidenceIn(MetricSpec):
    numerator: int = Field(ge=0)
    denominator: int = Field(gt=0)
    source: str = Field(min_length=1)
    notes: str = ""


class DraftEvidenceIn(MetricSpec):
    """Source may be empty on purpose: the engine records it as BLOCKED (MISSING_SOURCE) instead of a 422.
    Counts and dates are plain values for the same reason."""
    numerator: int
    denominator: int
    source: str = ""
    notes: str = ""


class ApproveIn(BaseModel):
    approver: str
    confirm: str   # must be exactly "APPROVE v<next version>"


class DraftApproveIn(ApproveIn):
    acknowledge_warnings: bool = False   # required when the draft's evidence has WARNINGs


class RejectIn(BaseModel):
    reviewer: str


def _call(fn, *a, **kw):
    try:
        return fn(*a, **kw)
    except service.NotFound as e:
        raise HTTPException(404, str(e))
    except service.Conflict as e:
        raise HTTPException(409, str(e))
    except (service.InvalidApproval, service.ProposalRejected) as e:
        raise HTTPException(422, str(e))
    except ValueError as e:
        raise HTTPException(422, str(e))


# ---------- endpoints ----------
@app.get("/health")
def health():
    return {"ok": True}


@app.post("/products")
def create_product(body: ProductIn, conn=Depends(get_conn)):
    d = body.decision.model_dump()
    return _call(service.create_product_with_decision, conn, body.name, d, body.approved_by)


@app.get("/products/{product_id}/decisions")
def decisions(product_id: int, conn=Depends(get_conn)):
    return {"versions": service.history(conn, product_id), "chain": verify_chain(conn, product_id)}


@app.post("/products/{product_id}/evidence")
def add_evidence(product_id: int, body: EvidenceIn, conn=Depends(get_conn)):
    return {"evidence_id": _call(service.submit_evidence, conn, product_id, body.model_dump())}


@app.post("/evidence/{evidence_id}/analyze")
def analyze(evidence_id: int, conn=Depends(get_conn)):
    return _call(service.analyze, conn, evidence_id)


@app.post("/analyses/{analysis_id}/propose")
def propose(analysis_id: int, conn=Depends(get_conn), proposer=Depends(get_proposer)):
    return _call(service.propose, conn, analysis_id, proposer)


@app.get("/proposals/{proposal_id}")
def get_proposal(proposal_id: int, conn=Depends(get_conn)):
    return _call(service.get_proposal, conn, proposal_id)


@app.post("/proposals/{proposal_id}/approve")
def approve(proposal_id: int, body: ApproveIn, conn=Depends(get_conn)):
    return _call(service.approve, conn, proposal_id, body.approver, body.confirm)


@app.post("/proposals/{proposal_id}/reject")
def reject(proposal_id: int, body: RejectIn, conn=Depends(get_conn)):
    return _call(service.reject, conn, proposal_id, body.reviewer)


# ---------- decision engine: read, draft, version ----------
class DraftIn(MetricSpec):
    author: str = Field(min_length=1)
    verdict: Literal["GO", "NO_GO", "HOLD", "KEEP", "REVISED", "REVERSED"]
    decision_text: str = Field(min_length=1)
    rationale: str = Field(min_length=1)
    baseline_numerator: int = Field(ge=0)
    baseline_denominator: int = Field(gt=0)
    criteria: Optional[Criteria] = None


@app.get("/products")
def list_products(conn=Depends(get_conn)):
    return {"products": engine.list_products(conn)}


@app.get("/products/{product_id}")
def get_product(product_id: int, conn=Depends(get_conn)):
    return _call(engine.get_product, conn, product_id)


@app.get("/products/{product_id}/decision")
def current_decision(product_id: int, conn=Depends(get_conn)):
    return _call(engine.get_decision, conn, product_id)


@app.get("/products/{product_id}/decisions/{version}")
def decision_version(product_id: int, version: int, conn=Depends(get_conn)):
    return _call(engine.get_decision, conn, product_id, version)


@app.get("/products/{product_id}/diff")
def diff(product_id: int, from_version: int, to_version: int, conn=Depends(get_conn)):
    return _call(engine.diff_versions, conn, product_id, from_version, to_version)


@app.post("/products/{product_id}/drafts")
def create_draft(product_id: int, body: DraftIn, conn=Depends(get_conn)):
    d = body.model_dump()
    return _call(engine.create_draft, conn, product_id, d.pop("author"), d)


@app.get("/products/{product_id}/drafts")
def list_drafts(product_id: int, status: Optional[Literal["PENDING", "APPROVED", "REJECTED"]] = None, conn=Depends(get_conn)):
    return {"drafts": engine.list_drafts(conn, product_id, status)}


@app.get("/drafts/{draft_id}")
def get_draft(draft_id: int, conn=Depends(get_conn)):
    return _call(engine.get_draft, conn, draft_id)


@app.post("/drafts/{draft_id}/approve")
def approve_draft(draft_id: int, body: DraftApproveIn, conn=Depends(get_conn)):
    return _call(engine.approve_draft, conn, draft_id, body.approver, body.confirm, body.acknowledge_warnings)


@app.get("/drafts/{draft_id}/gate")
def draft_gate(draft_id: int, conn=Depends(get_conn)):
    """Preview: would approval be allowed, needs acknowledgement, or be blocked?"""
    _call(engine.get_draft, conn, draft_id)
    return _call(engine.approval_gate, conn, draft_id)


@app.post("/drafts/{draft_id}/reject")
def reject_draft(draft_id: int, body: RejectIn, conn=Depends(get_conn)):
    return _call(engine.reject_draft, conn, draft_id, body.reviewer)


# ---------- evidence validation (linked to a draft) ----------
@app.post("/drafts/{draft_id}/evidence", status_code=201)
def add_draft_evidence(draft_id: int, body: DraftEvidenceIn, conn=Depends(get_conn)):
    return _call(evval.add_evidence, conn, draft_id, body.model_dump())


@app.get("/drafts/{draft_id}/evidence")
def list_draft_evidence(draft_id: int, conn=Depends(get_conn)):
    return _call(evval.list_evidence, conn, draft_id)


@app.get("/draft-evidence/{evidence_id}")
def get_draft_evidence(evidence_id: int, conn=Depends(get_conn)):
    return _call(evval.get_evidence, conn, evidence_id)


# ---------- audit log ----------
@app.get("/products/{product_id}/audit-log")
def audit_log(product_id: int,
              event_type: Optional[Literal["VERSION_CREATED", "DRAFT_APPROVED", "DRAFT_REJECTED", "PROPOSAL_APPROVED",
                                           "PROPOSAL_REJECTED", "APPROVAL_REFUSED", "REVIEW_CREATED", "REVIEW_APPROVED",
                                           "REVIEW_REJECTED"]] = None,
              conn=Depends(get_conn)):
    _call(engine.get_product, conn, product_id)
    return {"product_id": product_id, "events": audit.list_log(conn, product_id, event_type)}


# ---------- decision review orchestrator ----------
class ReviewIn(MetricSpec):
    """Source, counts and dates are plain values on purpose: bad input is recorded as BLOCKED, not a 422."""
    submitted_by: str = Field(min_length=1)
    numerator: int
    denominator: int
    source: str = ""
    notes: str = ""


class RevisionIn(BaseModel):
    verdict: Literal["GO", "NO_GO", "HOLD", "KEEP", "REVISED", "REVERSED"]
    decision_text: str = ""
    rationale: str = ""
    criteria: Optional[Criteria] = None


class ReviewApproveIn(ApproveIn):
    acknowledge_warnings: bool = False
    revision: Optional[RevisionIn] = None


class ReviewRejectIn(RejectIn):
    reason: str = ""


@app.post("/products/{product_id}/reviews", status_code=201)
def start_review(product_id: int, body: ReviewIn, conn=Depends(get_conn)):
    d = body.model_dump()
    return _call(orchestrator.start_review, conn, product_id, d.pop("submitted_by"), d)


@app.get("/products/{product_id}/reviews")
def list_reviews(product_id: int, status: Optional[Literal["PENDING", "APPROVED", "REJECTED"]] = None,
                 conn=Depends(get_conn)):
    return {"reviews": _call(orchestrator.list_reviews, conn, product_id, status)}


@app.get("/reviews/{review_id}")
def get_review(review_id: int, conn=Depends(get_conn)):
    return _call(orchestrator.get_review, conn, review_id)


@app.post("/reviews/{review_id}/approve")
def approve_review(review_id: int, body: ReviewApproveIn, conn=Depends(get_conn)):
    revision = body.revision.model_dump(exclude_unset=True) if body.revision else None
    return _call(orchestrator.approve_review, conn, review_id, body.approver, body.confirm,
                 body.acknowledge_warnings, revision)


@app.post("/reviews/{review_id}/reject")
def reject_review(review_id: int, body: ReviewRejectIn, conn=Depends(get_conn)):
    return _call(orchestrator.reject_review, conn, review_id, body.reviewer, body.reason)


# ---------- decision intelligence ----------
@app.get("/reviews/{review_id}/intelligence")
def review_intelligence(review_id: int, conn=Depends(get_conn)):
    """Findings, severity, trend, confidence and executive recommendation, as frozen at review creation."""
    return _call(orchestrator.get_intelligence, conn, review_id)


@app.get("/products/{product_id}/trend")
def product_trend(product_id: int, conn=Depends(get_conn)):
    return _call(orchestrator.product_trend, conn, product_id)


@app.get("/products/{product_id}/audit-check")
def audit_check(product_id: int, conn=Depends(get_conn)):
    """Does the audit log account for every version and every decided review/draft/proposal?"""
    _call(engine.get_product, conn, product_id)
    return audit.reconcile(conn, product_id)

