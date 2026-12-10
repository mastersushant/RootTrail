"""Startup schema check: `roottrail-api` and `roottrail-worker` run only on the head schema (T025).

The processes never run DDL (research R9, plan P4); the Helm migration Job applies the revisions
before the Deployments roll. At start-up each process compares the database's Alembic version
(`roottrail.alembic_version`, readable by `roottrail_app` since revision 0001) with the single head
revision packaged with this build and refuses to start on a mismatch; the `schema` readiness check
reports the same comparison while running.
"""

from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.jobs.migrate import head_revision


class SchemaNotAtHeadError(RuntimeError):
    """The database schema is not at the revision this build expects."""

    def __init__(self, current: str | None, head: str) -> None:
        super().__init__(
            f"database schema is at {current or 'no revision'}, this build needs {head}; "
            "run `roottrail-worker job migrate`"
        )
        self.current = current
        self.head = head


async def current_revision(engine: AsyncEngine) -> str | None:
    """The applied Alembic revision, or None when the version table is missing or empty."""
    async with engine.connect() as conn:
        try:
            rows = (
                (await conn.execute(text("SELECT version_num FROM roottrail.alembic_version")))
                .scalars()
                .all()
            )
        except DBAPIError:
            return None
    if len(rows) != 1:
        return None
    return str(rows[0])


class SchemaCheck:
    """Compares the database revision with the packaged head (computed once per process)."""

    def __init__(self, engine: AsyncEngine, head: str | None = None) -> None:
        self._engine = engine
        self._head = head if head is not None else head_revision()

    @property
    def head(self) -> str:
        return self._head

    async def at_head(self) -> bool:
        return await current_revision(self._engine) == self._head

    async def require_at_head(self) -> None:
        current = await current_revision(self._engine)
        if current != self._head:
            raise SchemaNotAtHeadError(current, self._head)
