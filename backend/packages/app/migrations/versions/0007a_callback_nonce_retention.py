"""Retention of the Mattermost callback nonces (FR-039, R13, data-model.md "CallbackNonce").

Revision ID: 0007a
Revises: 0007
Create Date: 2026-12-11

`roottrail_retention` deletes `callback_nonce` rows one day after their `expires_at` (row-wise, like
the other short-lived tables; the `callback_nonce_expires_idx` index of revision 0007 serves the
purge). It may read and delete them; nothing else is granted.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0007a"
down_revision: str | None = "0007"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("GRANT SELECT, DELETE ON roottrail.callback_nonce TO roottrail_retention")


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
