# Hermes Product Decision Architect

Naya product evidence aaye to Hermes purane **approved** decision se compare karta hai, metric definition /
cohort / denominator / time window validate karta hai, change calculate karta hai, contradictions pakadta hai,
revision propose karta hai, **explicit approval** maangta hai, aur tabhi naya **immutable versioned** record save karta hai.

- Maths aur validation **code** karta hai (reproducible). Claude sirf proposal likhta hai (structured, Hinglish).
- Approval ke bina koi decision nahi badalta. Purana version kabhi edit/delete nahi hota (DB triggers + hash chain).
- Docs: [PRD](docs/PRD.md) | [Architecture](docs/ARCHITECTURE.md) | [Schema](app/schema.sql)

## Setup
```powershell
python -m venv .venv
.venv\Scripts\Activate.ps1
pip install -r requirements.txt
copy .env.example .env      # phir ANTHROPIC_API_KEY bharo, ya: ant auth login
```

## Run
```powershell
uvicorn app.api:app --reload          # API: http://127.0.0.1:8000/docs
streamlit run ui/streamlit_app.py     # UI
```

## Tests
```powershell
pytest                                 # offline, fake Claude
$env:RUN_LIVE="1"; pytest tests/test_live_eval.py -s    # real Claude (paid)
```

## Flow
`POST /products` (v1) -> `POST /products/{id}/evidence` -> `POST /evidence/{id}/analyze` ->
`POST /analyses/{id}/propose` -> `POST /proposals/{id}/approve` `{approver, confirm: "APPROVE v2"}`

## Decision engine (human drafts)
`POST /products/{id}/drafts` -> `POST /drafts/{id}/approve` `{approver, confirm: "APPROVE v2"}`.
Read: `GET /products`, `/products/{id}/decision`, `/products/{id}/decisions/{version}`, `/products/{id}/diff?from_version=1&to_version=2`.

## Known limits (v0.1)
- Sirf proportion metrics (numerator/denominator). Mean/revenue metrics abhi nahi.
- Metric text strict compare hota hai (case/whitespace ignore). Paraphrase ko mismatch maana jata hai: sahi hai to baseline wording mein dobara submit karo.
- Criteria (e.g. `>= 0.12`) approve par carry forward hota hai; badalna ho to naya product/decision v1 se.
- Auth nahi hai; `approved_by` self-declared hai. Production se pehle login lagao.

## Evidence validation (linked to a draft)

Evidence can be attached to a PENDING decision draft: `POST /drafts/{id}/evidence`, list with
`GET /drafts/{id}/evidence`. Each record is checked against the draft and gets a status:

| Status | Meaning |
|---|---|
| `VALID` | no issues |
| `WARNING` | usable, human should look (e.g. `TIME_WINDOW_PARTIAL`) |
| `BLOCKED` | not usable: `MISSING_SOURCE`, `DENOMINATOR_MISMATCH`, `COHORT_MISMATCH`, `METRIC_DEFINITION_MISMATCH`, `TIME_WINDOW_MISMATCH` (no overlap), `WINDOW_INVALID`, `INVALID_COUNTS` |

Blocked evidence is still stored (flagged), never dropped. Records are append-only.

## Approval workflow, versions and audit log

Draft approval is gated by the worst status of the evidence attached to the draft
(`GET /drafts/{id}/gate` previews it):

| Evidence | Gate | Approval |
|---|---|---|
| none, or all `VALID` | `ALLOW` | normal (`APPROVE v{n}` phrase) |
| any `WARNING` | `NEEDS_ACKNOWLEDGEMENT` | only with `"acknowledge_warnings": true` (else 422) |
| any `BLOCKED` | `BLOCKED` | refused (409), no override. Reject and write a new draft with correct evidence |

Each approved version stores approver, timestamp, evidence ids (`draft_evidence_ids`) and an
engine-generated `change_summary` (what changed vs the previous version, plus the draft's reason).
All of it is covered by the hash chain and frozen by triggers.

`audit_log` (append-only, `GET /products/{id}/audit-log?event_type=`) records `VERSION_CREATED`,
`DRAFT_APPROVED`, `DRAFT_REJECTED`, `PROPOSAL_APPROVED`, `PROPOSAL_REJECTED` and `APPROVAL_REFUSED`
(gate refusals). Rows are written in the same transaction as the action. The AI-proposal path keeps
its own comparability guardrails; the evidence gate applies to human drafts.

## Decision Review Orchestrator (new evidence -> reviewed, approved new version)

One workflow for "new evidence arrived for an existing decision":

1. `POST /products/{id}/reviews` submits the evidence. The engine validates it against the current approved
   decision, compares it, calculates the change (two-proportion z-test) and detects contradictions.
   The structured result is stored with the review. **No decision changes yet.**
2. The review result carries `evidence_status` (VALID / WARNING / BLOCKED), `gate`, `calculation`,
   `contradictions` and a `recommendation`: `NO_CHANGE`, `REVISE_RECOMMENDED`, `NEED_MORE_EVIDENCE`
   or `FIX_EVIDENCE` (BLOCKED evidence is stored but not calculated).
3. `POST /reviews/{id}/approve` routes through the gate: VALID allowed, WARNING needs
   `acknowledge_warnings: true`, BLOCKED refused (409). Only `NO_CHANGE` / `REVISE_RECOMMENDED` are approvable.
   `REVISE_RECOMMENDED` needs a `revision` (`verdict`, `decision_text`, `rationale`, optional `criteria`);
   `NO_CHANGE` can be approved as-is to re-baseline on the new evidence. Needs the `APPROVE v{n}` phrase.
4. Approval creates the next immutable version (`origin: REVIEW`, `review_id`, generated `change_summary`).
   `POST /reviews/{id}/reject` closes a review without touching the decision.
5. Every step is in the audit log: `REVIEW_CREATED`, `APPROVAL_REFUSED`, `REVIEW_APPROVED`, `REVIEW_REJECTED`,
   `VERSION_CREATED`.

The review path is pure code (no LLM). Windows: a *different* period is expected for new evidence, so only
overlap, older-than-baseline and very different lengths warn; invalid dates block.

## Decision Intelligence Layer

Every review result now carries an `intelligence` block (`GET /reviews/{id}/intelligence`), frozen with the
review. Pure code, advisory only: it never changes gates or approval rules.

- **Findings + severity:** the contradiction engine's items plus confidence-interval checks (Wilson 95% CI vs the
  decision's criterion) and a trend check, classified `CRITICAL > HIGH > MEDIUM > LOW > NONE`
  (`UNASSESSED` for BLOCKED evidence). Caps: small sample -> at most MEDIUM, WARNING evidence -> at most HIGH.
- **Trend:** Cochran-Armitage test over every usable measurement (decision baselines + non-blocked, non-rejected
  reviews), needs >= 3 non-overlapping windows. `GET /products/{id}/trend`.
- **Confidence (0-100, heuristic, capped at 95):** data quality x (sample size + signal clarity) +/- trend agreement,
  with the components listed. It is not a probability.
- **Executive recommendation:** `CONTINUE`, `MONITOR_CLOSELY`, `REVISE_DECISION`, `COLLECT_MORE_EVIDENCE`,
  `FIX_EVIDENCE`, with urgency, a "Verdict:" headline and a rationale split into facts, calculations, assumptions,
  caveats and drivers.
- **Audit:** a compact snapshot of all of it is written into `REVIEW_CREATED`, `APPROVAL_REFUSED`,
  `REVIEW_APPROVED` and `REVIEW_REJECTED`. `GET /products/{id}/audit-check` reconciles the log against versions,
  reviews, drafts and proposals and lists anything missing.

