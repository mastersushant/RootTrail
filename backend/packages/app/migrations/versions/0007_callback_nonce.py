"""Single-use nonces of the state-changing Mattermost callbacks (FR-039, research R13, T112).

Revision ID: 0007
Revises: 0006b
Create Date: 2026-12-10

A row is inserted when `roottrail-api` issues the user-bound second step of a button (the
ephemeral **Confirm**, or the grade dialog of T140) and is marked used exactly once with
`UPDATE ... WHERE used_at IS NULL` (`roottrail_delivery.mattermost.nonce_store`). Channel-post
opener buttons carry no nonce. Rows are purged one day after `expires_at` (data-model.md
"CallbackNonce"); the index on `expires_at` serves that purge. `roottrail_app` gets DML through
the default privileges of revision 0001; nothing else is granted.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0007"
down_revision: str | None = "0006b"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        r"""
        CREATE TABLE roottrail.callback_nonce (
            nonce char(32) PRIMARY KEY CHECK (nonce ~ '^[0-9a-f]{32}$'),
            investigation_id uuid NOT NULL
                REFERENCES roottrail.investigation (id) ON DELETE CASCADE,
            action text NOT NULL CHECK (action IN (
                'ACKNOWLEDGE', 'GRADE_CORRECT', 'GRADE_PARTIAL', 'GRADE_WRONG', 'USEFUL',
                'NOT_USEFUL', 'DIALOG')),
            mattermost_user_id text NOT NULL CHECK (length(mattermost_user_id) > 0),
            expires_at timestamptz NOT NULL,
            used_at timestamptz,
            used_by text CHECK (length(used_by) > 0),
            CONSTRAINT callback_nonce_used_complete CHECK ((used_at IS NULL) = (used_by IS NULL))
        )
        """
    )
    op.execute("CREATE INDEX callback_nonce_expires_idx ON roottrail.callback_nonce (expires_at)")


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
