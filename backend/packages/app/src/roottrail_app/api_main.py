"""`roottrail-api`: the FastAPI application served by Uvicorn (port 8080 by default).

The API process serves the UI API, intake webhooks (with deduplication/correlation in the intake
transaction, which enqueues the investigation), Mattermost callbacks and `/mcp`. It never runs
investigations and never runs migrations. It builds no connector registry, Mattermost client or
model gateway and needs no connector, Mattermost delivery or vLLM credentials (plan P15); `/mcp`
tool calls are handed to the worker through the worker-call queue (T052a).
"""

import contextlib
import os
import sys
from collections.abc import AsyncGenerator
from dataclasses import dataclass
from typing import TYPE_CHECKING

import uvicorn
from fastapi import FastAPI
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.sqlalchemy import (  # pyright: ignore[reportMissingTypeStubs]
    SQLAlchemyInstrumentor,
)
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine
from starlette.routing import Route

from roottrail_app.api import (
    acknowledge,
    alerts,
    audit,
    auth,
    delivery,
    grading,
    intake,
    investigations,
    kill_switch,
    kpis,
    mattermost,
    me,
    queue,
    services,
)
from roottrail_app.api.admin import benchmark_runs as admin_benchmark_runs
from roottrail_app.api.admin import imports as admin_imports
from roottrail_app.api.admin import memory_batches as admin_memory_batches
from roottrail_app.api.intake import IntakeEndpoints
from roottrail_app.api.openapi import install_openapi
from roottrail_app.api.problems import install_problem_handlers
from roottrail_app.config import Profile, Settings
from roottrail_app.config.safety_config_validator import SafetyConfigValidator
from roottrail_app.db.schema_check import SchemaCheck
from roottrail_app.db.urls import libpq_conninfo
from roottrail_app.mcp.server import MCP_PATH, McpEndpoint, McpRoute
from roottrail_app.observability.health import (
    CheckKind,
    HealthRegistry,
    database_check,
    health_router,
)
from roottrail_app.observability.logging import configure_logging
from roottrail_app.observability.telemetry import (
    Telemetry,
    configure_telemetry,
    install_global_telemetry,
)
from roottrail_app.observability.worker_http import MetricsListener, metrics_route
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.group_service_access_policy import GroupServiceAccessPolicy
from roottrail_app.security.oidc import OidcClient
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import (
    PostgresSessionStore,
    SessionLifetimes,
    cookie_names_for,
)
from roottrail_app.workercall.client import WorkerCallClient
from roottrail_app.workercall.listener import NotificationListener
from roottrail_app.workercall.tables import WORKER_CALL_DONE_CHANNEL
from roottrail_domain.clock import SystemClock
from roottrail_investigation.catalog import PostingModeService, ServiceCatalogService
from roottrail_investigation.catalog.assist_gate_waiver_service import AssistGateWaiverService
from roottrail_knowledge.benchmark.case_store import SqlGradedCaseStore
from roottrail_knowledge.benchmark.graded_case_builder import GradedCaseBuilder
from roottrail_knowledge.benchmark.memory_promotion_service import MemoryPromotionService
from roottrail_knowledge.memory import MemoryEntryBuilder, MemoryWriter

if TYPE_CHECKING:  # imported lazily at runtime: an API without Mattermost loads no client (P18)
    from roottrail_app.wiring.callback_wiring import CallbackRuntime

API_TITLE = "RootTrail Investigate API"
API_VERSION = "1.0.0"
SERVICE_NAME = "roottrail-api"


@dataclass(slots=True)
class ApiResources:
    """What a running API process holds; built by `build_resources`, closed by `aclose`."""

    security: SecurityServices
    health: HealthRegistry
    engine: AsyncEngine | None = None
    schema: SchemaCheck | None = None
    listener: NotificationListener | None = None
    worker_calls: WorkerCallClient | None = None
    mcp: McpEndpoint | None = None
    """`/mcp` (T181): bearer-authenticated MCP tools, executed by the worker."""
    service_catalog: ServiceCatalogService | None = None
    intake: IntakeEndpoints | None = None
    redelivery: delivery.RedeliveryEndpoint | None = None
    audit_events: audit.AuditEventQuery | None = None
    acknowledgement: acknowledge.AcknowledgeEndpoint | None = None
    callbacks: "CallbackRuntime | None" = None
    """Mattermost callbacks (T114, plan P18); only with `roottrail.mattermost` configured."""
    callback_gate: mattermost.CallbackGate | None = None
    """Per-address rate limit of the callback endpoint (security review H1b)."""
    kill_switch_api: kill_switch.KillSwitchApi | None = None
    """Kill-switch routes and this replica's switch state for intake (T105, T106)."""
    alert_query: alerts.AlertQuery | None = None
    """`GET /api/v1/alerts` (T107)."""
    investigation_endpoints: investigations.InvestigationEndpoints | None = None
    """`GET /api/v1/investigations*`: list, detail, trace and evidence (T125)."""
    grading_endpoint: grading.GradingEndpoint | None = None
    """`POST/GET /api/v1/investigations/{id}/grades` (T139)."""
    kpi_endpoint: kpis.KpiEndpoint | None = None
    """`GET /api/v1/kpis` (T144)."""
    queue_endpoint: queue.QueueEndpoint | None = None
    """`GET /api/v1/queue` (T161)."""
    posting_modes: PostingModeService | None = None
    """`PUT /services/{key}/posting-mode`, `GET /services/{key}/assist-gate` (T150, T150a)."""
    assist_gate_waivers: AssistGateWaiverService | None = None
    """`POST /api/v1/services/{key}/assist-gate/waiver-approvals` (T150b)."""
    imports: admin_imports.ImportEndpoint | None = None
    """`POST /api/v1/admin/imports`, `GET /admin/imports/{id}` (T172)."""
    memory_batches: MemoryPromotionService | None = None
    """`/api/v1/admin/memory-batches` and their waiver approvals (T175c)."""
    benchmark_runs: admin_benchmark_runs.BenchmarkRuns | None = None
    """`/api/v1/admin/benchmark-runs` and release-gate waiver approvals (T175d)."""

    async def aclose(self) -> None:
        if self.kill_switch_api is not None:
            await self.kill_switch_api.stop()
        if self.callbacks is not None:
            await self.callbacks.aclose()
        if self.listener is not None:
            await self.listener.stop()
        if self.security.oidc is not None:
            await self.security.oidc.aclose()
        if self.engine is not None:
            await self.engine.dispose()


def lifetimes_from(settings: Settings) -> SessionLifetimes:
    return SessionLifetimes(
        login_timeout=settings.security.login_timeout,
        idle_timeout=settings.security.session_idle_timeout,
        absolute_timeout=settings.security.session_absolute_timeout,
    )


def build_resources(settings: Settings, telemetry: Telemetry | None = None) -> ApiResources:
    """Construct the API's resources from settings (no outbound connector or model clients)."""
    SafetyConfigValidator(settings).validate()  # T119: refuse to start on an unsafe configuration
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
    oidc_settings = settings.security.oidc
    if settings.profile is Profile.PILOT and not (
        oidc_settings.configured and oidc_settings.resolve_client_secret() is not None
    ):
        msg = "roottrail.security.oidc (issuer, client-id, redirect-uri, client secret) is required"
        raise ValueError(msg)
    oidc = OidcClient(oidc_settings) if oidc_settings.configured else None
    security = SecurityServices(
        session_store=PostgresSessionStore(engine, lifetimes_from(settings)),
        lifetimes=lifetimes_from(settings),
        role_mapper=RoleMapper.from_settings(settings.security),
        access_policy=GroupServiceAccessPolicy(
            engine, platform_operator_group=settings.security.platform_operator_group
        ),
        service_keys=PostgresServiceKeyLookup(engine),
        oidc=oidc,
        cookies=cookie_names_for(settings.profile),
        owner_changeable_fields=frozenset(settings.security.owner_changeable_service_fields),
        owner_allowed_channels=frozenset(settings.security.owner_allowed_channel_ids),
        waiver_approver_groups=frozenset(settings.benchmark.waiver.approver_groups),
    )
    schema = SchemaCheck(engine)
    health = HealthRegistry()
    health.add("db", CheckKind.READINESS, database_check(engine))
    health.add("schema", CheckKind.READINESS, schema.at_head)
    listener = NotificationListener(libpq_conninfo(db_url), [WORKER_CALL_DONE_CHANNEL])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    redactor = intake.api_redactor(settings)  # None only in local/test without a key and sources
    catalog = services.build_service_catalog(settings, sessions, redactor) if redactor else None
    switches = (
        kill_switch.build_kill_switch_api(settings, sessions, redactor, libpq_conninfo(db_url))
        if redactor
        else None
    )
    grading_endpoint = (
        grading.build_grading(
            engine,
            redactor,
            security.access_policy,
            # T141: each verdict grade writes a PENDING memory entry, without an embedding;
            # T175a: and turns a graded investigation into its benchmark case.
            memory=GradedCaseBuilder(
                MemoryWriter(
                    engine,
                    MemoryEntryBuilder(redactor, settings.ui.investigation_url),
                    SystemClock(),
                ),
                SqlGradedCaseStore(),
                SystemClock(),
            ),
        )
        if redactor
        else None
    )
    callbacks: CallbackRuntime | None = None
    mm = settings.mattermost
    if redactor is not None and catalog is not None and mm.base_url and mm.bot_user_id:
        # Lazy: only an API with Mattermost settings loads the callback client (plan P18).
        from roottrail_app.wiring.callback_wiring import build_callback_runtime

        callbacks = build_callback_runtime(
            settings,
            engine,
            redactor,
            services=catalog,
            access=security.access_policy,
            role_mapper=security.role_mapper,
            # The replica's shared kill-switch state (T105/T106), kept current by its listener.
            kill_switch=switches.guard if switches is not None else None,
            # T140: Useful/Not useful and the grade dialog record through the same GradeService.
            grades=grading_endpoint.service if grading_endpoint is not None else None,
        )
    worker_calls = WorkerCallClient(engine, settings.worker_call, listener=listener)
    posting_modes = (
        services.build_posting_modes(settings, engine, sessions, redactor) if redactor else None
    )
    return ApiResources(
        security=security,
        health=health,
        engine=engine,
        schema=schema,
        listener=listener,
        worker_calls=worker_calls,
        mcp=None
        if not settings.mcp.enabled
        else McpEndpoint(
            engine=engine,
            oidc=oidc,
            role_mapper=security.role_mapper,
            access_policy=security.access_policy,
            worker_calls=worker_calls,
            settings=settings.mcp,
        ),
        service_catalog=catalog,
        intake=(
            intake.build_intake_endpoints(settings, sessions, redactor, kill_switch=switches.guard)
            if redactor and switches
            else None
        ),
        redelivery=delivery.build_redelivery(engine),
        audit_events=audit.AuditEventQuery(engine),
        acknowledgement=acknowledge.build_acknowledge(engine, catalog) if catalog else None,
        callbacks=callbacks,
        callback_gate=mattermost.CallbackGate.create(
            requests_per_second=mm.callback_rate_limit.requests_per_second,
            burst=mm.callback_rate_limit.burst,
            trusted_proxy_hops=settings.intake.trusted_proxy_hops,
            trusted_proxy_cidrs=settings.intake.trusted_proxy_cidrs,
        ),
        kill_switch_api=switches,
        alert_query=alerts.AlertQuery(engine),
        investigation_endpoints=investigations.build_investigation_endpoints(engine),
        grading_endpoint=grading_endpoint,
        kpi_endpoint=kpis.build_kpi_endpoint(settings, engine),
        queue_endpoint=queue.build_queue_endpoint(settings, engine),
        posting_modes=posting_modes,
        assist_gate_waivers=(
            services.build_assist_gate_waivers(
                settings, sessions, redactor, redactor, posting_modes
            )
            if redactor and posting_modes
            else None
        ),
        imports=admin_imports.ImportEndpoint(engine),
        memory_batches=(
            admin_memory_batches.build_memory_batches(settings, engine, redactor)
            if redactor
            else None
        ),
        benchmark_runs=(
            admin_benchmark_runs.build_benchmark_runs(settings, engine, redactor)
            if redactor
            else None
        ),
    )


def _install_callback_state(app: FastAPI, resources: ApiResources) -> None:
    """`POST …/acknowledge` (T115) and Mattermost callbacks (T114)."""
    app.state.acknowledge = resources.acknowledgement
    app.state.mattermost_actions = (
        resources.callbacks.handler if resources.callbacks is not None else None
    )
    app.state.mattermost_callback_gate = resources.callback_gate
    app.state.mattermost_dialogs = (
        resources.callbacks.handler.dialogs if resources.callbacks is not None else None
    )


def _install_kill_switch_state(app: FastAPI, resources: ApiResources) -> None:
    """Kill switch (T105), alerts (T107) and investigations (T125)."""
    app.state.kill_switch = resources.kill_switch_api
    app.state.alerts = resources.alert_query
    app.state.investigations = resources.investigation_endpoints
    app.state.grading = resources.grading_endpoint
    app.state.kpis = resources.kpi_endpoint
    app.state.queue = resources.queue_endpoint
    app.state.posting_modes = resources.posting_modes
    app.state.assist_gate_waivers = resources.assist_gate_waivers
    app.state.imports = resources.imports
    app.state.memory_batches = resources.memory_batches
    app.state.benchmark_runs = resources.benchmark_runs


def create_app(
    resources: ApiResources | None = None,
    *,
    settings: Settings | None = None,
    telemetry: Telemetry | None = None,
) -> FastAPI:
    """Build the FastAPI application.

    `resources` are used as given (tests); otherwise, when `settings` are given, they are built at
    start-up and closed at shutdown. Interactive docs and `/openapi.json` are not served: nothing is
    fetched from outside and the contract lives in contracts/openapi.yaml.
    """
    health = resources.health if resources is not None else HealthRegistry()
    metrics_port = settings.observability.api_metrics_port if settings is not None else None
    metrics_listener = (
        MetricsListener(settings.observability.api_metrics_host, metrics_port, telemetry.registry)
        if telemetry is not None and settings is not None and metrics_port is not None
        else None
    )

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        owned: ApiResources | None = None
        mcp_stack = contextlib.AsyncExitStack()
        active = resources
        if active is None and settings is not None:
            owned = active = build_resources(settings, telemetry)
            if owned.schema is not None:
                try:
                    await owned.schema.require_at_head()  # never DDL: refuse to start instead
                    if owned.engine is not None:
                        await SafetyConfigValidator(settings).validate_service_budgets(owned.engine)
                except BaseException:
                    await owned.aclose()
                    raise
            for check in owned.health.checks:
                health.add(check.name, check.kind, check.check)
        if active is not None:
            app.state.security = active.security
            app.state.worker_calls = active.worker_calls
            app.state.mcp = active.mcp
            if active.mcp is not None:
                await mcp_stack.enter_async_context(active.mcp.run())
            app.state.service_catalog = active.service_catalog
            app.state.intake = active.intake
            app.state.redelivery = active.redelivery
            app.state.audit_events = active.audit_events
            _install_callback_state(app, active)
            _install_kill_switch_state(app, active)
            if active.listener is not None:
                active.listener.start()
            if active.kill_switch_api is not None:
                active.kill_switch_api.start()  # intake is fail closed until its first read
            if owned is not None and owned.callbacks is not None:
                owned.callbacks.start()
        if metrics_listener is not None:
            metrics_listener.start()
        try:
            yield
        finally:
            await mcp_stack.aclose()
            if metrics_listener is not None:
                await metrics_listener.stop()
            if active is not None and active.kill_switch_api is not None:
                await active.kill_switch_api.stop()
            if owned is not None:
                await owned.aclose()

    app = FastAPI(
        title=API_TITLE,
        version=API_VERSION,
        docs_url=None,
        redoc_url=None,
        openapi_url=None,
        lifespan=lifespan,
    )
    if resources is not None:
        app.state.security = resources.security
        app.state.worker_calls = resources.worker_calls
        app.state.mcp = resources.mcp
        app.state.service_catalog = resources.service_catalog
        app.state.intake = resources.intake
        app.state.redelivery = resources.redelivery
        app.state.audit_events = resources.audit_events
        _install_callback_state(app, resources)
        _install_kill_switch_state(app, resources)
    install_problem_handlers(app)
    install_openapi(app)
    app.include_router(health_router(health))
    app.include_router(auth.router)
    app.include_router(me.router)
    app.include_router(services.router)
    app.include_router(intake.router)
    app.include_router(delivery.router)
    app.include_router(audit.router)
    app.include_router(acknowledge.router)
    app.include_router(mattermost.router)
    app.include_router(kill_switch.router)
    app.include_router(alerts.router)
    app.include_router(investigations.router)
    app.include_router(grading.router)
    app.include_router(kpis.router)
    app.include_router(queue.router)
    app.include_router(admin_imports.router)
    app.include_router(admin_memory_batches.router)
    app.include_router(admin_benchmark_runs.router)
    app.router.routes.append(Route(MCP_PATH, endpoint=McpRoute()))  # T181, internal Ingress only
    if telemetry is not None:
        if metrics_listener is None:  # local runs: /metrics on the API port
            metrics_route(app, telemetry.registry)
        FastAPIInstrumentor.instrument_app(
            app,
            tracer_provider=telemetry.tracer_provider,
            meter_provider=telemetry.meter_provider,
            excluded_urls="/health/live,/health/ready,/metrics",
        )
    return app


def main() -> None:
    configure_logging()
    settings = Settings()  # pyright: ignore[reportCallIssue] - fields come from the environment
    telemetry = configure_telemetry(
        os.environ.get("OTEL_SERVICE_NAME", SERVICE_NAME), settings.observability
    )
    install_global_telemetry(telemetry)
    try:
        uvicorn.run(
            create_app(settings=settings, telemetry=telemetry),
            host=settings.api.host,
            port=settings.api.port,
            proxy_headers=True,
            server_header=False,
            log_config=None,  # keep the redacting JSON logging of configure_logging (T008)
            # psycopg's async mode cannot use the Windows default ProactorEventLoop (local runs)
            loop="asyncio:SelectorEventLoop" if sys.platform == "win32" else "auto",
        )
    finally:
        telemetry.shutdown()


if __name__ == "__main__":
    main()
