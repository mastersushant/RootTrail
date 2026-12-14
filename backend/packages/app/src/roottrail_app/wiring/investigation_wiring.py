"""Composition root of the investigation path in `roottrail-worker` (T094; R1, R7, R11, R13, R21).

Builds, from settings:

- the safety core: `PipelineRedactor` (HMAC pseudonymiser from the redaction key file), the session
  `TraceWriter`, `KillSwitchState` kept current by a `KillSwitchListener` (fail closed until its
  first read) and `KillSwitchGuard`;
- the model path: `ModelGateway.from_settings(roottrail.models)` (base URLs checked against the
  allowed CIDRs, loopback only with the local profile) wrapped in `GuardedModelGateway`;
- the evidence path: every configured connection built by its implementation factory and decorated
  `PolicyEnforcingConnector → TracingConnector → RedactingConnector(TraceRedactionFailureSink) →
  implementation`, the policy decorator bound per run (`RegistryEvidenceAccess`);
- persistence: SQL `InvestigationRepository`, `AlertRepository`, `PipelineStore`,
  `DeliveryAttemptStore`, `RcaMessageSource`, and the `ServiceCatalogService` port;
- delivery: `MattermostClient` (`ChatWriteGuard`, `FULL` profile), `MattermostChatDelivery` (opener
  buttons signed with the callback HMAC key) and `DeliveryService` (the pipeline's
  `RcaPublisher`, whose `retry_due` the worker's scheduler ticks);
- incident memory (T141, T169): `SimilarIncidentRetriever` as the pipeline's
  `SimilarIncidentFinder`, `MemoryWriter` as the pipeline's `InvestigationOutcomeSink` and the
  memory-embedding task (`roottrail_app.wiring.memory_wiring`) the worker schedules;
- the `InvestigationPipeline`, whose `run_claimed` the worker's queue loop calls
  (`roottrail_app.worker.investigation_runner`).

`roottrail-api` never imports this module (plan P15).
"""

import asyncio
import contextlib
import logging
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from datetime import timedelta

import httpx
import httpx2
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from roottrail_app.config import Profile, Settings
from roottrail_app.config.model_settings import models_for_profile
from roottrail_app.db.urls import libpq_conninfo
from roottrail_app.persistence.delivery_store import SqlDeliveryAttemptStore, SqlRcaMessageSource
from roottrail_app.persistence.pipeline_store import SqlPipelineStore
from roottrail_app.persistence.repositories import SqlAlertRepository, SqlInvestigationRepository
from roottrail_app.wiring.connector_wiring import (
    ConnectorRegistry,
    ImplementationFactory,
    RunBinding,
    SafetyDecorators,
    build_connector_registry,
    default_factories,
)
from roottrail_app.wiring.evidence_access import RegistryEvidenceAccess
from roottrail_app.wiring.memory_wiring import (
    build_memory_embedding_task,
    build_similar_incident_retriever,
)
from roottrail_app.workercall.adhoc_trace import AdHocTraceRouter
from roottrail_connectors.spi import Connector
from roottrail_delivery.delivery_service import DeliveryService
from roottrail_delivery.mattermost import (
    HmacOpenerSigner,
    MattermostChatDelivery,
    MattermostClient,
    read_bot_token,
)
from roottrail_delivery.mattermost.grade_reminder_job import (
    GradeReminderJob,
    SqlGradeReminderStore,
)
from roottrail_domain.clock import Clock, SystemClock
from roottrail_investigation.catalog import ServiceCatalogService
from roottrail_investigation.pipeline.cancellation import CancelToken
from roottrail_investigation.pipeline.investigation_pipeline import InvestigationPipeline
from roottrail_investigation.queue import ClaimedInvestigation
from roottrail_knowledge.memory import MemoryEmbeddingTask, MemoryEntryBuilder, MemoryWriter
from roottrail_llm.gateway import GuardedModelGateway, ModelGateway
from roottrail_llm.profiles import HostResolver, system_resolver
from roottrail_safety.killswitch import KillSwitchGuard, KillSwitchListener, KillSwitchState
from roottrail_safety.policy import (
    ChatWriteGuard,
    ChatWriteProfile,
    PolicyEnforcingConnector,
    ScopeValidator,
)
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor, RedactingConnector
from roottrail_safety.trace import (
    AuditEventStore,
    SessionTraceWriter,
    TraceRedactionFailureSink,
    TraceStepStore,
    TracingConnector,
)

__all__ = [
    "DELIVERY_RETRY_INTERVAL",
    "InvestigationRuntime",
    "InvestigationWiringError",
    "build_investigation_runtime",
    "investigations_configured",
]

_log = logging.getLogger(__name__)
ACTIONS_PATH = "/api/v1/integrations/mattermost/actions"
DELIVERY_RETRY_INTERVAL = timedelta(seconds=5)


class InvestigationWiringError(Exception):
    """The investigation path cannot be built from the settings (the worker refuses to start)."""


@dataclass(slots=True)
class InvestigationRuntime:
    """What the worker runs for investigations; `run_claimed` is the queue's `RunInvestigation`."""

    pipeline: InvestigationPipeline
    delivery: DeliveryService
    kill_switch: KillSwitchGuard
    kill_switch_state: KillSwitchState
    kill_switch_listener: KillSwitchListener
    registry: ConnectorRegistry
    memory_embedding: MemoryEmbeddingTask | None = None
    """The memory-embedding task (T141); the worker runtime schedules it."""
    grade_reminders: GradeReminderJob | None = None
    """FR-029 reminders over the same Mattermost delivery (T145); the worker ticks it hourly."""
    _closers: list[Callable[[], Awaitable[None]]] = field(
        default_factory=list[Callable[[], Awaitable[None]]]
    )

    async def run_claimed(self, claim: ClaimedInvestigation, cancel: CancelToken) -> None:
        """Run one claimed investigation to a final status; the worker holds `cancel` (T106)."""
        await self.pipeline.run_claimed(claim, cancel)

    async def retry_deliveries(self) -> None:
        """Scheduler tick: deliver due re-tries and operator re-deliveries; never raises."""
        try:
            await self.delivery.retry_due()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the next tick tries again
            _log.warning("delivery retry tick failed", extra={"error": type(exc).__name__})

    async def run_kill_switch_listener(self, stop: asyncio.Event) -> None:
        """Keep the kill-switch state current until `stop` is set."""
        task = asyncio.create_task(self.kill_switch_listener.run(), name="kill-switch-listener")
        try:
            await stop.wait()
        finally:
            task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await task

    async def aclose(self) -> None:
        for close in reversed(self._closers):
            with contextlib.suppress(Exception):
                await close()


def _require[T](value: T | None, setting: str) -> T:
    if value is None:
        msg = f"{setting} is required to run investigations"
        raise InvestigationWiringError(msg)
    return value


def build_investigation_runtime(
    settings: Settings,
    engine: AsyncEngine,
    *,
    clock: Clock | None = None,
    connector_factories: Mapping[str, ImplementationFactory] | None = None,
    model_http_client: httpx2.AsyncClient | None = None,
    model_resolver: HostResolver = system_resolver,
    mattermost_transport: httpx.AsyncBaseTransport | None = None,
) -> InvestigationRuntime:
    """Build the investigation path. The overrides are for tests (fixture connectors, a fake
    model server, a stub Mattermost transport); production uses the defaults."""
    clock = clock or SystemClock()
    models = models_for_profile(_require(settings.models, "roottrail.models"), settings.profile)
    mm = settings.mattermost
    mattermost_url = _require(mm.base_url, "roottrail.mattermost.base-url")
    bot_user_id = _require(mm.bot_user_id, "roottrail.mattermost.bot-user-id")
    sessions = async_sessionmaker(engine, expire_on_commit=False)

    redactor = PipelineRedactor(
        HmacPseudonymiser(settings.redaction.load_hmac_key().get_secret_value())
    )
    # T181a: ad-hoc `/mcp` tool calls have no investigation trace chain (AdHocTraceRouter).
    writer = AdHocTraceRouter(
        SessionTraceWriter(sessions, TraceStepStore(redactor), AuditEventStore(redactor))
    )
    kill_state = KillSwitchState(clock, settings.kill_switch)
    kill_switch = KillSwitchGuard(kill_state)
    db_url = settings.db.require_url()
    listener = KillSwitchListener.from_conninfo(
        kill_state,
        libpq_conninfo(db_url),
        poll_interval_s=settings.kill_switch.poll_interval.total_seconds(),
    )

    gateway = GuardedModelGateway(
        ModelGateway.from_settings(models, resolver=model_resolver, http_client=model_http_client),
        kill_switch=kill_switch,
        trace_writer=writer,
        scanner=redactor,
    )

    pipeline_settings = settings.pipeline.model_copy(
        update={"routes_fingerprint": models.routing_fingerprint()}
    )
    per_call = timedelta(seconds=pipeline_settings.per_call_timeout_s)
    scope_validator = ScopeValidator(clock)

    def policy(inner: Connector, binding: RunBinding) -> Connector:
        return PolicyEnforcingConnector(
            inner,
            service_id=binding.service_id,
            scope_validator=scope_validator,
            budget=binding.ledger,
            kill_switch=kill_switch,
            writer=writer,
            per_call_timeout=per_call,
        )

    decorators = SafetyDecorators(
        policy=policy,
        tracing=lambda inner: TracingConnector(inner, writer),
        redacting=lambda inner: RedactingConnector(
            inner, redactor, TraceRedactionFailureSink(writer)
        ),
    )
    registry = build_connector_registry(
        settings.connectors,
        connector_factories
        if connector_factories is not None
        else default_factories(allow_file_git=settings.profile.allows_dev_overrides),
        decorators,
    )

    catalog = ServiceCatalogService(
        sessions,
        AuditEventStore(redactor),
        clock,
        budget=settings.budget,
        connections={name: c.type for name, c in settings.connectors.connections.items()},
    )
    investigations = SqlInvestigationRepository(engine)
    attempts = SqlDeliveryAttemptStore(engine)

    guard = ChatWriteGuard(
        ChatWriteProfile.FULL,
        kill_switch,
        writer,
        dialog_callback_urls=mm.dialog_callback_urls,
    )
    client = MattermostClient(
        mattermost_url, read_bot_token(mm.token_file), guard, transport=mattermost_transport
    )
    chat = MattermostChatDelivery(
        client,
        catalog,
        bot_user_id=bot_user_id,
        actions_url=mm.actions_url or str(settings.ui.base_url).rstrip("/") + ACTIONS_PATH,
        signer=HmacOpenerSigner(mm.load_callback_hmac_key().get_secret_value()),
        clock=clock,
    )
    delivery = DeliveryService(
        chat,
        attempts,
        SqlRcaMessageSource(engine, settings.ui.investigation_url_template),
        investigations,
        catalog,
        clock,
    )

    pipeline = InvestigationPipeline(
        gateway=gateway,
        investigations=investigations,
        alerts=SqlAlertRepository(engine),
        services=catalog,
        memory=build_similar_incident_retriever(
            models,
            engine,
            clock,
            kill_switch=kill_switch,
            redactor=redactor,
            resolver=model_resolver,
            http_client=model_http_client,
        ),
        outcome_sink=MemoryWriter(
            engine, MemoryEntryBuilder(redactor, settings.ui.investigation_url), clock
        ),
        publisher=delivery,
        store=SqlPipelineStore(sessions),
        evidence_access=RegistryEvidenceAccess(catalog, registry, engine),
        writer=writer,
        redactor=redactor,
        clock=clock,
        budget_settings=settings.budget,
        settings=pipeline_settings,
        investigation_url=settings.ui.investigation_url_template,
    )
    grade_reminders = GradeReminderJob(
        chat,
        SqlGradeReminderStore(engine),
        catalog,
        clock,
        investigation_url_template=settings.ui.investigation_url_template,
        delay=settings.grade_reminders.delay,
        lookback=settings.grade_reminders.lookback,
        batch_limit=settings.grade_reminders.batch_limit,
    )
    return InvestigationRuntime(
        pipeline=pipeline,
        delivery=delivery,
        kill_switch=kill_switch,
        kill_switch_state=kill_state,
        kill_switch_listener=listener,
        registry=registry,
        grade_reminders=grade_reminders,
        memory_embedding=build_memory_embedding_task(
            models,
            engine,
            clock,
            kill_switch=kill_switch,
            redactor=redactor,
            resolver=model_resolver,
            http_client=model_http_client,
        ),
        _closers=[registry.aclose, client.aclose],
    )


def investigations_configured(settings: Settings) -> bool:
    """Whether the settings carry what the investigation path needs.

    Outside the pilot profile a worker without `roottrail.models` or Mattermost settings still
    starts (worker calls, scheduled work) and claims no investigations; with `pilot` it refuses to
    start (`build_investigation_runtime` raises).
    """
    if settings.profile is Profile.PILOT:
        return True
    mm = settings.mattermost
    return settings.models is not None and mm.base_url is not None and mm.bot_user_id is not None
