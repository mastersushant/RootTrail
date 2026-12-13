"""`roottrail-worker job assist-waiver-expiry [--clock-offset +1d1h]`: run the expiry task once.

The same `AssistWaiverExpiryTask` the worker runs every 5 minutes (T150b, FR-045): expired
`ACTIVE` waivers become `EXPIRED` (the service reverts to `SHADOW` unless the gate is met or another
waiver is active) and half-approved waivers past the pending timeout become `CANCELLED`.
`--clock-offset` shifts the task's clock and is accepted only with `ROOTTRAIL_PROFILE` local or
test (`worker_main.run_job`, quickstart V22).

`build_assist_waiver_expiry` gives the worker (every `ASSIST_WAIVER_EXPIRY_INTERVAL`) and this job
the same task: the gate, the posting-mode service (its `revert_to_shadow`) and the waiver limits
are built like the API's (`roottrail_app.api.services`), with one clock for all of them, so a
`--clock-offset` run evaluates expiry, timeouts and the gate's look-back at the same shifted time.
It lives here, not in `roottrail_app.wiring`, because `wiring` reaches `jobs` through `db`.
"""

import argparse
import asyncio
import sys
from datetime import timedelta
from typing import Final

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from roottrail_app.api.services import build_posting_modes, waiver_limits
from roottrail_app.config import Settings
from roottrail_app.jobs.base import Job, parse_clock_offset
from roottrail_domain.clock import Clock, OffsetClock, SystemClock
from roottrail_investigation.catalog.assist_gate_waiver_service import StoredAssistGateWaivers
from roottrail_investigation.catalog.assist_waiver_expiry_task import (
    EXPIRY_INTERVAL_MINUTES,
    AssistWaiverExpiryTask,
    ExpiryReport,
)
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import AuditEventStore, ContentScrubber

__all__ = [
    "ASSIST_WAIVER_EXPIRY_INTERVAL",
    "ASSIST_WAIVER_EXPIRY_JOB",
    "ASSIST_WAIVER_EXPIRY_TASK_NAME",
    "build_assist_waiver_expiry",
    "expire_waivers",
]

ASSIST_WAIVER_EXPIRY_INTERVAL: Final = timedelta(minutes=EXPIRY_INTERVAL_MINUTES)
ASSIST_WAIVER_EXPIRY_TASK_NAME: Final = "assist-waiver-expiry"


def build_assist_waiver_expiry(
    settings: Settings,
    engine: AsyncEngine,
    scrubber: ContentScrubber,
    clock: Clock | None = None,
) -> AssistWaiverExpiryTask:
    clock = clock if clock is not None else SystemClock()
    sessions = async_sessionmaker[AsyncSession](engine, expire_on_commit=False)
    limits = waiver_limits(settings)
    posting_modes = build_posting_modes(
        settings,
        engine,
        sessions,
        scrubber,
        clock=clock,
        waivers=StoredAssistGateWaivers(sessions, limits),
    )
    return AssistWaiverExpiryTask(
        sessions, AuditEventStore(scrubber), clock, posting_modes.gate, posting_modes, limits
    )


async def expire_waivers(settings: Settings, offset: timedelta | None) -> ExpiryReport:
    engine = create_async_engine(settings.db.require_url())
    try:
        clock: Clock = OffsetClock(offset) if offset is not None else SystemClock()
        redactor = PipelineRedactor(
            HmacPseudonymiser(settings.redaction.load_hmac_key().get_secret_value())
        )
        return await build_assist_waiver_expiry(settings, engine, redactor, clock).run()
    finally:
        await engine.dispose()


def _configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--clock-offset",
        type=parse_clock_offset,
        help="shift the task's clock, e.g. +1d1h (ROOTTRAIL_PROFILE local or test only)",
    )


def _run(settings: Settings, args: argparse.Namespace) -> int:
    offset: timedelta | None = args.clock_offset
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    report = asyncio.run(expire_waivers(settings, offset), loop_factory=loop_factory)
    print(  # noqa: T201 - CLI output
        "roottrail-worker job assist-waiver-expiry: "
        f"{len(report.expired)} expired, {len(report.cancelled)} cancelled"
    )
    return 0


ASSIST_WAIVER_EXPIRY_JOB = Job(
    name="assist-waiver-expiry",
    help="expire and cancel assist-gate waivers that are due, once, and exit",
    run=_run,
    configure=_configure,
    dev_only_options=("clock_offset",),
)
