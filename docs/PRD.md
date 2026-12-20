# PRD: Hermes Product Decision Architect

## 1. Problem
Product decisions ("ship feature X", "pricing Y stays") are made on evidence that later goes stale.
When new evidence arrives, teams compare it to the old decision by eye. Typical failures:
- Metrics are compared even though definition, cohort, denominator or time window differ.
- Numbers are eyeballed or invented; nobody can reproduce the arithmetic.
- The old decision gets quietly edited, so the audit trail disappears.

## 2. Goal
When new product evidence arrives, Hermes:
1. loads the latest **approved** decision,
2. validates metric definition, cohort, denominator and time window against it,
3. calculates the change (code, not LLM),
4. detects contradictions with the decision's own criteria,
5. proposes a revision (Claude, structured, evidence-bound),
6. asks for **explicit** user approval,
7. saves an **immutable, versioned** decision record.

## 3. Users
Product managers and founders who own decisions and need a defensible audit trail.

## 4. Principles (hard requirements)
| # | Requirement | How it is enforced |
|---|---|---|
| R1 | Never overwrite an approved decision without explicit approval | Approval endpoint is the only writer of `decision_versions`; needs approver + confirm phrase |
| R2 | Decision records are immutable | SQLite triggers block UPDATE/DELETE; hash chain detects tampering |
| R3 | Never invent evidence | Claude receives only stored evidence; cited IDs are verified; numbers come from the calculation engine |
| R4 | Facts, assumptions, calculations are separate | Separate sections in the proposal schema and UI |
| R5 | Comparability gate | Not-comparable evidence can never produce REVISE/REVERSE |
| R6 | Language | Simple Hinglish, serious verdict first, light humour only on low-stakes outcomes |
| R7 | Only authorised, identified humans change a decision | API keys with roles (default deny); the name on an approval must be the caller's own; refusals and denials are recorded as security events ([SECURITY.md](SECURITY.md)) |
| R8 | A retry never acts twice | `Idempotency-Key` on POST, plus domain guards against double approval and stale versions |
| R9 | Failures are predictable | One error envelope with stable codes ([API_ERRORS.md](API_ERRORS.md)); every response and audit row carries a request id |

## 5. Functional scope (v0.1)
- Create a product with a first decision (version 1, bootstrapped by a human; recorded as approved by them).
- Submit evidence: metric name, definition, numerator/denominator definition, cohort, window, counts, source.
- Run analysis: validation + calculation + contradiction -> `analysis` record (deterministic).
- Generate proposal: Claude turns the analysis into a proposed revision -> `proposal` (status PENDING).
- Approve / reject proposal. Approve creates version N+1 referencing the evidence and analysis.
- Browse decision history and verify the hash chain.
- Operate it in production: health probes, structured logs, metrics, a cross-product audit query, verified backup and restore,
  fail-closed start-up checks and graceful shutdown ([OPERATIONS.md](OPERATIONS.md), [RUNBOOK.md](RUNBOOK.md), [INCIDENT_RESPONSE.md](INCIDENT_RESPONSE.md)).

## 6. Non-goals (v0.1)
Multi-tenant / per-product permissions, SSO, automatic evidence ingestion from analytics tools, non-proportion metrics
(means, revenue per user) beyond a stubbed interface, Bayesian analysis. Also out of scope for operations: multi-process or
clustered deployment, shipping logs, metrics or backups off the host, and hot key reload.

## 7. Verdict vocabulary
`KEEP` (evidence supports current decision), `REVISE`, `REVERSE`, `NEED_MORE_EVIDENCE`.

## 8. Success criteria
- 100% of approved versions have: evidence ids, analysis id, approver, timestamp, hash.
- Zero code paths that UPDATE/DELETE a decision version (tested).
- Eval suite: comparability mismatches always detected; invented evidence IDs always rejected.

## 9. Risks
| Risk | Mitigation |
|---|---|
| LLM states a number not in the analysis | Prompt restricts to supplied numbers; narrative only; UI shows the engine's numbers beside it |
| User approves blindly | Confirm phrase includes the version number; shows base version still latest (optimistic concurrency) |
| Small sample, big claims | z-test + CI reported; low n downgrades verdict to NEED_MORE_EVIDENCE |
