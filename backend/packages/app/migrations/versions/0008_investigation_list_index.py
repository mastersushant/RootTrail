"""Indexes for the investigation list (FR-024, US2, T124).

Revision ID: 0008
Revises: 0007b
Create Date: 2026-12-11

The list is ordered newest first by `coalesce(started_at, group_opened_at)` (an investigation
that never started, queued or `NOT_INVESTIGATED`, is listed at the time its alert group opened),
with keyset pagination on that value and `id`. Revision 0003's `(service_id, started_at DESC)`
cannot serve that order, so two expression indexes back it: one for callers who see every service
and one per service for group-scoped callers and the service filter.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0008"
down_revision: str | None = "0007b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "CREATE INDEX investigation_listed_idx ON roottrail.investigation "
        "((coalesce(started_at, group_opened_at)) DESC, id DESC)"
    )
    op.execute(
        "CREATE INDEX investigation_service_listed_idx ON roottrail.investigation "
        "(service_id, (coalesce(started_at, group_opened_at)) DESC, id DESC)"
    )


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
