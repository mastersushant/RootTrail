"""RCA: `hypothesis`, `hypothesis_citation`, `rca_report`, `delivery_attempt`.

Revision ID: 0006
Revises: 0005
Create Date: 2026-12-10

Hypotheses, citations and RCA report versions are insert-once (a new RCA version adds rows), so
`roottrail_app` has INSERT and SELECT only on them; delivery attempts are updated as they progress.
`roottrail_retention` deletes all four row-wise after 1 year (R16).

`hypothesis_citation.evidence_id` and `hypothesis.from_memory_entry_id` have no foreign keys:
`evidence_item` is partitioned (its key includes `created_at`) and `incident_memory_entry` arrives
with a later revision.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0006"
down_revision: str | None = "0005"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE roottrail.rca_report (
            investigation_id uuid NOT NULL REFERENCES roottrail.investigation (id),
            version integer NOT NULL CHECK (version >= 1),
            outcome text NOT NULL CHECK (outcome IN (
                'RCA', 'INSUFFICIENT_EVIDENCE', 'PARTIAL_BUDGET', 'FAILED'
            )),
            summary jsonb NOT NULL DEFAULT '{}'::jsonb,
            rendered_markdown text NOT NULL,
            rendered_json jsonb NOT NULL CHECK (jsonb_typeof(rendered_json) = 'object'),
            sources_checked jsonb NOT NULL DEFAULT '[]'::jsonb
                CHECK (jsonb_typeof(sources_checked) = 'array'),
            manual_next_steps jsonb NOT NULL DEFAULT '[]'::jsonb
                CHECK (jsonb_typeof(manual_next_steps) = 'array'),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (investigation_id, version)
        )
        """
    )

    op.execute(
        """
        CREATE TABLE roottrail.hypothesis (
            id uuid PRIMARY KEY,
            investigation_id uuid NOT NULL REFERENCES roottrail.investigation (id),
            rca_version integer NOT NULL CHECK (rca_version >= 1),
            rank smallint NOT NULL CHECK (rank BETWEEN 1 AND 5),
            claim text NOT NULL CHECK (length(btrim(claim)) > 0),
            mechanism text,
            category text NOT NULL CHECK (category IN (
                'DEPLOY', 'CONFIG', 'CAPACITY', 'DEPENDENCY', 'INFRASTRUCTURE', 'DATA', 'CODE',
                'OTHER'
            )),
            score_raw numeric(4, 3) NOT NULL CHECK (score_raw BETWEEN 0 AND 1),
            score_adjusted numeric(4, 3) NOT NULL CHECK (score_adjusted BETWEEN 0 AND 1),
            confidence_band text NOT NULL CHECK (confidence_band IN ('HIGH', 'MEDIUM', 'LOW')),
            verifier_verdict text NOT NULL CHECK (verifier_verdict IN (
                'SUPPORTED', 'WEAKENED', 'REFUTED', 'NOT_VERIFIED'
            )),
            verifier_notes text,
            contradicting_evidence text[] NOT NULL DEFAULT '{}',
            next_steps jsonb NOT NULL DEFAULT '[]'::jsonb
                CHECK (jsonb_typeof(next_steps) = 'array'),
            from_memory_entry_id uuid,
            created_at timestamptz NOT NULL DEFAULT now(),
            UNIQUE (investigation_id, rca_version, rank),
            -- Bands of research R19: high >= 0.75, medium >= 0.5, low otherwise.
            CONSTRAINT hypothesis_band_matches_score CHECK (
                confidence_band = CASE
                    WHEN score_adjusted >= 0.75 THEN 'HIGH'
                    WHEN score_adjusted >= 0.50 THEN 'MEDIUM'
                    ELSE 'LOW' END
            )
        )
        """
    )

    op.execute(
        """
        CREATE TABLE roottrail.hypothesis_citation (
            hypothesis_id uuid NOT NULL REFERENCES roottrail.hypothesis (id) ON DELETE CASCADE,
            evidence_id uuid NOT NULL,
            role text NOT NULL CHECK (role IN ('SUPPORTS', 'CONTRADICTS')),
            excerpt_ref text,
            PRIMARY KEY (hypothesis_id, evidence_id, role)
        )
        """
    )
    op.execute(
        "CREATE INDEX hypothesis_citation_evidence_idx "
        "ON roottrail.hypothesis_citation (evidence_id)"
    )

    op.execute(
        """
        CREATE TABLE roottrail.delivery_attempt (
            id uuid PRIMARY KEY,
            investigation_id uuid NOT NULL,
            rca_version integer NOT NULL,
            channel_type text NOT NULL CHECK (channel_type IN ('MATTERMOST')),
            channel_ref text NOT NULL CHECK (length(channel_ref) > 0),
            posting_mode_at_delivery text NOT NULL
                CHECK (posting_mode_at_delivery IN ('SHADOW', 'ASSIST')),
            attempt_no integer NOT NULL CHECK (attempt_no >= 1),
            status text NOT NULL CHECK (status IN ('PENDING', 'DELIVERED', 'FAILED', 'GAVE_UP')),
            external_post_id text,
            error text,
            next_attempt_at timestamptz,
            delivered_at timestamptz,
            created_at timestamptz NOT NULL DEFAULT now(),
            FOREIGN KEY (investigation_id, rca_version)
                REFERENCES roottrail.rca_report (investigation_id, version),
            UNIQUE (investigation_id, rca_version, channel_ref, attempt_no),
            CONSTRAINT delivery_attempt_delivered_complete CHECK (
                status <> 'DELIVERED' OR (delivered_at IS NOT NULL AND external_post_id IS NOT NULL)
            )
        )
        """
    )
    op.execute(
        "CREATE INDEX delivery_attempt_investigation_idx "
        "ON roottrail.delivery_attempt (investigation_id, created_at DESC)"
    )
    op.execute(
        "CREATE INDEX delivery_attempt_retry_idx ON roottrail.delivery_attempt (next_attempt_at) "
        "WHERE status IN ('PENDING', 'FAILED')"
    )

    for table in ("rca_report", "hypothesis", "hypothesis_citation"):
        op.execute(f"REVOKE UPDATE, DELETE ON roottrail.{table} FROM roottrail_app")
    for table in ("rca_report", "hypothesis", "hypothesis_citation", "delivery_attempt"):
        op.execute(f"GRANT SELECT, DELETE ON roottrail.{table} TO roottrail_retention")


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
