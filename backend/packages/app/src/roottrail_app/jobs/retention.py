"""The retention task (T179; FR-026, FR-035, SC-011, R16) and `roottrail-worker job retention`.

Runs daily inside `roottrail-worker` (`retention_tasks`, no Kubernetes CronJob) and once from
`roottrail-worker job retention [--clock-offset +366d]` for operators, tests and after a
point-in-time restore (plan P5, docs/runbooks/restore.md). `--clock-offset` is accepted only with
`ROOTTRAIL_PROFILE` local or test (`worker_main.run_job`). One run, as `roottrail_retention` on its
own small pool (`ROOTTRAIL__DB__RETENTION_URL`, a separate Secret), serialised across replicas by a
session advisory lock:

1. KPI snapshots of every due month are written first (as `roottrail_app`), so monthly KPIs
   survive the purge (R16, R20); if that fails nothing is purged.
2. Investigations that ended (`COMPLETED`, `HALTED`, `FAILED`) more than 365 days ago become
   tombstones (data-model.md `Investigation.purged_at`): `status=PURGED`, `purged_at` set; ids,
   service, timestamps, outcome, verification status and the KPI fields (`usage`,
   `acknowledged_at`/`ack_source`, `human_action_at`/`human_action_source`) are kept; content and
   identities (`limitations`, `budget_snapshot`, `resolver`, `resolver_chat_user_id`,
   `acknowledged_by`, `human_action_by`, `otel_trace_id`, the lease) are cleared. In the same
   transaction their `similar_incident_link`, `delivery_attempt`, `hypothesis_citation`,
   `hypothesis`, `rca_report`, `grade` and `alert` rows are deleted, and their
   `GRADED_INVESTIGATION` benchmark cases lose the `evidence_fixture` copied from the purged
   evidence and become `LABEL_ONLY` (FR-026, T175a). Batches of `TOMBSTONE_BATCH`.
3. Alerts last seen more than 365 days ago with no investigation, or whose investigation is a
   tombstone or `NOT_INVESTIGATED`, are deleted; callback nonces one day after `expires_at`;
   completed worker calls older than `roottrail.worker-call.retention-hours` (T052a).
4. `TraceRetentionPurger` drops the `trace_step`/`evidence_item` partitions older than 365 days and
   the `audit_event` partitions older than `roottrail.retention.audit-days`, with the
   `RETENTION_PURGE` anchor (R21 rule 4: no trace or audit SQL here).
5. The partition maintainer creates the future partitions (`jobs/partition_maintainer.py`).

Every purge is recorded as a `RETENTION_PURGE` audit event (table, cutoff, row count), written
in the purge's own transaction. Memory entries, KPI snapshots, benchmark cases and audit events
(until audit-days) are kept.
"""

import argparse
import asyncio
import logging
import sys
import uuid
from collections import Counter
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any, Final, NamedTuple, cast

from sqlalchemy import CursorResult, Result, text
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)

from roottrail_app.config import Settings
from roottrail_app.config.safety_config_validator import SafetyConfigError, SafetyConfigValidator
from roottrail_app.jobs.base import Job, parse_clock_offset
from roottrail_app.jobs.partition_maintainer import (
    PARTITION_MAINTAINER_INTERVAL,
    PARTITION_MAINTAINER_TASK_NAME,
    PartitionMaintainer,
)
from roottrail_app.workercall.retention import purge_completed_worker_calls
from roottrail_domain.clock import Clock, OffsetClock, SystemClock
from roottrail_knowledge.kpi import KpiQueries, KpiSnapshotJob, StormDefinition
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import (
    ContentScrubber,
    PartitionPurge,
    TraceRetentionPurger,
)
from roottrail_safety.trace.trace_retention_purger import CONTENT_RETENTION

__all__ = [
    "CALLBACK_NONCE_GRACE",
    "RETENTION_INTERVAL",
    "RETENTION_JOB",
    "RETENTION_LOCK_KEY",
    "RETENTION_POOL_SIZE",
    "RETENTION_TASK_NAME",
    "TOMBSTONE_BATCH",
    "RetentionReport",
    "RetentionTask",
    "RetentionTick",
    "create_retention_engine",
    "retention_tasks",
    "run_retention",
]

RETENTION_TASK_NAME: Final = "retention"
RETENTION_INTERVAL: Final = timedelta(days=1)
RETENTION_POOL_SIZE: Final = 2
"""The retention pool: the advisory-lock connection plus one working session."""
RETENTION_LOCK_KEY: Final = 0x524F_4F54_5245_544E  # "ROOTRETN"
CALLBACK_NONCE_GRACE: Final = timedelta(days=1)
TOMBSTONE_BATCH: Final = 200

_log = logging.getLogger(__name__)

_TRY_LOCK = text("SELECT pg_try_advisory_lock(:key)")
_UNLOCK = text("SELECT pg_advisory_unlock(:key)")
_DUE = text(
    "SELECT id FROM roottrail.investigation "
    "WHERE status IN ('COMPLETED', 'HALTED', 'FAILED') AND purged_at IS NULL "
    "AND coalesce(completed_at, created_at) < :cutoff "
    "ORDER BY coalesce(completed_at, created_at), id LIMIT :limit FOR UPDATE SKIP LOCKED"
)
# Children before parents (foreign keys): links and deliveries reference rca_report, citations
# reference hypothesis.
_CONTENT_PURGES: Final[tuple[tuple[str, Any], ...]] = (
    (
        "similar_incident_link",
        text("DELETE FROM roottrail.similar_incident_link WHERE investigation_id = ANY(:ids)"),
    ),
    (
        "delivery_attempt",
        text("DELETE FROM roottrail.delivery_attempt WHERE investigation_id = ANY(:ids)"),
    ),
    (
        "hypothesis_citation",
        text(
            "DELETE FROM roottrail.hypothesis_citation c USING roottrail.hypothesis h "
            "WHERE c.hypothesis_id = h.id AND h.investigation_id = ANY(:ids)"
        ),
    ),
    ("hypothesis", text("DELETE FROM roottrail.hypothesis WHERE investigation_id = ANY(:ids)")),
    ("rca_report", text("DELETE FROM roottrail.rca_report WHERE investigation_id = ANY(:ids)")),
    ("grade", text("DELETE FROM roottrail.grade WHERE investigation_id = ANY(:ids)")),
    ("alert", text("DELETE FROM roottrail.alert WHERE investigation_id = ANY(:ids)")),
    (
        "benchmark_case",
        text(
            "UPDATE roottrail.benchmark_case SET evidence_fixture = NULL, "
            "replayability = 'LABEL_ONLY', updated_at = :now "
            "WHERE origin = 'GRADED_INVESTIGATION' AND investigation_id = ANY(:ids) "
            "AND (evidence_fixture IS NOT NULL OR replayability <> 'LABEL_ONLY')"
        ),
    ),
    (
        "investigation",
        text(
            "UPDATE roottrail.investigation SET status = 'PURGED', purged_at = :now, "
            "limitations = '[]'::jsonb, budget_snapshot = NULL, resolver = NULL, "
            "resolver_chat_user_id = NULL, acknowledged_by = NULL, human_action_by = NULL, "
            "otel_trace_id = NULL, lease_owner = NULL, lease_expires_at = NULL "
            "WHERE id = ANY(:ids)"
        ),
    ),
)
_ORPHAN_ALERTS = text(
    "DELETE FROM roottrail.alert a WHERE a.last_seen_at < :cutoff AND ("
    "a.investigation_id IS NULL OR EXISTS (SELECT 1 FROM roottrail.investigation i "
    "WHERE i.id = a.investigation_id AND i.status IN ('PURGED', 'NOT_INVESTIGATED')))"
)
_EXPIRED_NONCES = text("DELETE FROM roottrail.callback_nonce WHERE expires_at < :cutoff")


@dataclass(slots=True)
class RetentionReport:
    """What one run did; `skipped` when another replica held the retention lock."""

    skipped: bool = False
    kpi_months: list[date] = field(default_factory=list[date])
    tombstoned: int = 0
    rows: Counter[str] = field(default_factory=Counter[str])
    partitions: list[PartitionPurge] = field(default_factory=list[PartitionPurge])
    created_partitions: dict[str, int] = field(default_factory=dict[str, int])

    def summary(self) -> str:
        if self.skipped:
            return "skipped: another replica is running the retention task"
        rows = ", ".join(f"{table} {count}" for table, count in sorted(self.rows.items()))
        dropped = ", ".join(
            f"{purge.table} {len(purge.partitions)} ({purge.row_count} rows)"
            for purge in self.partitions
        )
        return (
            f"{self.tombstoned} tombstoned; rows: {rows or 'none'}; "
            f"partitions dropped: {dropped or 'none'}; "
            f"kpi snapshots: {len(self.kpi_months)}"
        )


class RetentionTick(NamedTuple):
    """A periodic task for the worker's scheduler (`jobs` does not import `worker`)."""

    name: str
    interval: timedelta
    run: Callable[[], Awaitable[None]]


def _affected(result: Result[Any]) -> int:
    """Rows changed by a DML statement (``session.execute`` types it as a plain ``Result``)."""
    return cast("CursorResult[Any]", result).rowcount


class RetentionTask:
    """One retention run (see the module docstring)."""

    def __init__(
        self,
        *,
        app_engine: AsyncEngine,
        retention_engine: AsyncEngine,
        purger: TraceRetentionPurger,
        kpi_snapshots: KpiSnapshotJob,
        clock: Clock,
        worker_call_retention: timedelta,
        batch_size: int = TOMBSTONE_BATCH,
    ) -> None:
        self._app = app_engine
        self._retention = retention_engine
        self._sessions = async_sessionmaker[AsyncSession](retention_engine, expire_on_commit=False)
        self._purger = purger
        self._kpi = kpi_snapshots
        self._clock = clock
        self._worker_call_retention = worker_call_retention
        self._batch = batch_size

    async def run(self) -> RetentionReport:
        async with self._retention.connect() as lock:
            acquired = bool((await lock.execute(_TRY_LOCK, {"key": RETENTION_LOCK_KEY})).scalar())
            await lock.commit()  # the session-level lock outlives the transaction
            if not acquired:
                return RetentionReport(skipped=True)
            try:
                return await self._run()
            finally:
                await lock.execute(_UNLOCK, {"key": RETENTION_LOCK_KEY})
                await lock.commit()

    async def _run(self) -> RetentionReport:
        now = self._clock.now()
        cutoff = now - CONTENT_RETENTION
        report = RetentionReport()
        report.kpi_months = await self._kpi.run_due()  # before anything is purged (R16)
        while True:
            ids = await self._tombstone_batch(now, cutoff, report.rows)
            report.tombstoned += len(ids)
            if len(ids) < self._batch:
                break
        await self._purge_rows(report.rows, "alert", _ORPHAN_ALERTS, {"cutoff": cutoff}, cutoff)
        nonce_cutoff = now - CALLBACK_NONCE_GRACE
        await self._purge_rows(
            report.rows, "callback_nonce", _EXPIRED_NONCES, {"cutoff": nonce_cutoff}, nonce_cutoff
        )
        worker_calls = await purge_completed_worker_calls(
            self._app, now=now, retention=self._worker_call_retention
        )
        if worker_calls:
            report.rows["worker_call"] += worker_calls
            async with self._sessions() as session, session.begin():
                await self._purger.record_row_purge(
                    session,
                    "worker_call",
                    cutoff=now - self._worker_call_retention,
                    row_count=worker_calls,
                )
        report.partitions = await self._purger.purge_content(now)
        audit = await self._purger.purge_audit(now)
        if audit is not None:
            report.partitions.append(audit)
        _log.info(
            "retention purge done",
            extra={
                "tombstoned": report.tombstoned,
                "rows_purged": sum(report.rows.values()),
                "partitions_dropped": sum(len(purge.partitions) for purge in report.partitions),
                "kpi_months": len(report.kpi_months),
            },
        )
        return report

    async def _tombstone_batch(
        self, now: datetime, cutoff: datetime, rows: Counter[str]
    ) -> Sequence[uuid.UUID]:
        async with self._sessions() as session, session.begin():
            ids = list(
                (await session.execute(_DUE, {"cutoff": cutoff, "limit": self._batch}))
                .scalars()
                .all()
            )
            if not ids:
                return ids
            for table, statement in _CONTENT_PURGES:
                count = _affected(await session.execute(statement, {"ids": ids, "now": now}))
                if count:
                    rows[table] += count
                    await self._purger.record_row_purge(
                        session, table, cutoff=cutoff, row_count=count
                    )
            return ids

    async def _purge_rows(
        self,
        rows: Counter[str],
        table: str,
        statement: Any,
        params: dict[str, Any],
        cutoff: datetime,
    ) -> None:
        async with self._sessions() as session, session.begin():
            count = _affected(await session.execute(statement, params))
            if count:
                rows[table] += count
                await self._purger.record_row_purge(session, table, cutoff=cutoff, row_count=count)


def create_retention_engine(settings: Settings) -> AsyncEngine:
    """The retention task's own small pool as `roottrail_retention` (never shared)."""
    url = settings.db.retention_url
    if url is None:
        msg = "ROOTTRAIL__DB__RETENTION_URL is not set"
        raise ValueError(msg)
    return create_async_engine(
        url.get_secret_value(),
        pool_size=RETENTION_POOL_SIZE,
        max_overflow=0,
        pool_timeout=settings.db.pool_timeout_s,
        pool_pre_ping=True,
    )


def _purger(
    settings: Settings, retention_engine: AsyncEngine, scrubber: ContentScrubber
) -> TraceRetentionPurger:
    return TraceRetentionPurger(
        async_sessionmaker[AsyncSession](retention_engine, expire_on_commit=False),
        scrubber,
        audit_retention=timedelta(days=settings.retention.audit_days),
    )


async def run_retention(
    settings: Settings, app_engine: AsyncEngine, scrubber: ContentScrubber, clock: Clock
) -> RetentionReport:
    """One retention run followed by partition maintenance, on a fresh retention pool."""
    retention_engine = create_retention_engine(settings)
    try:
        purger = _purger(settings, retention_engine, scrubber)
        storm = settings.kpi.storm
        kpi = KpiSnapshotJob(
            app_engine,
            KpiQueries(
                app_engine,
                StormDefinition(window=storm.window, min_notifications=storm.min_notifications),
            ),
            clock,
        )
        report = await RetentionTask(
            app_engine=app_engine,
            retention_engine=retention_engine,
            purger=purger,
            kpi_snapshots=kpi,
            clock=clock,
            worker_call_retention=timedelta(hours=settings.worker_call.retention_hours),
        ).run()
        if not report.skipped:
            report.created_partitions = await PartitionMaintainer(purger, clock).run()
        return report
    finally:
        await retention_engine.dispose()


async def _maintain_partitions(
    settings: Settings, scrubber: ContentScrubber, clock: Clock
) -> dict[str, int]:
    retention_engine = create_retention_engine(settings)
    try:
        return await PartitionMaintainer(_purger(settings, retention_engine, scrubber), clock).run()
    finally:
        await retention_engine.dispose()


def retention_tasks(
    settings: Settings, app_engine: AsyncEngine, scrubber: ContentScrubber
) -> tuple["RetentionTick", ...]:
    """The worker's daily retention and partition-maintenance ticks (`worker.runtime` schedules
    them as `ScheduledTask`s; the first run is at start-up).

    A failure is logged and retried the next day; it never stops the worker. Without
    `ROOTTRAIL__DB__RETENTION_URL` (local runs without the Secret) there is no task.
    """
    if settings.db.retention_url is None:
        _log.warning("ROOTTRAIL__DB__RETENTION_URL is not set: no retention task in this worker")
        return ()
    clock = SystemClock()

    async def purge() -> None:
        try:
            await run_retention(settings, app_engine, scrubber, clock)
        except Exception:  # noqa: BLE001 - the scheduler would stop the worker
            _log.exception("retention purge failed; retrying at the next run")

    async def maintain() -> None:
        try:
            await _maintain_partitions(settings, scrubber, clock)
        except Exception:  # noqa: BLE001 - the scheduler would stop the worker
            _log.exception("partition maintenance failed; retrying at the next run")

    return (
        RetentionTick(RETENTION_TASK_NAME, RETENTION_INTERVAL, purge),
        RetentionTick(PARTITION_MAINTAINER_TASK_NAME, PARTITION_MAINTAINER_INTERVAL, maintain),
    )


async def _run_once(settings: Settings, offset: timedelta | None) -> RetentionReport:
    app_engine = create_async_engine(settings.db.require_url())
    try:
        clock: Clock = OffsetClock(offset) if offset is not None else SystemClock()
        redactor = PipelineRedactor(
            HmacPseudonymiser(settings.redaction.load_hmac_key().get_secret_value())
        )
        return await run_retention(settings, app_engine, redactor, clock)
    finally:
        await app_engine.dispose()


def _configure(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "--clock-offset",
        type=parse_clock_offset,
        help="shift the task's clock, e.g. +366d (ROOTTRAIL_PROFILE local or test only)",
    )


def _run(settings: Settings, args: argparse.Namespace) -> int:
    try:
        SafetyConfigValidator(settings).validate()  # e.g. audit-days below 365 (FR-035)
    except SafetyConfigError as error:
        print(f"roottrail-worker job retention: {error}", file=sys.stderr)  # noqa: T201 - CLI
        return 1
    offset: timedelta | None = args.clock_offset
    loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
    report = asyncio.run(_run_once(settings, offset), loop_factory=loop_factory)
    print(f"roottrail-worker job retention: {report.summary()}")  # noqa: T201 - CLI output
    return 0


RETENTION_JOB = Job(
    name="retention",
    help="run the retention purge and partition maintenance once and exit (also after a restore)",
    run=_run,
    configure=_configure,
    dev_only_options=("clock_offset",),
)
