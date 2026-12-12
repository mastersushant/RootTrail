"""`KpiSnapshotJob`: monthly `kpi_snapshot` rows, kept past the 1-year retention (R16, R20, T144).

A month is snapshotted once it is mature: 7 days after it ended, so every resolution of the month
has had its full 7-day grading window (SC-008). The worker checks hourly (`run_due`) and writes
each mature month of the last 13 that has no overall row yet, from the first month with data;
`roottrail-worker job kpi-snapshot [--month YYYY-MM]` runs the same thing once. Rows are
insert-once (revision 0010 rejects updates): a month that already has its overall row is skipped,
so a rerun never overwrites history computed before a retention purge. Each month is written in
one transaction (overall row with `service_id` null plus one row per service) under an advisory
lock, so concurrent worker replicas write it once.
"""

import json
import logging
import uuid
from datetime import date, datetime
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_domain.clock import Clock
from roottrail_domain.model import ServiceScope
from roottrail_knowledge.kpi.kpi_queries import GRADING_WINDOW, KpiPeriod, KpiQueries, KpiSet

__all__ = ["KPI_SNAPSHOT_LOCK_KEY", "KpiSnapshotJob"]

_log = logging.getLogger(__name__)

KPI_SNAPSHOT_LOCK_KEY: Final = 0x524F_4F54_4B50_4953  # "ROOTKPIS"
MONTHS_BACK: Final = 13

_LOCK = text("SELECT pg_advisory_xact_lock(:key)")
_EXISTS = text(
    "SELECT EXISTS (SELECT 1 FROM roottrail.kpi_snapshot WHERE period = :period "
    "AND service_id IS NULL)"
)
_FIRST_DATA = text(
    "SELECT least((SELECT min(group_opened_at) FROM roottrail.investigation), "
    "(SELECT min(first_received_at) FROM roottrail.alert WHERE service_id IS NOT NULL))"
)
_INSERT = text(
    """
    INSERT INTO roottrail.kpi_snapshot (
        id, period, service_id, alerts, investigations, time_to_rca_p50_s, time_to_rca_p90_s,
        top1_accuracy, graded_count, unverified_count, capped_alerts, ack_source_counts,
        auto_triage_rate, usefulness_rate, cost_per_investigation, unapproved_actions,
        blocked_attempts, grading_rate_7d, storm_windows, storm_notifications,
        storm_investigations, storm_investigation_ratio, computed_at
    ) VALUES (
        :id, :period, :service_id, :alerts, :investigations, :p50, :p90, :top1, :graded,
        :unverified, :capped, CAST(:acks AS jsonb), :auto_triage, :useful, :cost, :unapproved,
        :blocked, :grading, :storm_windows, :storm_notifications, :storm_investigations,
        :storm_ratio, :computed_at
    ) ON CONFLICT (period, service_id) DO NOTHING
    """
)


def _month(value: date) -> date:
    return value.replace(day=1)


def _add_months(month: date, months: int) -> date:
    index = month.year * 12 + month.month - 1 + months
    return date(index // 12, index % 12 + 1, 1)


def _row(
    period: date, service_id: uuid.UUID | None, kpis: KpiSet, now: datetime
) -> dict[str, object]:
    return {
        "id": uuid.uuid4(),
        "period": period,
        "service_id": service_id,
        "alerts": kpis.alerts,
        "investigations": kpis.investigations,
        "p50": kpis.time_to_rca_p50_s,
        "p90": kpis.time_to_rca_p90_s,
        "top1": kpis.top1_accuracy,
        "graded": kpis.graded_count,
        "unverified": kpis.unverified_count,
        "capped": kpis.capped_alerts,
        "acks": json.dumps(dict(kpis.ack_source_counts)),
        "auto_triage": kpis.auto_triage_rate,
        "useful": kpis.usefulness_rate,
        "cost": kpis.cost_per_investigation,
        "unapproved": kpis.unapproved_actions,
        "blocked": kpis.blocked_attempts,
        "grading": kpis.grading_rate_7d,
        "storm_windows": kpis.storm_windows,
        "storm_notifications": kpis.storm_notifications,
        "storm_investigations": kpis.storm_investigations,
        "storm_ratio": kpis.storm_investigation_ratio,
        "computed_at": now,
    }


class KpiSnapshotJob:
    def __init__(self, engine: AsyncEngine, queries: KpiQueries, clock: Clock) -> None:
        self._engine = engine
        self._queries = queries
        self._clock = clock

    def is_mature(self, month: date) -> bool:
        """Whether `month` ended at least 7 days ago."""
        return KpiPeriod.month(month).end + GRADING_WINDOW <= self._clock.now()

    async def snapshot_month(self, month: date) -> bool:
        """Write the snapshot rows of `month`; False when they already exist."""
        period = _month(month)
        now = self._clock.now()
        async with self._engine.connect() as conn:
            if (await conn.execute(_EXISTS, {"period": period})).scalar_one():
                return False
        report = await self._queries.report(
            KpiPeriod.month(period), ServiceScope.everything(), as_of=now
        )
        rows = [_row(period, None, report.overall, now)]
        rows += [_row(period, sid, kpis, now) for sid, kpis in report.per_service.items()]
        async with self._engine.begin() as conn:
            await conn.execute(_LOCK, {"key": KPI_SNAPSHOT_LOCK_KEY})
            if (await conn.execute(_EXISTS, {"period": period})).scalar_one():
                return False
            for row in rows:
                await conn.execute(_INSERT, row)
        _log.info("kpi snapshot written", extra={"period": period.isoformat(), "rows": len(rows)})
        return True

    async def due_months(self) -> list[date]:
        """Mature months of the last 13 from the first month with data (oldest first)."""
        now = self._clock.now()
        async with self._engine.connect() as conn:
            first: datetime | None = (await conn.execute(_FIRST_DATA)).scalar_one()
        if first is None:
            return []
        latest = _add_months(_month(now.date()), -1)
        if not self.is_mature(latest):
            latest = _add_months(latest, -1)
        month = max(_month(first.date()), _add_months(latest, 1 - MONTHS_BACK))
        months: list[date] = []
        while month <= latest:
            months.append(month)
            month = _add_months(month, 1)
        return months

    async def run_due(self) -> list[date]:
        """Snapshot every due month that has none yet; returns the months written."""
        return [month for month in await self.due_months() if await self.snapshot_month(month)]

    async def run_scheduled(self) -> None:
        """The worker's hourly tick: a failure is logged and retried next hour, never fatal."""
        try:
            await self.run_due()
        except Exception:  # noqa: BLE001 - the scheduler would stop the worker
            _log.exception("kpi snapshot failed; retrying at the next tick")
