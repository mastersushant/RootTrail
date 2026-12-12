"""Grades, incident memory and memory promotion batches (US3, FR-028-FR-033, FR-042, FR-043, T136).

Revision ID: 0009
Revises: 0008
Create Date: 2026-12-11

- `grade`: append-only history (latest row wins, FR-030). `verdict` is null only on a
  usefulness-only row (Mattermost Useful/Not useful), which carries no verdict details or
  postmortem; `actual_root_cause` is required unless the verdict is `CORRECT`; `top1_correct` is a
  generated column. Text columns hold redacted text (FR-009); the length limits of the API apply to
  the human input, so the columns allow twice that for replacement tokens. `roottrail_app` has
  INSERT and SELECT only (and an UPDATE trigger stops even the owner); `roottrail_retention`
  deletes rows after 1 year (R16).
- `memory_promotion_batch`: exactly one `OPEN` batch (unique partial index); one is created here
  (fixed id `01938a00-0000-7000-8000-000000000001`).
  `benchmark_run_id`/`baseline_run_id` get their foreign keys with the benchmark tables.
- `incident_memory_entry`: kept. Entries are created `PENDING` in the open batch (insert trigger)
  and their content is never edited: `roottrail_app` may update only the status, promotion and
  embedding columns. `embedding` is nullable (outcome entries are never embedded; graded entries are
  embedded by the worker after the grading transaction, plan P15) and indexed with a partial HNSW
  `vector_cosine_ops` index over the retrievable rows. `historical_incident_id` gets its foreign key
  with the import tables.
- `hypothesis.from_memory_entry_id` (revision 0006) now references `incident_memory_entry`
  (deferrable, checked at commit).

`roottrail_auditor` gets its SELECT grants on `grade` and `incident_memory_entry` from revision
0013 (T186a), not here.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0009"
down_revision: str | None = "0008"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_CATEGORIES = (
    "'DEPLOY', 'CONFIG', 'CAPACITY', 'DEPENDENCY', 'INFRASTRUCTURE', 'DATA', 'CODE', 'OTHER'"
)
_VERDICTS = "'CORRECT', 'PARTIALLY_CORRECT', 'WRONG'"


def upgrade() -> None:
    _grade()
    _memory_promotion_batch()
    _incident_memory_entry()
    op.execute(
        "ALTER TABLE roottrail.hypothesis ADD CONSTRAINT hypothesis_from_memory_entry_fk "
        "FOREIGN KEY (from_memory_entry_id) REFERENCES roottrail.incident_memory_entry (id) "
        "DEFERRABLE INITIALLY DEFERRED"
    )


def _grade() -> None:
    op.execute(
        f"""
        CREATE TABLE roottrail.grade (
            id uuid PRIMARY KEY,
            investigation_id uuid NOT NULL REFERENCES roottrail.investigation (id),
            verdict text CHECK (verdict IN ({_VERDICTS})),
            actual_root_cause text CHECK (length(actual_root_cause) <= 8000),
            actual_category text CHECK (actual_category IN ({_CATEGORIES})),
            top1_correct boolean GENERATED ALWAYS AS (verdict = 'CORRECT') STORED,
            usefulness text CHECK (usefulness IN ('USEFUL', 'NOT_USEFUL')),
            grader text NOT NULL CHECK (length(btrim(grader)) > 0),
            channel text NOT NULL CHECK (channel IN ('MATTERMOST', 'WEB')),
            created_at timestamptz NOT NULL DEFAULT now(),
            supersedes_id uuid REFERENCES roottrail.grade (id),
            postmortem_url text CHECK (
                postmortem_url ~ '^https?://' AND length(postmortem_url) <= 4096
            ),
            postmortem_text text CHECK (length(postmortem_text) <= 40000),
            CONSTRAINT grade_has_verdict_or_usefulness CHECK (
                verdict IS NOT NULL OR usefulness IS NOT NULL
            ),
            CONSTRAINT grade_usefulness_only_has_no_details CHECK (
                verdict IS NOT NULL OR (
                    actual_root_cause IS NULL AND actual_category IS NULL
                    AND postmortem_url IS NULL AND postmortem_text IS NULL
                )
            ),
            CONSTRAINT grade_actual_cause_unless_correct CHECK (
                verdict IS NULL OR verdict = 'CORRECT'
                OR length(btrim(coalesce(actual_root_cause, ''))) > 0
            ),
            CONSTRAINT grade_supersedes_other CHECK (supersedes_id IS NULL OR supersedes_id <> id)
        )
        """
    )
    op.execute(
        "CREATE INDEX grade_investigation_idx "
        "ON roottrail.grade (investigation_id, created_at DESC)"
    )
    # Latest verdict per investigation (list, KPIs): usefulness-only rows are skipped.
    op.execute(
        "CREATE INDEX grade_investigation_verdict_idx "
        "ON roottrail.grade (investigation_id, created_at DESC, id DESC) WHERE verdict IS NOT NULL"
    )
    op.execute("REVOKE UPDATE, DELETE, TRUNCATE ON roottrail.grade FROM roottrail_app")
    op.execute("GRANT SELECT, DELETE ON roottrail.grade TO roottrail_retention")
    op.execute(
        "CREATE TRIGGER grade_append_only BEFORE UPDATE ON roottrail.grade "
        "FOR EACH ROW EXECUTE FUNCTION roottrail.reject_mutation()"
    )
    op.execute(
        "CREATE TRIGGER grade_no_truncate BEFORE TRUNCATE ON roottrail.grade "
        "FOR EACH STATEMENT EXECUTE FUNCTION roottrail.reject_mutation()"
    )


def _memory_promotion_batch() -> None:
    op.execute(
        """
        CREATE TABLE roottrail.memory_promotion_batch (
            id uuid PRIMARY KEY,
            status text NOT NULL DEFAULT 'OPEN'
                CHECK (status IN ('OPEN', 'EVALUATING', 'PROMOTED', 'REJECTED')),
            opened_at timestamptz NOT NULL DEFAULT now(),
            closed_at timestamptz,
            entry_count integer CHECK (entry_count >= 0),
            benchmark_run_id uuid,
            baseline_run_id uuid,
            regression boolean,
            report jsonb CHECK (report IS NULL OR jsonb_typeof(report) = 'object'),
            waiver jsonb CHECK (waiver IS NULL OR jsonb_typeof(waiver) = 'object'),
            decided_at timestamptz,
            decided_by text CHECK (decided_by IS NULL OR length(btrim(decided_by)) > 0),
            CONSTRAINT memory_promotion_batch_closed CHECK (
                status = 'OPEN' OR closed_at IS NOT NULL
            ),
            CONSTRAINT memory_promotion_batch_decided CHECK (
                status NOT IN ('PROMOTED', 'REJECTED')
                OR (decided_at IS NOT NULL AND decided_by IS NOT NULL)
            )
        )
        """
    )
    op.execute(
        "CREATE UNIQUE INDEX memory_promotion_batch_one_open "
        "ON roottrail.memory_promotion_batch (status) WHERE status = 'OPEN'"
    )
    op.execute(
        "INSERT INTO roottrail.memory_promotion_batch (id, status) "
        "VALUES ('01938a00-0000-7000-8000-000000000001', 'OPEN')"
    )
    op.execute("REVOKE DELETE, TRUNCATE ON roottrail.memory_promotion_batch FROM roottrail_app")


def _incident_memory_entry() -> None:
    op.execute(
        f"""
        CREATE TABLE roottrail.incident_memory_entry (
            id uuid PRIMARY KEY,
            provenance text NOT NULL CHECK (provenance IN (
                'INVESTIGATION_OUTCOME', 'GRADED_INVESTIGATION', 'IMPORTED'
            )),
            investigation_status text
                CHECK (investigation_status IN ('COMPLETED', 'HALTED', 'FAILED')),
            outcome text CHECK (outcome IN (
                'RCA', 'INSUFFICIENT_EVIDENCE', 'PARTIAL_BUDGET', 'FAILED'
            )),
            verification_status text CHECK (verification_status IN (
                'VERIFIED', 'UNVERIFIED_KILL_SWITCH', 'UNVERIFIED_DEADLINE', 'NOT_APPLICABLE'
            )),
            -- May point to a purged tombstone (the investigation row is kept).
            investigation_id uuid REFERENCES roottrail.investigation (id),
            historical_incident_id uuid,
            service_id uuid NOT NULL REFERENCES roottrail.service (id),
            occurred_at timestamptz NOT NULL,
            alert_pattern jsonb NOT NULL DEFAULT '{{}}'::jsonb,
            symptoms text,
            root_cause text,
            root_cause_category text CHECK (root_cause_category IN ({_CATEGORIES})),
            evidence_summary text,
            resolution text,
            source_ref text,
            signature_text text,
            postmortem_url text CHECK (postmortem_url ~ '^https?://'),
            postmortem_text text,
            hypotheses jsonb CHECK (hypotheses IS NULL OR jsonb_typeof(hypotheses) = 'array'),
            embedding vector(1024),
            embedding_model text,
            grade_verdict text CHECK (grade_verdict IN ({_VERDICTS})),
            status text NOT NULL DEFAULT 'PENDING'
                CHECK (status IN ('PENDING', 'ACTIVE', 'REJECTED', 'SUPERSEDED')),
            promotion_batch_id uuid NOT NULL REFERENCES roottrail.memory_promotion_batch (id),
            promoted_at timestamptz,
            supersedes_entry_id uuid REFERENCES roottrail.incident_memory_entry (id),
            created_at timestamptz NOT NULL DEFAULT now(),
            updated_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT incident_memory_entry_outcome_has_no_cause CHECK (
                provenance <> 'INVESTIGATION_OUTCOME' OR (
                    investigation_id IS NOT NULL AND root_cause IS NULL
                    AND postmortem_url IS NULL AND postmortem_text IS NULL
                )
            ),
            CONSTRAINT incident_memory_entry_graded_source CHECK (
                provenance <> 'GRADED_INVESTIGATION'
                OR (investigation_id IS NOT NULL AND grade_verdict IS NOT NULL)
            ),
            CONSTRAINT incident_memory_entry_imported_source CHECK (
                provenance <> 'IMPORTED' OR historical_incident_id IS NOT NULL
            ),
            CONSTRAINT incident_memory_entry_embedding_model CHECK (
                embedding IS NULL OR embedding_model IS NOT NULL
            ),
            CONSTRAINT incident_memory_entry_supersedes_other CHECK (
                supersedes_entry_id IS NULL OR supersedes_entry_id <> id
            )
        )
        """
    )
    # Similar-incident retrieval reads ACTIVE entries with a known cause only (FR-042, R8).
    op.execute(
        "CREATE INDEX incident_memory_entry_embedding_idx ON roottrail.incident_memory_entry "
        "USING hnsw (embedding vector_cosine_ops) "
        "WHERE status = 'ACTIVE' AND provenance <> 'INVESTIGATION_OUTCOME'"
    )
    op.execute(
        "CREATE INDEX incident_memory_entry_service_idx "
        "ON roottrail.incident_memory_entry (service_id, status)"
    )
    op.execute(
        "CREATE INDEX incident_memory_entry_batch_idx "
        "ON roottrail.incident_memory_entry (promotion_batch_id)"
    )
    op.execute(
        "CREATE INDEX incident_memory_entry_investigation_idx "
        "ON roottrail.incident_memory_entry (investigation_id, created_at DESC) "
        "WHERE investigation_id IS NOT NULL"
    )
    # The memory-embedding task (T141) polls graded entries still without an embedding.
    op.execute(
        "CREATE INDEX incident_memory_entry_unembedded_idx "
        "ON roottrail.incident_memory_entry (created_at) "
        "WHERE embedding IS NULL AND provenance <> 'INVESTIGATION_OUTCOME'"
    )

    # Entries are created PENDING (FR-042, Principle V): only a promotion decision activates one.
    op.execute(
        """
        CREATE FUNCTION roottrail.incident_memory_entry_created_pending() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF NEW.status <> 'PENDING' OR NEW.promoted_at IS NOT NULL THEN
                RAISE EXCEPTION 'roottrail.incident_memory_entry rows are created PENDING';
            END IF;
            RETURN NEW;
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER incident_memory_entry_insert_pending "
        "BEFORE INSERT ON roottrail.incident_memory_entry "
        "FOR EACH ROW EXECUTE FUNCTION roottrail.incident_memory_entry_created_pending()"
    )

    # Content is never edited in place: the app may change status, promotion and embedding only.
    op.execute(
        "REVOKE UPDATE, DELETE, TRUNCATE ON roottrail.incident_memory_entry FROM roottrail_app"
    )
    op.execute(
        "GRANT UPDATE (status, promotion_batch_id, promoted_at, embedding, embedding_model, "
        "updated_at) ON roottrail.incident_memory_entry TO roottrail_app"
    )


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
