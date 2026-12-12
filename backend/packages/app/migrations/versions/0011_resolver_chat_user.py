"""The resolver's Mattermost user id for grade reminders (US3, FR-029, T140/T145).

Revision ID: 0011
Revises: 0010
Create Date: 2026-12-11

`investigation.resolver` holds an SSO subject, but a direct message needs the 26-character
Mattermost user id. `roottrail-api` stores it in `resolver_chat_user_id` when a Mattermost
Acknowledge, grade dialog or usefulness rating of the resolver (the clicker's SSO subject equals
`resolver`) is accepted; the hourly grade reminder in `roottrail-worker` sends its direct message
to that id. Nullable: without it the reminder falls back to the RCA's shadow-channel thread.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0011"
down_revision: str | None = "0010"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        "ALTER TABLE roottrail.investigation ADD COLUMN resolver_chat_user_id text "
        "CONSTRAINT investigation_resolver_chat_user_id_format "
        "CHECK (resolver_chat_user_id ~ '^[a-z0-9]{26}$')"
    )


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
