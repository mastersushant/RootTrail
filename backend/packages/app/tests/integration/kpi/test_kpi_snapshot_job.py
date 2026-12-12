"""T144: `KpiSnapshotJob` writes each mature month once (overall + per service), never overwrites.

Also the `roottrail-worker job kpi-snapshot` entry point (`--month` parsing).
"""

import argparse
from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.jobs import JOBS
from roottrail_app.jobs.kpi_snapshot import parse_month
from roottrail_domain.clock import FixedClock
from roottrail_knowledge.kpi import KpiQueries, KpiSnapshotJob

pytestmark = pytest.mark.integration

D = timedelta(days=1)


async def test_snapshot_month_writes_overall_and_service_rows_once(
    seeder: Any, app_engine: AsyncEngine
) -> None:
    month = seeder.random_month()
    t = seeder.month_start(month) + D
    service, _ = seeder.service("team-a")
    run = seeder.investigation(service, t, cost="3.0")
    seeder.delivery(run, t + timedelta(seconds=90))
    seeder.alert(service, run, t, notifications=2)
    seeder.grade(run, t + D, "CORRECT")
    clock = FixedClock(seeder.month_start(seeder.next_month(month)) + 8 * D)
    job = KpiSnapshotJob(app_engine, KpiQueries(app_engine), clock)

    assert job.is_mature(month)
    assert await job.snapshot_month(month) is True
    assert await job.snapshot_month(month) is False  # insert-once

    async with app_engine.connect() as conn:
        row = (
            await conn.execute(
                text(
                    "SELECT alerts, investigations, time_to_rca_p50_s, top1_accuracy, "
                    "graded_count, cost_per_investigation, ack_source_counts "
                    "FROM roottrail.kpi_snapshot WHERE period = :p AND service_id = :s"
                ),
                {"p": month, "s": service},
            )
        ).one()
        overall = (
            await conn.execute(
                text(
                    "SELECT count(*) FROM roottrail.kpi_snapshot "
                    "WHERE period = :p AND service_id IS NULL"
                ),
                {"p": month},
            )
        ).scalar_one()
    assert (row.alerts, row.investigations, row.graded_count) == (1, 1, 1)
    assert row.time_to_rca_p50_s == pytest.approx(90)
    assert float(row.top1_accuracy) == pytest.approx(1.0)
    assert float(row.cost_per_investigation) == pytest.approx(3.0)
    assert row.ack_source_counts["UNACKNOWLEDGED"] == 1
    assert overall == 1


async def test_due_months_are_mature_and_bounded(app_engine: AsyncEngine, seeder: Any) -> None:
    month = seeder.random_month()
    following = seeder.next_month(month)
    early = KpiSnapshotJob(
        app_engine, KpiQueries(app_engine), FixedClock(seeder.month_start(following) + 3 * D)
    )
    assert not early.is_mature(month)
    due = await early.due_months()
    assert month not in due
    assert len(due) <= 13
    assert due == sorted(due)

    ripe = KpiSnapshotJob(
        app_engine, KpiQueries(app_engine), FixedClock(seeder.month_start(following) + 7 * D)
    )
    assert (await ripe.due_months())[-1] == month


def test_job_is_registered_and_parses_months() -> None:
    assert "kpi-snapshot" in JOBS
    assert parse_month("2027-03").isoformat() == "2027-03-01"
    for bad in ("2027-13", "2027-3", "march"):
        with pytest.raises(argparse.ArgumentTypeError):
            parse_month(bad)
