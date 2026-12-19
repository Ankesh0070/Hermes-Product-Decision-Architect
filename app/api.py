from typing import Literal, Optional

from fastapi import Depends, FastAPI, HTTPException
from pydantic import BaseModel, Field

from . import config, service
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


class ApproveIn(BaseModel):
    approver: str
    confirm: str   # must be exactly "APPROVE v<next version>"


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
