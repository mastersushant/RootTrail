"""Service keys of a caller's visible service set, for `GET /api/v1/me` (FR-040)."""

from typing import Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_domain.model import ServiceScope


class ServiceKeyLookup(Protocol):
    async def keys(self, scope: ServiceScope) -> list[str]:
        """Keys of the services in `scope`, sorted."""
        ...


class PostgresServiceKeyLookup:
    """Reads `roottrail.service` (revision 0002) as `roottrail_app`."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def keys(self, scope: ServiceScope) -> list[str]:
        if not scope.all_services and not scope.service_ids:
            return []
        async with self._engine.connect() as conn:
            if scope.all_services:
                result = await conn.execute(text("SELECT key FROM roottrail.service ORDER BY key"))
            else:
                result = await conn.execute(
                    text("SELECT key FROM roottrail.service WHERE id = ANY(:ids) ORDER BY key"),
                    {"ids": list(scope.service_ids)},
                )
            return [str(key) for key in result.scalars()]
