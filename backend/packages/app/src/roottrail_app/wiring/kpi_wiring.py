"""KPI wiring (T144, T144a): `KpiQueries` from `roottrail.kpi.storm.*`, and the snapshot job.

`build_kpi_queries` also gives the assist gate (T150a) its `ShadowAccuracySource`; the look-back is
`roottrail.posting-mode.assist-gate.lookback-days`, passed by the gate per call.
"""

from datetime import timedelta
from typing import Final

from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.config import Settings
from roottrail_domain.clock import Clock, SystemClock
from roottrail_knowledge.kpi import KpiQueries, KpiSnapshotJob, StormDefinition

__all__ = ["KPI_SNAPSHOT_INTERVAL", "build_kpi_queries", "build_kpi_snapshot_job"]

KPI_SNAPSHOT_INTERVAL: Final = timedelta(hours=1)
"""How often the worker checks for a month due for its snapshot (each month is written once)."""


def build_kpi_queries(settings: Settings, engine: AsyncEngine) -> KpiQueries:
    storm = settings.kpi.storm
    return KpiQueries(
        engine, StormDefinition(window=storm.window, min_notifications=storm.min_notifications)
    )


def build_kpi_snapshot_job(
    settings: Settings, engine: AsyncEngine, clock: Clock | None = None
) -> KpiSnapshotJob:
    return KpiSnapshotJob(
        engine, build_kpi_queries(settings, engine), clock if clock is not None else SystemClock()
    )
