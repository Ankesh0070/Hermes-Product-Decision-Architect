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

