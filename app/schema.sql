-- Hermes Product Decision Architect: SQLite schema
-- Immutability is enforced here (triggers), not only in application code.

CREATE TABLE IF NOT EXISTS products (
    id         INTEGER PRIMARY KEY AUTOINCREMENT,
    name       TEXT NOT NULL UNIQUE,
    created_at TEXT NOT NULL
);

-- Approved decisions. Append-only. Newer version supersedes older; old rows never change.
CREATE TABLE IF NOT EXISTS decision_versions (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id           INTEGER NOT NULL REFERENCES products(id),
    version              INTEGER NOT NULL,
    verdict              TEXT NOT NULL CHECK (verdict IN ('GO','NO_GO','HOLD','KEEP','REVISED','REVERSED')),
    decision_text        TEXT NOT NULL,
    -- metric baseline this decision rests on (what future evidence is compared against)
    metric_name          TEXT NOT NULL,
    definition           TEXT NOT NULL,
    numerator_def        TEXT NOT NULL,
    denominator_def      TEXT NOT NULL,
    cohort               TEXT NOT NULL,
    window_start         TEXT NOT NULL,   -- ISO date
    window_end           TEXT NOT NULL,   -- ISO date
    baseline_numerator   INTEGER NOT NULL CHECK (baseline_numerator >= 0),
    baseline_denominator INTEGER NOT NULL CHECK (baseline_denominator > 0),
    -- decision criteria, e.g. {"operator": ">=", "threshold": 0.12}; NULL if none stated
    criteria_json        TEXT,
    evidence_ids_json    TEXT NOT NULL DEFAULT '[]',
    analysis_id          INTEGER,         -- NULL only for the human-bootstrapped v1
    proposal_id          INTEGER,
    approved_by          TEXT NOT NULL,
    approved_at          TEXT NOT NULL,
    prev_hash            TEXT NOT NULL,   -- '' for v1
    content_hash         TEXT NOT NULL,   -- sha256 over canonical content + prev_hash
    UNIQUE (product_id, version)
);

-- Raw evidence exactly as submitted. Append-only.
CREATE TABLE IF NOT EXISTS evidence (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id      INTEGER NOT NULL REFERENCES products(id),
    metric_name     TEXT NOT NULL,
    definition      TEXT NOT NULL,
    numerator_def   TEXT NOT NULL,
    denominator_def TEXT NOT NULL,
    cohort          TEXT NOT NULL,
    window_start    TEXT NOT NULL,
    window_end      TEXT NOT NULL,
    numerator       INTEGER NOT NULL CHECK (numerator >= 0),
    denominator     INTEGER NOT NULL CHECK (denominator > 0),
    source          TEXT NOT NULL,        -- where it came from (dashboard, query, report)
    notes           TEXT NOT NULL DEFAULT '',
    created_at      TEXT NOT NULL,
    CHECK (numerator <= denominator)
);

-- Deterministic analysis result (validation + calculation + contradictions). Append-only.
CREATE TABLE IF NOT EXISTS analyses (
    id                 INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id         INTEGER NOT NULL REFERENCES products(id),
    evidence_id        INTEGER NOT NULL REFERENCES evidence(id),
    base_version_id    INTEGER NOT NULL REFERENCES decision_versions(id),
    comparability      TEXT NOT NULL CHECK (comparability IN ('COMPARABLE','PARTIAL','NOT_COMPARABLE')),
    issues_json        TEXT NOT NULL,
    calc_json          TEXT NOT NULL,
    contradictions_json TEXT NOT NULL,
    created_at         TEXT NOT NULL
);

-- Claude's proposed revision. Content is frozen; only status may move once.
CREATE TABLE IF NOT EXISTS proposals (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id    INTEGER NOT NULL REFERENCES products(id),
    analysis_id   INTEGER NOT NULL REFERENCES analyses(id),
    base_version  INTEGER NOT NULL,       -- version number this proposal was written against
    action        TEXT NOT NULL CHECK (action IN ('KEEP','REVISE','REVERSE','NEED_MORE_EVIDENCE')),
    proposal_json TEXT NOT NULL,
    model         TEXT NOT NULL,
    status        TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','APPROVED','REJECTED')),
    created_at    TEXT NOT NULL,
    decided_by    TEXT,
    decided_at    TEXT
);

-- ---------- Immutability triggers ----------
CREATE TRIGGER IF NOT EXISTS decision_versions_no_update BEFORE UPDATE ON decision_versions
BEGIN SELECT RAISE(ABORT, 'decision_versions is immutable'); END;
CREATE TRIGGER IF NOT EXISTS decision_versions_no_delete BEFORE DELETE ON decision_versions
BEGIN SELECT RAISE(ABORT, 'decision_versions is immutable'); END;

CREATE TRIGGER IF NOT EXISTS evidence_no_update BEFORE UPDATE ON evidence
BEGIN SELECT RAISE(ABORT, 'evidence is immutable'); END;
CREATE TRIGGER IF NOT EXISTS evidence_no_delete BEFORE DELETE ON evidence
BEGIN SELECT RAISE(ABORT, 'evidence is immutable'); END;

CREATE TRIGGER IF NOT EXISTS analyses_no_update BEFORE UPDATE ON analyses
BEGIN SELECT RAISE(ABORT, 'analyses is immutable'); END;
CREATE TRIGGER IF NOT EXISTS analyses_no_delete BEFORE DELETE ON analyses
BEGIN SELECT RAISE(ABORT, 'analyses is immutable'); END;

-- proposals: content frozen; status may leave PENDING exactly once; never deleted
CREATE TRIGGER IF NOT EXISTS proposals_guard_update BEFORE UPDATE ON proposals
WHEN OLD.status <> 'PENDING'
  OR NEW.status = 'PENDING'
  OR NEW.proposal_json <> OLD.proposal_json
  OR NEW.action <> OLD.action
  OR NEW.analysis_id <> OLD.analysis_id
  OR NEW.base_version <> OLD.base_version
BEGIN SELECT RAISE(ABORT, 'proposal content is frozen; status can leave PENDING once'); END;
CREATE TRIGGER IF NOT EXISTS proposals_no_delete BEFORE DELETE ON proposals
BEGIN SELECT RAISE(ABORT, 'proposals cannot be deleted'); END;

-- ---------- Decision engine: human-authored revisions awaiting approval ----------
-- A draft never changes decision_versions by itself. Approval creates the next version
-- and records it in approved_version. Draft content is frozen; status leaves PENDING once.
CREATE TABLE IF NOT EXISTS decision_drafts (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    product_id           INTEGER NOT NULL REFERENCES products(id),
    base_version         INTEGER NOT NULL,   -- version this draft was written against
    verdict              TEXT NOT NULL CHECK (verdict IN ('GO','NO_GO','HOLD','KEEP','REVISED','REVERSED')),
    decision_text        TEXT NOT NULL,
    rationale            TEXT NOT NULL,      -- why the author wants this revision
    metric_name          TEXT NOT NULL,
    definition           TEXT NOT NULL,
    numerator_def        TEXT NOT NULL,
    denominator_def      TEXT NOT NULL,
    cohort               TEXT NOT NULL,
    window_start         TEXT NOT NULL,
    window_end           TEXT NOT NULL,
    baseline_numerator   INTEGER NOT NULL CHECK (baseline_numerator >= 0),
    baseline_denominator INTEGER NOT NULL CHECK (baseline_denominator > 0),
    criteria_json        TEXT,
    author               TEXT NOT NULL,
    status               TEXT NOT NULL DEFAULT 'PENDING' CHECK (status IN ('PENDING','APPROVED','REJECTED')),
    created_at           TEXT NOT NULL,
    decided_by           TEXT,
    decided_at           TEXT,
    approved_version     INTEGER,
    CHECK (baseline_numerator <= baseline_denominator)
);

CREATE TRIGGER IF NOT EXISTS decision_drafts_guard_update BEFORE UPDATE ON decision_drafts
WHEN OLD.status <> 'PENDING'
  OR NEW.status = 'PENDING'
  OR NEW.product_id <> OLD.product_id
  OR NEW.base_version <> OLD.base_version
  OR NEW.verdict <> OLD.verdict
  OR NEW.decision_text <> OLD.decision_text
  OR NEW.rationale <> OLD.rationale
  OR NEW.metric_name <> OLD.metric_name
  OR NEW.definition <> OLD.definition
  OR NEW.numerator_def <> OLD.numerator_def
  OR NEW.denominator_def <> OLD.denominator_def
  OR NEW.cohort <> OLD.cohort
  OR NEW.window_start <> OLD.window_start
  OR NEW.window_end <> OLD.window_end
  OR NEW.baseline_numerator <> OLD.baseline_numerator
  OR NEW.baseline_denominator <> OLD.baseline_denominator
  OR COALESCE(NEW.criteria_json,'') <> COALESCE(OLD.criteria_json,'')
  OR NEW.author <> OLD.author
BEGIN SELECT RAISE(ABORT, 'draft content is frozen; status can leave PENDING once'); END;
CREATE TRIGGER IF NOT EXISTS decision_drafts_no_delete BEFORE DELETE ON decision_drafts
BEGIN SELECT RAISE(ABORT, 'drafts cannot be deleted'); END;

-- Evidence attached to a decision DRAFT, with the validation result computed at submit time.
-- Blocked evidence is still recorded (audit trail); it is flagged, never silently dropped.
-- No CHECK on counts/dates on purpose: bad input must be storable so it can be marked BLOCKED.
-- Append-only: a record is never edited; submit corrected evidence as a new record.
CREATE TABLE IF NOT EXISTS draft_evidence (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    draft_id          INTEGER NOT NULL REFERENCES decision_drafts(id),
    product_id        INTEGER NOT NULL REFERENCES products(id),
    source            TEXT NOT NULL,        -- may be '' (then MISSING_SOURCE -> BLOCKED)
    metric_name       TEXT NOT NULL,
    definition        TEXT NOT NULL,
    numerator_def     TEXT NOT NULL,
    denominator_def   TEXT NOT NULL,
    cohort            TEXT NOT NULL,
    window_start      TEXT NOT NULL,
    window_end        TEXT NOT NULL,
    numerator         INTEGER NOT NULL,
    denominator       INTEGER NOT NULL,
    notes             TEXT NOT NULL DEFAULT '',
    validation_status TEXT NOT NULL CHECK (validation_status IN ('VALID','WARNING','BLOCKED')),
    issues_json       TEXT NOT NULL,
    created_at        TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_draft_evidence_draft ON draft_evidence(draft_id);

CREATE TRIGGER IF NOT EXISTS draft_evidence_no_update BEFORE UPDATE ON draft_evidence
BEGIN SELECT RAISE(ABORT, 'draft evidence is immutable'); END;
CREATE TRIGGER IF NOT EXISTS draft_evidence_no_delete BEFORE DELETE ON draft_evidence
BEGIN SELECT RAISE(ABORT, 'draft evidence is immutable'); END;
