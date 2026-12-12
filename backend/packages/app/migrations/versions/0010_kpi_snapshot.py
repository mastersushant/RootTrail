"""Monthly KPI snapshots (US3, FR-031, SC-002/003/008/009/010, research R20, T137).

Revision ID: 0010
Revises: 0009
Create Date: 2026-12-11

`kpi_snapshot` keeps one row per month and service (`service_id` null = overall), written by the
KPI snapshot job in `roottrail-worker` (`roottrail_knowledge.kpi.kpi_snapshot_job`). The rows are
kept past the 1-year data retention (R16), so they are insert-once: `roottrail_app` may INSERT and
SELECT only, an UPDATE trigger stops even the owner, and `roottrail_retention` gets nothing. The
unique key treats a null `service_id` as one value (`NULLS NOT DISTINCT`), so each month has at
most one overall row.

Rates and accuracies are fractions in [0, 1]; `ack_source_counts` maps each acknowledgement source
(plus `UNACKNOWLEDGED`) to a count of alerts.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0010"
down_revision: str | None = "0009"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def _fraction(column: str) -> str:
    return f"{column} numeric CHECK ({column} BETWEEN 0 AND 1)"


def _count(column: str) -> str:
    return f"{column} integer NOT NULL DEFAULT 0 CHECK ({column} >= 0)"


def upgrade() -> None:
    counts = ",\n            ".join(
        _count(c)
        for c in (
            "alerts",
            "investigations",
            "graded_count",
            "unverified_count",
            "capped_alerts",
            "unapproved_actions",
            "blocked_attempts",
            "storm_windows",
            "storm_notifications",
            "storm_investigations",
        )
    )
    fractions = ",\n            ".join(
        _fraction(c)
        for c in ("top1_accuracy", "auto_triage_rate", "usefulness_rate", "grading_rate_7d")
    )
    op.execute(
        f"""
        CREATE TABLE roottrail.kpi_snapshot (
            id uuid PRIMARY KEY,
            period date NOT NULL CHECK (extract(day FROM period) = 1),
            service_id uuid REFERENCES roottrail.service (id),
            {counts},
            time_to_rca_p50_s double precision CHECK (time_to_rca_p50_s >= 0),
            time_to_rca_p90_s double precision CHECK (time_to_rca_p90_s >= 0),
            {fractions},
            ack_source_counts jsonb NOT NULL DEFAULT '{{}}'::jsonb
                CHECK (jsonb_typeof(ack_source_counts) = 'object'),
            cost_per_investigation numeric CHECK (cost_per_investigation >= 0),
            storm_investigation_ratio numeric CHECK (storm_investigation_ratio >= 0),
            computed_at timestamptz NOT NULL DEFAULT now(),
            CONSTRAINT kpi_snapshot_period_service_key
                UNIQUE NULLS NOT DISTINCT (period, service_id)
        )
        """
    )
    op.execute("REVOKE UPDATE, DELETE, TRUNCATE ON roottrail.kpi_snapshot FROM roottrail_app")
    op.execute(
        "CREATE TRIGGER kpi_snapshot_insert_once BEFORE UPDATE ON roottrail.kpi_snapshot "
        "FOR EACH ROW EXECUTE FUNCTION roottrail.reject_mutation()"
    )
    op.execute(
        "CREATE TRIGGER kpi_snapshot_no_truncate BEFORE TRUNCATE ON roottrail.kpi_snapshot "
        "FOR EACH STATEMENT EXECUTE FUNCTION roottrail.reject_mutation()"
    )


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
