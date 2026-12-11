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

import uvicorn
from fastapi import FastAPI
from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
from opentelemetry.instrumentation.sqlalchemy import (  # pyright: ignore[reportMissingTypeStubs]
    SQLAlchemyInstrumentor,
)
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker, create_async_engine

from roottrail_app.api import auth, delivery, intake, me, services
from roottrail_app.api.intake import IntakeEndpoints
from roottrail_app.api.openapi import install_openapi
from roottrail_app.api.problems import install_problem_handlers
from roottrail_app.config import Profile, Settings
from roottrail_app.db.schema_check import SchemaCheck
from roottrail_app.db.urls import libpq_conninfo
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
from roottrail_app.observability.worker_http import metrics_route
from roottrail_app.security.dependencies import SecurityServices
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
from roottrail_domain.ports import RoleOnlyServiceAccessPolicy
from roottrail_investigation.catalog import ServiceCatalogService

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
    service_catalog: ServiceCatalogService | None = None
    intake: IntakeEndpoints | None = None
    redelivery: delivery.RedeliveryEndpoint | None = None

    async def aclose(self) -> None:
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
        # Group-scoped policy (Service.owning_groups) arrives with T108.
        access_policy=RoleOnlyServiceAccessPolicy(),
        service_keys=PostgresServiceKeyLookup(engine),
        oidc=oidc,
        cookies=cookie_names_for(settings.profile),
    )
    schema = SchemaCheck(engine)
    health = HealthRegistry()
    health.add("db", CheckKind.READINESS, database_check(engine))
    health.add("schema", CheckKind.READINESS, schema.at_head)
    listener = NotificationListener(libpq_conninfo(db_url), [WORKER_CALL_DONE_CHANNEL])
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    redactor = intake.api_redactor(settings)  # None only in local/test without a key and sources
    return ApiResources(
        security=security,
        health=health,
        engine=engine,
        schema=schema,
        listener=listener,
        worker_calls=WorkerCallClient(engine, settings.worker_call, listener=listener),
        service_catalog=(
            services.build_service_catalog(settings, sessions, redactor) if redactor else None
        ),
        intake=intake.build_intake_endpoints(settings, sessions, redactor) if redactor else None,
        redelivery=delivery.build_redelivery(engine),
    )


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

    @contextlib.asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncGenerator[None]:
        owned: ApiResources | None = None
        active = resources
        if active is None and settings is not None:
            owned = active = build_resources(settings, telemetry)
            if owned.schema is not None:
                try:
                    await owned.schema.require_at_head()  # never DDL: refuse to start instead
                except BaseException:
                    await owned.aclose()
                    raise
            for check in owned.health.checks:
                health.add(check.name, check.kind, check.check)
        if active is not None:
            app.state.security = active.security
            app.state.worker_calls = active.worker_calls
            app.state.service_catalog = active.service_catalog
            app.state.intake = active.intake
            app.state.redelivery = active.redelivery
            if active.listener is not None:
                active.listener.start()
        try:
            yield
        finally:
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
        app.state.service_catalog = resources.service_catalog
        app.state.intake = resources.intake
        app.state.redelivery = resources.redelivery
    install_problem_handlers(app)
    install_openapi(app)
    app.include_router(health_router(health))
    app.include_router(auth.router)
    app.include_router(me.router)
    app.include_router(services.router)
    app.include_router(intake.router)
    app.include_router(delivery.router)
    if telemetry is not None:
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
