"""The long-running `roottrail-worker` process: scheduler, worker-call executor, health/metrics.

Built from settings at start-up; the process refuses to start unless the schema is at the packaged
head (T025). It serves `/health/live` (the scheduler loop ticked within
`roottrail.observability.scheduler-liveness`, 30 s), `/health/ready` (`db`, `schema`; the
kill-switch state joins with T039; `vllm` and `mattermost` are reported as details once those
clients exist) and `/metrics` on the internal listener (port 9464, T051).

The worker-call executor (T052a) claims `/mcp` tool calls in its own slots; the `MCP_TOOL_CALL`
handler (the MCP tool executor over the decorated `ConnectorRegistry`, T181a with T052 wiring) is
registered with the investigation path (`build_mcp_tool_executor`); a worker without it claims no
kind, and such calls time out.

Investigations (T094): the investigation path is built by
`roottrail_app.wiring.investigation_wiring`; the queue loop (`InvestigationWorker`, woken by the
intake's `NOTIFY` on `INVESTIGATION_QUEUED_CHANNEL`) runs `InvestigationRuntime.run_claimed`, the
kill-switch listener keeps the switch state current (the worker claims nothing until its first
read; readiness check `kill_switch`), and the scheduler ticks `DeliveryService.retry_due`. Without
`roottrail.models` or Mattermost settings (outside the pilot profile) the worker runs without the
investigation path.
"""

import asyncio
import logging
import os
import socket
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from opentelemetry.instrumentation.sqlalchemy import (  # pyright: ignore[reportMissingTypeStubs]
    SQLAlchemyInstrumentor,
)
from prometheus_client import CollectorRegistry
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from roottrail_app.config import Settings
from roottrail_app.config.safety_config_validator import SafetyConfigValidator
from roottrail_app.db.schema_check import SchemaCheck
from roottrail_app.db.urls import libpq_conninfo
from roottrail_app.jobs.assist_waiver_expiry import (
    ASSIST_WAIVER_EXPIRY_INTERVAL,
    ASSIST_WAIVER_EXPIRY_TASK_NAME,
    build_assist_waiver_expiry,
)
from roottrail_app.jobs.memory_promotion import (
    MEMORY_PROMOTION_INTERVAL,
    MEMORY_PROMOTION_TASK_NAME,
    build_memory_promotion_bookkeeping,
)
from roottrail_app.jobs.retention import retention_tasks
from roottrail_app.mcp.tool_executor import build_mcp_tool_executor
from roottrail_app.observability.health import CheckKind, HealthRegistry, database_check
from roottrail_app.observability.telemetry import Telemetry
from roottrail_app.observability.worker_http import serve_worker_http
from roottrail_app.wiring.investigation_wiring import (
    DELIVERY_RETRY_INTERVAL,
    InvestigationRuntime,
    build_investigation_runtime,
    investigations_configured,
)
from roottrail_app.wiring.kpi_wiring import KPI_SNAPSHOT_INTERVAL, build_kpi_snapshot_job
from roottrail_app.wiring.memory_wiring import (
    MEMORY_EMBEDDING_INTERVAL,
    MEMORY_EMBEDDING_TASK_NAME,
)
from roottrail_app.wiring.silence_wiring import AckTrackerRuntime, build_ack_tracker
from roottrail_app.worker.import_runner import (
    IMPORT_RUNNER_INTERVAL,
    IMPORT_RUNNER_TASK_NAME,
    build_import_runner,
    import_embedder,
)
from roottrail_app.worker.investigation_runner import (
    INVESTIGATION_QUEUED_CHANNEL,
    build_investigation_worker,
)
from roottrail_app.worker.scheduler import (
    SCHEDULED_TASKS,
    ScheduledTask,
    SchedulerHeartbeat,
    run_scheduler,
)
from roottrail_app.workercall.executor import WorkerCallExecutor, WorkerCallHandler
from roottrail_app.workercall.listener import NotificationListener
from roottrail_app.workercall.sanitizer import RedactingResultSanitizer
from roottrail_app.workercall.tables import WORKER_CALL_CHANNEL, WORKER_CALL_DONE_CHANNEL
from roottrail_domain.clock import SystemClock
from roottrail_domain.model import WorkerCallKind
from roottrail_investigation.catalog.assist_waiver_expiry_task import AssistWaiverExpiryTask
from roottrail_investigation.correlation import (
    RCA_AMENDMENT_INTERVAL,
    RCA_AMENDMENT_TASK_NAME,
    RcaAmender,
    SqlAmendmentStore,
)
from roottrail_investigation.queue import InvestigationWorker
from roottrail_knowledge.memory import MEMORY_ENTRY_CHANNEL
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

_log = logging.getLogger(__name__)

InvestigationFactory = Callable[[Settings, AsyncEngine], InvestigationRuntime]
"""Builds the investigation path (tests inject one with fixture connectors and fakes)."""


def default_investigation_factory(
    settings: Settings, engine: AsyncEngine
) -> InvestigationRuntime | None:
    if not investigations_configured(settings):
        _log.warning(
            "investigations disabled: roottrail.models and roottrail.mattermost are not configured"
        )
        return None
    return build_investigation_runtime(settings, engine)


def replica_id() -> str:
    """This process's lease owner id: host name (the pod name) and pid."""
    return f"{socket.gethostname()}:{os.getpid()}"


@dataclass(slots=True)
class WorkerRuntime:
    settings: Settings
    engine: AsyncEngine
    schema: SchemaCheck
    health: HealthRegistry
    heartbeat: SchedulerHeartbeat
    listener: NotificationListener
    executor: WorkerCallExecutor
    telemetry: Telemetry | None
    investigations: InvestigationRuntime | None = None
    investigation_worker: InvestigationWorker | None = None
    ack_tracker: AckTrackerRuntime | None = None
    """The silences poll (T143); `None` without `roottrail.ack-tracking.sources`."""
    assist_waiver_expiry: AssistWaiverExpiryTask | None = None
    """Assist-gate waiver expiry and pending timeout, every 5 minutes (T150b)."""
    redactor: PipelineRedactor | None = None
    """The worker's redactor (audit scrubbing of the memory-promotion bookkeeping, T175b)."""

    @classmethod
    def build(
        cls,
        settings: Settings,
        *,
        telemetry: Telemetry | None = None,
        handlers: Mapping[WorkerCallKind, WorkerCallHandler] | None = None,
        investigation_factory: InvestigationFactory | None = None,
    ) -> "WorkerRuntime":
        SafetyConfigValidator(
            settings
        ).validate()  # T119: refuse to start on an unsafe configuration
        db_url = settings.db.require_url()
        engine = create_async_engine(
            db_url,
            pool_size=settings.db.pool_size,
            pool_timeout=settings.db.pool_timeout_s,
            pool_pre_ping=True,
        )
        if telemetry is not None:
            SQLAlchemyInstrumentor().instrument(
                engine=engine.sync_engine,
                tracer_provider=telemetry.tracer_provider,
                meter_provider=telemetry.meter_provider,
                enable_commenter=False,
            )
        schema = SchemaCheck(engine)
        heartbeat = SchedulerHeartbeat()
        liveness_limit = settings.observability.scheduler_liveness

        async def scheduler_ticked() -> bool:
            return heartbeat.ticked_within(liveness_limit)

        health = HealthRegistry()
        health.add("scheduler", CheckKind.LIVENESS, scheduler_ticked)
        health.add("db", CheckKind.READINESS, database_check(engine))
        health.add("schema", CheckKind.READINESS, schema.at_head)
        listener = NotificationListener(
            libpq_conninfo(db_url),
            [
                WORKER_CALL_CHANNEL,
                WORKER_CALL_DONE_CHANNEL,
                INVESTIGATION_QUEUED_CHANNEL,
                MEMORY_ENTRY_CHANNEL,
            ],
        )
        redactor = PipelineRedactor(
            HmacPseudonymiser(settings.redaction.load_hmac_key().get_secret_value())
        )
        investigations = (
            investigation_factory(settings, engine)
            if investigation_factory is not None
            else default_investigation_factory(settings, engine)
        )
        if handlers is None and investigations is not None:
            # T181a: `/mcp` tool calls run through the investigation path's decorated connectors.
            handlers = {
                WorkerCallKind.MCP_TOOL_CALL: build_mcp_tool_executor(
                    settings, engine, investigations
                )
            }
        executor = WorkerCallExecutor(
            engine,
            settings.worker_call,
            handlers or {},
            RedactingResultSanitizer(redactor),
            replica_id=replica_id(),
            listener=listener,
        )
        investigation_worker = None
        if investigations is not None:
            state = investigations.kill_switch_state

            async def kill_switch_confirmed() -> bool:
                return state.confirmed

            health.add("kill_switch", CheckKind.READINESS, kill_switch_confirmed)
            investigation_worker = build_investigation_worker(
                engine,
                investigations.run_claimed,
                owner=replica_id(),
                settings=settings.investigation,
                kill_switch=investigations.kill_switch,
                listener=listener,
            )
            memory_embedding = investigations.memory_embedding
            if memory_embedding is not None:  # T141: a new memory entry wakes the task
                listener.add_handler(
                    MEMORY_ENTRY_CHANNEL, lambda _payload: memory_embedding.wake.set()
                )
        return cls(
            settings=settings,
            engine=engine,
            schema=schema,
            health=health,
            heartbeat=heartbeat,
            listener=listener,
            executor=executor,
            telemetry=telemetry,
            investigations=investigations,
            investigation_worker=investigation_worker,
            ack_tracker=build_ack_tracker(settings, engine, redactor),
            assist_waiver_expiry=build_assist_waiver_expiry(settings, engine, redactor),
            redactor=redactor,
        )

    def scheduled_tasks(self) -> tuple[ScheduledTask, ...]:
        tasks = list(SCHEDULED_TASKS)
        kpi_snapshots = build_kpi_snapshot_job(self.settings, self.engine)
        tasks.append(
            ScheduledTask("kpi-snapshot", KPI_SNAPSHOT_INTERVAL, kpi_snapshots.run_scheduled)
        )
        if self.investigations is not None:
            tasks.append(
                ScheduledTask(
                    "delivery-retry", DELIVERY_RETRY_INTERVAL, self.investigations.retry_deliveries
                )
            )
            # T160: late-member and auto-resolve amendments (thread replies, RcaReport.version).
            amender = RcaAmender(
                SqlAmendmentStore(self.engine), self.investigations.delivery, SystemClock()
            )
            tasks.append(
                ScheduledTask(RCA_AMENDMENT_TASK_NAME, RCA_AMENDMENT_INTERVAL, amender.tick)
            )
            memory_embedding = self.investigations.memory_embedding
            if memory_embedding is not None:
                tasks.append(
                    ScheduledTask(
                        MEMORY_EMBEDDING_TASK_NAME,
                        MEMORY_EMBEDDING_INTERVAL,
                        memory_embedding.tick,
                        wake=memory_embedding.wake,
                    )
                )
            # T172: queued historical-import runs (kill switch of the investigation path).
            if self.redactor is not None:
                runner = build_import_runner(
                    self.engine,
                    SystemClock(),
                    redactor=self.redactor,
                    embedder=import_embedder(self.settings),
                    kill_switch=self.investigations.kill_switch,
                    owner=replica_id(),
                )
                tasks.append(
                    ScheduledTask(IMPORT_RUNNER_TASK_NAME, IMPORT_RUNNER_INTERVAL, runner.tick)
                )
        if self.investigations is not None and self.investigations.grade_reminders is not None:
            reminders = self.investigations.grade_reminders
            interval = self.settings.grade_reminders.interval
            tasks.append(ScheduledTask("grade-reminders", interval, reminders.tick))
        if self.ack_tracker is not None:
            interval = self.settings.ack_tracking.interval
            tasks.append(ScheduledTask("ack-tracker", interval, self.ack_tracker.tick))
        if self.assist_waiver_expiry is not None:
            tasks.append(
                ScheduledTask(
                    ASSIST_WAIVER_EXPIRY_TASK_NAME,
                    ASSIST_WAIVER_EXPIRY_INTERVAL,
                    self.assist_waiver_expiry.tick,
                )
            )
        # T175b: settle EVALUATING memory promotion batches (decide finished runs, fail stale ones).
        if self.redactor is not None:
            bookkeeping = build_memory_promotion_bookkeeping(
                self.settings, self.engine, self.redactor
            )
            tasks.append(
                ScheduledTask(
                    MEMORY_PROMOTION_TASK_NAME, MEMORY_PROMOTION_INTERVAL, bookkeeping.tick
                )
            )
        # T179: daily retention purge and partition maintenance (own roottrail_retention pool).
        if self.redactor is not None:
            for name, interval, tick in retention_tasks(self.settings, self.engine, self.redactor):
                tasks.append(ScheduledTask(name, interval, tick))
        return tuple(tasks)

    async def run(self, stop: asyncio.Event) -> None:
        """Run until `stop` is set (refuses to start on a schema mismatch)."""
        try:
            await self.schema.require_at_head()
            await SafetyConfigValidator(self.settings).validate_service_budgets(self.engine)
            self.listener.start()
            async with asyncio.TaskGroup() as group:
                group.create_task(
                    run_scheduler(self.scheduled_tasks(), stop, self.heartbeat), name="scheduler"
                )
                group.create_task(self.executor.run(stop), name="worker-call-executor")
                if self.investigations is not None and self.investigation_worker is not None:
                    group.create_task(
                        self.investigations.run_kill_switch_listener(stop),
                        name="kill-switch-listener",
                    )
                    group.create_task(
                        self.investigation_worker.run(stop), name="investigation-worker"
                    )
                registry = (
                    self.telemetry.registry if self.telemetry is not None else CollectorRegistry()
                )
                group.create_task(
                    serve_worker_http(self.settings.observability, self.health, registry, stop),
                    name="worker-http",
                )
        finally:
            await self.listener.stop()
            if self.investigations is not None:
                await self.investigations.aclose()
            if self.ack_tracker is not None:
                await self.ack_tracker.aclose()
            await self.engine.dispose()
