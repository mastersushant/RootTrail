"""Alembic environment for RootTrail (research R9).

Builds an async SQLAlchemy engine (psycopg 3) from the URL set in the Alembic config as
`sqlalchemy.url` (by `roottrail-worker job migrate` from `ROOTTRAIL__DB__MIGRATOR_URL`, or by the
release gate for its scratch database). Imports only Alembic and SQLAlchemy, never `roottrail_app`,
so the packaged revisions can run without application code. The version table lives in schema
`roottrail` (the migrator has no CREATE on `public`); all revisions run in one transaction under an
advisory lock, so concurrent migration Jobs serialise and a failed upgrade leaves nothing behind.
"""

import asyncio
import sys

from alembic import context
from sqlalchemy import pool, text
from sqlalchemy.engine import Connection
from sqlalchemy.ext.asyncio import async_engine_from_config

SCHEMA = "roottrail"
VERSION_TABLE = "alembic_version"
# Arbitrary constant key of the migration advisory lock (pg_advisory_xact_lock).
MIGRATION_LOCK_KEY = 7_206_552_001

config = context.config


def run_migrations_offline() -> None:
    """Emit SQL to stdout (`alembic upgrade head --sql`) for review; never used by the Job."""
    context.configure(
        url=config.get_main_option("sqlalchemy.url"),
        target_metadata=None,
        literal_binds=True,
        version_table_schema=SCHEMA,
        version_table=VERSION_TABLE,
    )
    with context.begin_transaction():
        context.run_migrations()


def _run_in_connection(connection: Connection) -> None:
    connection.execute(text("SELECT pg_advisory_xact_lock(:key)"), {"key": MIGRATION_LOCK_KEY})
    connection.execute(text(f"CREATE SCHEMA IF NOT EXISTS {SCHEMA}"))
    context.configure(
        connection=connection,
        target_metadata=None,
        version_table_schema=SCHEMA,
        version_table=VERSION_TABLE,
    )
    # The connection is already in a transaction, so this is a no-op context: everything,
    # including the schema, commits together below.
    with context.begin_transaction():
        context.run_migrations()
    connection.commit()


async def _run_online() -> None:
    engine = async_engine_from_config(
        config.get_section(config.config_ini_section, {}),
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    try:
        async with engine.connect() as connection:
            await connection.run_sync(_run_in_connection)
    finally:
        await engine.dispose()


def run_migrations_online() -> None:
    # psycopg's async mode cannot use the Windows Proactor event loop.
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    asyncio.run(_run_online(), loop_factory=loop_factory)


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
