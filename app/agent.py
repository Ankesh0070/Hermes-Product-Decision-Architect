"""Claude proposal writer. No tools, no web, no arithmetic: it only reads the context we give it
and returns a structured draft. Guardrails are applied afterwards in service.py."""
import json
from typing import Literal, Optional

import anthropic
from pydantic import BaseModel

from . import config

Action = Literal["KEEP", "REVISE", "REVERSE", "NEED_MORE_EVIDENCE"]


class Fact(BaseModel):
    text: str
    # id of the stored evidence row this fact comes from; null = fact comes from the approved decision
    evidence_id: Optional[int]


class ProposalDraft(BaseModel):
    action: Action
    verdict_line: str            # serious one-line verdict, Hinglish, shown first
    revised_decision_text: str   # full text of the decision if approved ('' for NEED_MORE_EVIDENCE)
    rationale: str               # short Hinglish explanation that uses only numbers from the context
    facts: list[Fact]            # only things present in the context
    assumptions: list[str]       # anything not proven by the context
    open_questions: list[str]
    evidence_ids_cited: list[int]
    light_humour: str            # '' unless stakes are low


SYSTEM_PROMPT = """You are Hermes, a Product Decision Architect.
You receive: the current APPROVED decision, one new piece of evidence, and a deterministic ANALYSIS
(comparability checks, calculations, contradictions) already computed by code.

Hard rules:
1. Never invent evidence, numbers, sources, cohorts or dates. Use only what is in the context.
2. Never calculate. Quote numbers exactly as they appear in analysis.calc. If a number you want is missing, say so in open_questions.
3. Keep FACTS (taken from the decision/evidence, with evidence_id), ASSUMPTIONS (not proven) and the analysis numbers clearly separate.
4. If analysis.comparability is NOT_COMPARABLE, or calc.small_sample is true, or the change is not significant, the action must be NEED_MORE_EVIDENCE (or KEEP only if the evidence clearly supports the current decision and is comparable).
5. You only PROPOSE. A human approves. Never write as if the decision is already changed.
6. Language: simple Hinglish (Hindi in Roman script mixed with English product terms).
   verdict_line must be serious and come first. light_humour: one short, gentle line, only when action is KEEP and there are no HIGH contradictions; otherwise an empty string.
7. evidence_ids_cited and every fact.evidence_id must be ids that appear in the context.
8. For REVISE/REVERSE, revised_decision_text must be the complete new decision wording. For KEEP, repeat the current decision text. For NEED_MORE_EVIDENCE use an empty string and list what evidence is needed in open_questions."""


def build_context(decision: dict, evidence: dict, analysis: dict) -> dict:
    return {
        "approved_decision": {
            "version": decision["version"], "verdict": decision["verdict"],
            "decision_text": decision["decision_text"], "criteria": json.loads(decision["criteria_json"]) if decision["criteria_json"] else None,
            "baseline": {k: decision[k] for k in (
                "metric_name", "definition", "numerator_def", "denominator_def", "cohort",
                "window_start", "window_end", "baseline_numerator", "baseline_denominator")},
        },
        "new_evidence": {k: evidence[k] for k in (
            "id", "metric_name", "definition", "numerator_def", "denominator_def", "cohort",
            "window_start", "window_end", "numerator", "denominator", "source", "notes")},
        "analysis": {
            "comparability": analysis["comparability"], "issues": analysis["issues"],
            "calc": analysis["calc"], "contradictions": analysis["contradictions"],
        },
        "valid_evidence_ids": [evidence["id"]],
    }


def make_claude_proposer(client: anthropic.Anthropic | None = None, model: str | None = None):
    """Returns propose(context) -> ProposalDraft. Injectable so tests can use a fake."""
    client = client or anthropic.Anthropic()
    model = model or config.MODEL

    def propose(context: dict) -> ProposalDraft:
        response = client.messages.parse(
            model=model,
            max_tokens=16000,
            system=SYSTEM_PROMPT,
            messages=[{"role": "user", "content": json.dumps(context, ensure_ascii=False, indent=2)}],
            output_format=ProposalDraft,
        )
        if response.stop_reason == "refusal":
            raise RuntimeError("Claude declined this request")
        if response.parsed_output is None:
            raise RuntimeError(f"No structured output (stop_reason={response.stop_reason})")
        return response.parsed_output

    return propose
