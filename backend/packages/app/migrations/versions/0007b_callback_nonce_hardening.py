"""Tighten `roottrail_app`'s rights on `callback_nonce` (FR-039, R13; security review L5).

Revision ID: 0007b
Revises: 0007a
Create Date: 2026-12-11

`roottrail_app` received full DML on `callback_nonce` through the default privileges of revision
0001, but the callback path only inserts, reads and marks a nonce used once. Now:

- `DELETE` (and `TRUNCATE`) are revoked: only `roottrail_retention` purges (revision 0007a);
- `UPDATE` is column-level, `used_at` and `used_by` only;
- a trigger refuses any update that changes a used nonce (`used_at` or `used_by` once set), so a
  consumed nonce can never become usable again, whatever role runs the update.
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0007b"
down_revision: str | None = "0007a"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("REVOKE UPDATE, DELETE, TRUNCATE ON roottrail.callback_nonce FROM roottrail_app")
    op.execute("GRANT UPDATE (used_at, used_by) ON roottrail.callback_nonce TO roottrail_app")
    op.execute(
        """
        CREATE FUNCTION roottrail.callback_nonce_used_once() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF OLD.used_at IS NOT NULL AND (
                NEW.used_at IS DISTINCT FROM OLD.used_at
                OR NEW.used_by IS DISTINCT FROM OLD.used_by
            ) THEN
                RAISE EXCEPTION 'a used callback nonce cannot be changed';
            END IF;
            RETURN NEW;
        END
        $$
        """
    )
    op.execute(
        "CREATE TRIGGER callback_nonce_used_once BEFORE UPDATE ON roottrail.callback_nonce "
        "FOR EACH ROW EXECUTE FUNCTION roottrail.callback_nonce_used_once()"
    )


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
