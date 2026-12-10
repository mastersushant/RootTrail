"""Deletion of completed worker calls older than `roottrail.worker-call.retention-hours` (T052a).

Called by the daily retention task (T179) inside `roottrail-worker`; rows that are still `PENDING`
or `RUNNING` are never deleted.
"""

from datetime import datetime, timedelta

from sqlalchemy import delete
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.workercall.tables import worker_call


async def purge_completed_worker_calls(
    engine: AsyncEngine, *, now: datetime, retention: timedelta
) -> int:
    """Delete rows completed before `now - retention`; returns how many."""
    async with engine.begin() as conn:
        result = await conn.execute(
            delete(worker_call).where(
                worker_call.c.completed_at.is_not(None),
                worker_call.c.completed_at < now - retention,
            )
        )
    return result.rowcount
