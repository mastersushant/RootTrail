"""Baseline: schema `roottrail`, the `vector` extension check, runtime grants and helpers.

Revision ID: 0001
Revises:
Create Date: 2026-12-10

Roles (created outside the migrations: CNPG managed roles, or the local init script / Testcontainers
support): `roottrail_migrator` runs this and owns every object; `roottrail_app` gets DML only (no
DDL); `roottrail_retention` gets only what each table's revision grants explicitly (row-wise purges,
tombstones, partition maintenance through SECURITY DEFINER functions).
`roottrail_auditor` gets nothing here (its SELECT-only grants come from revision 0013, never default
privileges, research R26). Default privileges below cover tables the migrator creates later;
append-only tables revoke UPDATE/DELETE again in their own revisions (R10).
"""

from collections.abc import Sequence

from alembic import op

revision: str = "0001"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    # The extension is pre-created by the CNPG bootstrap (postInitApplicationSQL, template1) and
    # the local init script; the migrator is not a superuser, so this only works as a no-op check.
    op.execute("CREATE EXTENSION IF NOT EXISTS vector")
    op.execute("CREATE SCHEMA IF NOT EXISTS roottrail")
    op.execute("REVOKE ALL ON SCHEMA roottrail FROM PUBLIC")
    op.execute("GRANT USAGE ON SCHEMA roottrail TO roottrail_app, roottrail_retention")

    # The app reads the Alembic version for the startup check `current == head` (T025).
    op.execute("GRANT SELECT ON roottrail.alembic_version TO roottrail_app")

    # Default privileges for objects the migrator creates in later revisions.
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA roottrail "
        "GRANT SELECT, INSERT, UPDATE, DELETE ON TABLES TO roottrail_app"
    )
    op.execute(
        "ALTER DEFAULT PRIVILEGES IN SCHEMA roottrail "
        "GRANT USAGE, SELECT ON SEQUENCES TO roottrail_app"
    )
    # Functions the migrator creates are not executable by PUBLIC; revisions grant what is needed.
    # (Per-schema default privileges can only add, so this is the migrator's global default.)
    op.execute("ALTER DEFAULT PRIVILEGES REVOKE EXECUTE ON FUNCTIONS FROM PUBLIC")

    # Shared trigger function of the append-only tables (second guard after the grants, R10).
    op.execute(
        """
        CREATE FUNCTION roottrail.reject_mutation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            RAISE EXCEPTION 'roottrail.% is append-only: % is not allowed', TG_TABLE_NAME, TG_OP;
        END
        $$
        """
    )


def downgrade() -> None:
    raise NotImplementedError("RootTrail migrations are forward-only (research R9)")
