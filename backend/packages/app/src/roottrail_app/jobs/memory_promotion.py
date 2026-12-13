"""`roottrail-worker job memory-promotion [--clock-offset +7h]`: memory-promotion bookkeeping, once.

The same `MemoryPromotionService.reconcile` the worker runs every `MEMORY_PROMOTION_INTERVAL`
(T175b, FR-042, R22): an `EVALUATING` batch whose candidate run has finished is decided from the
stored run (a `FAILED` run promotes nothing), and one without a finished run after
`roottrail.memory.promotion.evaluation-timeout` (the `roottrail-memory-promotion` CronJob died) is
failed: its entries move to the open batch. The replay itself runs only in the `roottrail-eval`
CronJob (benchmark code stays out of the runtime image). `--clock-offset` is accepted only with
`ROOTTRAIL_PROFILE` local or test.
"""

import argparse
import asyncio
import sys
from datetime import timedelta
from typing import Final

from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from roottrail_app.config import Settings
from roottrail_app.jobs.base import Job, parse_clock_offset
from roottrail_domain.clock import Clock, OffsetClock, SystemClock
from roottrail_knowledge.benchmark.memory_promotion_service import (
    MemoryPromotionService,
    PromotionOutcome,
)
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

__all__ = [
    "MEMORY_PROMOTION_INTERVAL",
    "MEMORY_PROMOTION_JOB",
    "MEMORY_PROMOTION_TASK_NAME",
    "build_memory_promotion_bookkeeping",
]

MEMORY_PROMOTION_INTERVAL: Final = timedelta(minutes=5)
MEMORY_PROMOTION_TASK_NAME: Final = "memory-promotion-bookkeeping"


def build_memory_promotion_bookkeeping(
    settings: Settings, engine: AsyncEngine, redactor: PipelineRedactor, clock: Clock | None = None
) -> MemoryPromotionService:
    promotion = settings.memory.promotion
    return MemoryPromotionService(
        engine,
        clock if clock is not None else SystemClock(),
        redactor,
        tolerance=promotion.tolerance,
        evaluation_timeout=promotion.evaluation_timeout,
    )


async def _reconcile(settings: Settings, offset: timedelta | None) -> list[PromotionOutcome]:
    engine = create_async_engine(settings.db.require_url())
    try:
        redactor = PipelineRedactor(
            HmacPseudonymiser(settings.redaction.load_hmac_key().get_secret_value())
        )
        clock: Clock = OffsetClock(offset) if offset is not None else SystemClock()
        return await build_memory_promotion_bookkeeping(
            settings, engine, redactor, clock
        ).reconcile()
    finally:
        await engine.dispose()


def _configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--clock-offset",
        type=parse_clock_offset,
        help="shift the task's clock, e.g. +7h (ROOTTRAIL_PROFILE local or test only)",
    )


def _run(settings: Settings, args: argparse.Namespace) -> int:
    offset: timedelta | None = args.clock_offset
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    outcomes = asyncio.run(_reconcile(settings, offset), loop_factory=loop_factory)
    summary = ", ".join(f"{o.batch_id}: {o.decision.value}" for o in outcomes) or "nothing to do"
    print(f"roottrail-worker job memory-promotion: {summary}")  # noqa: T201 - CLI output
    return 0


MEMORY_PROMOTION_JOB = Job(
    name="memory-promotion",
    help="settle EVALUATING memory promotion batches (decide finished runs, fail stale ones) once",
    run=_run,
    configure=_configure,
    dev_only_options=("clock_offset",),
)
