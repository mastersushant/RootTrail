"""`audit_event.action` `BENCHMARK_GATE_WAIVER_APPROVED`: release-gate waiver approvals (T175d).

Revision ID: 0015
Revises: 0014
Create Date: 2026-12-13

Every approval of a release-gate waiver (`POST /api/v1/admin/benchmark-runs/{id}/waiver-approvals`,
Principle IV) writes one audit event; the approval that completes the dual approval says so
(`waived`). Only the CHECK of `audit_event.action` changes (the partitions inherit it).

Unlike the earlier revisions this one has a downgrade: it restores the previous action list. It
refuses while any `BENCHMARK_GATE_WAIVER_APPROVED` event exists, because audit events are
append-only and are never deleted to make a downgrade possible.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0015"
down_revision: str | None = "0014"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None

_BEFORE = (
    "SERVICE_CREATED",
    "SERVICE_UPDATED",
    "POSTING_MODE_CHANGED",
    "POSTING_MODE_CHANGE_REFUSED",
    "KILL_SWITCH_ACTIVATED",
    "KILL_SWITCH_RELEASED",
    "IMPORT_RUN",
    "RETENTION_PURGE",
    "EXTERNAL_CALL",
    "EXTERNAL_CALL_BLOCKED",
    "GRADE_RECORDED",
    "GRADE_CHANGED",
    "CALLBACK_REJECTED",
    "WEBHOOK_AUTH_REJECTED",
    "ALERT_SOURCE_RATE_LIMITED",
    "MEMORY_PROMOTION_DECIDED",
    "ASSIST_GATE_WAIVER_APPROVED",
    "ASSIST_GATE_WAIVER_EXPIRED",
    "ASSIST_GATE_WAIVER_CANCELLED",
    "LOGIN",
)
_NEW = "BENCHMARK_GATE_WAIVER_APPROVED"
_CONSTRAINT = "audit_event_action_check"


def _set_actions(actions: Sequence[str]) -> None:
    values = ", ".join(f"'{a}'" for a in actions)
    op.execute(f"ALTER TABLE roottrail.audit_event DROP CONSTRAINT {_CONSTRAINT}")
    op.execute(
        f"ALTER TABLE roottrail.audit_event ADD CONSTRAINT {_CONSTRAINT} "
        f"CHECK (action IN ({values}))"
    )


def upgrade() -> None:
    _set_actions((*_BEFORE, _NEW))


def downgrade() -> None:
    op.execute(
        """
        DO $$
        BEGIN
            IF EXISTS (
                SELECT 1 FROM roottrail.audit_event
                 WHERE action = 'BENCHMARK_GATE_WAIVER_APPROVED'
            ) THEN
                RAISE EXCEPTION 'revision 0015 cannot be downgraded: '
                    'BENCHMARK_GATE_WAIVER_APPROVED audit events exist (append-only)';
            END IF;
        END
        $$
        """
    )
    _set_actions(_BEFORE)
