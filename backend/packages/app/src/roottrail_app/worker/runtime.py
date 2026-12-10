"""The long-running `roottrail-worker` process: scheduler, worker-call executor, health/metrics.

Built from settings at start-up; the process refuses to start unless the schema is at the packaged
head (T025). It serves `/health/live` (the scheduler loop ticked within
`roottrail.observability.scheduler-liveness`, 30 s), `/health/ready` (`db`, `schema`; the
kill-switch state joins with T039; `vllm` and `mattermost` are reported as details once those
clients exist) and `/metrics` on the internal listener (port 9464, T051).

The worker-call executor (T052a) claims `/mcp` tool calls in its own slots; the `MCP_TOOL_CALL`
handler (the MCP tool executor over the decorated `ConnectorRegistry`, T181a with T052 wiring) is
registered through `handlers`. Until then no kind is claimed and such calls time out.
"""

import asyncio
import os
import socket
from collections.abc import Mapping
from dataclasses import dataclass

from opentelemetry.instrumentation.sqlalchemy import (  # pyright: ignore[reportMissingTypeStubs]
    SQLAlchemyInstrumentor,
)
from prometheus_client import CollectorRegistry
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from roottrail_app.config import Settings
from roottrail_app.db.schema_check import SchemaCheck
from roottrail_app.db.urls import libpq_conninfo
from roottrail_app.observability.health import CheckKind, HealthRegistry, database_check
from roottrail_app.observability.telemetry import Telemetry
from roottrail_app.observability.worker_http import serve_worker_http
from roottrail_app.worker.scheduler import SCHEDULED_TASKS, SchedulerHeartbeat, run_scheduler
from roottrail_app.workercall.executor import WorkerCallExecutor, WorkerCallHandler
from roottrail_app.workercall.listener import NotificationListener
from roottrail_app.workercall.sanitizer import RedactingResultSanitizer
from roottrail_app.workercall.tables import WORKER_CALL_CHANNEL, WORKER_CALL_DONE_CHANNEL
from roottrail_domain.model import WorkerCallKind
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor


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

    @classmethod
    def build(
        cls,
        settings: Settings,
        *,
        telemetry: Telemetry | None = None,
        handlers: Mapping[WorkerCallKind, WorkerCallHandler] | None = None,
    ) -> "WorkerRuntime":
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
            libpq_conninfo(db_url), [WORKER_CALL_CHANNEL, WORKER_CALL_DONE_CHANNEL]
        )
        redactor = PipelineRedactor(
            HmacPseudonymiser(settings.redaction.load_hmac_key().get_secret_value())
        )
        executor = WorkerCallExecutor(
            engine,
            settings.worker_call,
            handlers or {},
            RedactingResultSanitizer(redactor),
            replica_id=replica_id(),
            listener=listener,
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
        )

    async def run(self, stop: asyncio.Event) -> None:
        """Run until `stop` is set (refuses to start on a schema mismatch)."""
        try:
            await self.schema.require_at_head()
            self.listener.start()
            async with asyncio.TaskGroup() as group:
                group.create_task(
                    run_scheduler(SCHEDULED_TASKS, stop, self.heartbeat), name="scheduler"
                )
                group.create_task(self.executor.run(stop), name="worker-call-executor")
                registry = (
                    self.telemetry.registry if self.telemetry is not None else CollectorRegistry()
                )
                group.create_task(
                    serve_worker_http(self.settings.observability, self.health, registry, stop),
                    name="worker-http",
                )
        finally:
            await self.listener.stop()
            await self.engine.dispose()
