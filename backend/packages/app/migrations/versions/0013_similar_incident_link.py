"""Similar-incident links (US6, FR-015, FR-042, T167).

Revision ID: 0013
Revises: 0012
Create Date: 2026-12-13

`similar_incident_link` records which `ACTIVE` incident-memory entries were offered to an RCA
version as leads, why they were considered similar and what current evidence made of them
(data-model.md `SimilarIncidentLink`):

- one row per (investigation, RCA version, memory entry): an amendment writes a new RCA version
  with its own links, in the same transaction as the report (insert-once, like `hypothesis`);
- `similarity` is the cosine similarity of the embeddings, `rerank_score` the deterministic
  re-score (alert-name overlap, category, recency), `matching_features` the shared alert names,
  category and labels (jsonb object), `disposition` `SUPPORTED_BY_EVIDENCE`, `CONTRADICTED` or
  `NOT_ASSESSED`;
- `roottrail_app` has INSERT and SELECT only; `roottrail_retention` deletes rows after 1 year with
  the rest of the RCA (R16).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0013"
down_revision: str | None = "0012"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE roottrail.similar_incident_link (
            investigation_id uuid NOT NULL,
            rca_version integer NOT NULL,
            memory_entry_id uuid NOT NULL REFERENCES roottrail.incident_memory_entry (id),
            similarity double precision NOT NULL CHECK (similarity BETWEEN -1 AND 1),
            rerank_score double precision,
            matching_features jsonb NOT NULL DEFAULT '{}'::jsonb
                CHECK (jsonb_typeof(matching_features) = 'object'),
            disposition text NOT NULL CHECK (disposition IN (
                'SUPPORTED_BY_EVIDENCE', 'CONTRADICTED', 'NOT_ASSESSED'
            )),
            created_at timestamptz NOT NULL DEFAULT now(),
            PRIMARY KEY (investigation_id, rca_version, memory_entry_id),
            FOREIGN KEY (investigation_id, rca_version)
                REFERENCES roottrail.rca_report (investigation_id, version)
        )
        """
    )
    op.execute(
        "CREATE INDEX similar_incident_link_memory_entry_idx "
        "ON roottrail.similar_incident_link (memory_entry_id)"
    )
    op.execute(
        "REVOKE UPDATE, DELETE, TRUNCATE ON roottrail.similar_incident_link FROM roottrail_app"
    )
    op.execute("GRANT SELECT, DELETE ON roottrail.similar_incident_link TO roottrail_retention")


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
