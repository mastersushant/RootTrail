"""`roottrail_auditor`: schema USAGE and SELECT on the seven audited content tables (T186a).

Revision ID: 0018
Revises: 0015
Create Date: 2026-12-13

The sampled content audit (`roottrail-worker job content-audit`, CronJob `roottrail-content-audit`,
plan P16, research R26) connects as `roottrail_auditor`. That role gets `USAGE` on the schema and
`SELECT` on exactly the seven tables the audit samples, nothing else: no default privileges, so a
table added later is never readable by it implicitly, and no INSERT/UPDATE/DELETE anywhere.
Partitioned tables (`trace_step`, `evidence_item`, `alert`) are read through their parent, which is
where PostgreSQL checks the privilege.

Forward-only like 0001-0014: the downgrade raises.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0018"
down_revision: str | None = "0015"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

AUDITED_TABLES = (
    "trace_step",
    "evidence_item",
    "incident_memory_entry",
    "historical_incident",
    "grade",
    "rca_report",
    "alert",
)


def upgrade() -> None:
    op.execute("GRANT USAGE ON SCHEMA roottrail TO roottrail_auditor")
    for table in AUDITED_TABLES:
        op.execute(f"GRANT SELECT ON roottrail.{table} TO roottrail_auditor")


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
