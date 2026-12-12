"""`roottrail-worker job kpi-snapshot [--month YYYY-MM]`: write monthly KPI snapshots and exit.

Without `--month`, every mature month that has no snapshot yet is written (the same as the
worker's hourly check, `KpiSnapshotJob.run_due`). With `--month`, that month is written if it has
none; an existing snapshot is never overwritten (rows are kept past retention, R16, R20).
"""

import argparse
import asyncio
import re
import sys
from datetime import date

from sqlalchemy.ext.asyncio import create_async_engine

from roottrail_app.config import Settings
from roottrail_app.jobs.base import Job
from roottrail_domain.clock import SystemClock
from roottrail_knowledge.kpi import KpiQueries, KpiSnapshotJob, StormDefinition

__all__ = ["KPI_SNAPSHOT_JOB", "parse_month"]

_MONTH = re.compile(r"^(\d{4})-(\d{2})$")


def parse_month(value: str) -> date:
    match = _MONTH.match(value)
    if match is None or not 1 <= int(match[2]) <= 12:
        msg = f"expected YYYY-MM, got {value!r}"
        raise argparse.ArgumentTypeError(msg)
    return date(int(match[1]), int(match[2]), 1)


async def snapshot(settings: Settings, month: date | None) -> list[date]:
    engine = create_async_engine(settings.db.require_url())
    try:
        storm = settings.kpi.storm
        queries = KpiQueries(
            engine, StormDefinition(window=storm.window, min_notifications=storm.min_notifications)
        )
        job = KpiSnapshotJob(engine, queries, SystemClock())  # wiring imports jobs: no cycle
        if month is None:
            return await job.run_due()
        return [month] if await job.snapshot_month(month) else []
    finally:
        await engine.dispose()


def _configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--month", type=parse_month, help="the month to snapshot (YYYY-MM); default: all due"
    )


def _run(settings: Settings, args: argparse.Namespace) -> int:
    month: date | None = args.month
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    written = asyncio.run(snapshot(settings, month), loop_factory=loop_factory)
    if written:
        months = ", ".join(m.strftime("%Y-%m") for m in written)
        print(f"roottrail-worker job kpi-snapshot: wrote {months}")  # noqa: T201 - CLI output
    else:
        print("roottrail-worker job kpi-snapshot: nothing to write")  # noqa: T201 - CLI output
    return 0


KPI_SNAPSHOT_JOB = Job(
    name="kpi-snapshot",
    help="write the monthly KPI snapshots that are due (or --month YYYY-MM) and exit",
    run=_run,
    configure=_configure,
)
