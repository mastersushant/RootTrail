"""Append-only `audit_event`, monthly range-partitioned on `occurred_at`.

Revision ID: 0005
Revises: 0004
Create Date: 2026-12-10

Metadata only (FR-035), hash-chained (R10), audit retention (default 7 years, R16). `roottrail_app`
has INSERT and SELECT only; the `BEFORE UPDATE OR DELETE` and `BEFORE TRUNCATE` triggers raise
for every role. `roottrail_retention` may INSERT (its `RETENTION_PURGE` anchor event) and drops
old partitions through `roottrail.drop_partitions_before` (registered here as a monthly table
with a 365-day `min_retention` floor, the minimum configurable audit retention).
`investigation_id` has no foreign key: audit events outlive the data they describe.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0005"
down_revision: str | None = "0004"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

INITIAL_MONTHS_BEHIND = 1
INITIAL_MONTHS_AHEAD = 6


def upgrade() -> None:
    op.execute(
        r"""
        CREATE TABLE roottrail.audit_event (
            id uuid NOT NULL,
            occurred_at timestamptz NOT NULL,
            actor text NOT NULL CHECK (length(actor) > 0),
            actor_role text CHECK (actor_role IN ('VIEWER', 'OPERATOR', 'AUDITOR')),
            action text NOT NULL CHECK (action IN (
                'SERVICE_CREATED', 'SERVICE_UPDATED', 'POSTING_MODE_CHANGED',
                'POSTING_MODE_CHANGE_REFUSED', 'KILL_SWITCH_ACTIVATED', 'KILL_SWITCH_RELEASED',
                'IMPORT_RUN', 'RETENTION_PURGE', 'EXTERNAL_CALL', 'EXTERNAL_CALL_BLOCKED',
                'GRADE_RECORDED', 'GRADE_CHANGED', 'CALLBACK_REJECTED', 'WEBHOOK_AUTH_REJECTED',
                'ALERT_SOURCE_RATE_LIMITED', 'MEMORY_PROMOTION_DECIDED',
                'ASSIST_GATE_WAIVER_APPROVED', 'ASSIST_GATE_WAIVER_EXPIRED',
                'ASSIST_GATE_WAIVER_CANCELLED', 'LOGIN'
            )),
            target_type text,
            target_id text,
            before jsonb,
            after jsonb,
            investigation_id uuid,
            classification text CHECK (classification IN ('READ', 'WRITE', 'BLOCKED')),
            approved boolean,
            prev_hash char(64) CHECK (prev_hash ~ '^[0-9a-f]{64}$'),
            hash char(64) NOT NULL CHECK (hash ~ '^[0-9a-f]{64}$'),
            PRIMARY KEY (id, occurred_at),
            -- External calls carry a classification (US7-3, SC-005): EXTERNAL_CALL is READ or
            -- WRITE, EXTERNAL_CALL_BLOCKED is BLOCKED; other actions have none.
            CONSTRAINT audit_event_classification_matches_action CHECK (
                (action = 'EXTERNAL_CALL' AND classification IN ('READ', 'WRITE'))
                OR (action = 'EXTERNAL_CALL_BLOCKED' AND classification = 'BLOCKED')
                OR (action NOT IN ('EXTERNAL_CALL', 'EXTERNAL_CALL_BLOCKED')
                    AND classification IS NULL)
            ),
            -- `approved` is set exactly for WRITE calls (FR-006).
            CONSTRAINT audit_event_approved_only_for_write CHECK (
                (approved IS NOT NULL) = (classification IS NOT DISTINCT FROM 'WRITE')
            ),
            CONSTRAINT audit_event_target_complete CHECK (
                target_id IS NULL OR target_type IS NOT NULL
            )
        ) PARTITION BY RANGE (occurred_at)
        """
    )
    op.execute(
        "CREATE INDEX audit_event_investigation_idx ON roottrail.audit_event (investigation_id) "
        "WHERE investigation_id IS NOT NULL"
    )
    op.execute("CREATE INDEX audit_event_action_idx ON roottrail.audit_event (action, occurred_at)")
    op.execute("CREATE INDEX audit_event_occurred_idx ON roottrail.audit_event (occurred_at)")

    op.execute("REVOKE UPDATE, DELETE, TRUNCATE ON roottrail.audit_event FROM roottrail_app")
    op.execute("GRANT SELECT, INSERT ON roottrail.audit_event TO roottrail_retention")
    op.execute(
        "CREATE TRIGGER audit_event_append_only BEFORE UPDATE OR DELETE ON roottrail.audit_event "
        "FOR EACH ROW EXECUTE FUNCTION roottrail.reject_mutation()"
    )
    op.execute(
        "CREATE TRIGGER audit_event_no_truncate BEFORE TRUNCATE ON roottrail.audit_event "
        "FOR EACH STATEMENT EXECUTE FUNCTION roottrail.reject_mutation()"
    )

    op.execute(
        # The configured audit-days (default 2557) is enforced by the retention job and startup
        # validation (T119); this 365-day floor (the config minimum) is the DB backstop.
        "INSERT INTO roottrail.partition_granularity (table_name, granularity, min_retention) "
        "VALUES ('audit_event', 'month', interval '365 days')"
    )
    op.execute(
        "SELECT roottrail.ensure_partitions('audit_event', "
        f"now() - interval '{INITIAL_MONTHS_BEHIND} months', "
        f"now() + interval '{INITIAL_MONTHS_AHEAD} months')"
    )


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
