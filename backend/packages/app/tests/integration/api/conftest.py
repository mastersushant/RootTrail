"""The API app over a migrated Postgres, with an in-memory session store (no IdP round trip).

`ApiClient.login(groups)` creates a server-side session directly and sets the session and CSRF
cookies; requests then go through the real `current_principal` and CSRF checks.
"""

from collections.abc import AsyncIterator, Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Final

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.delivery import build_redelivery
from roottrail_app.api.intake import IntakeEndpoints
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config.alert_sources import AlertSourceSettings
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.csrf import CSRF_HEADER
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, Identity, SessionLifetimes
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_domain.clock import SystemClock
from roottrail_domain.ports import RoleOnlyServiceAccessPolicy
from roottrail_investigation.catalog import ServiceCatalogService
from roottrail_investigation.intake import (
    AlertIntakeService,
    AlertmanagerNormaliser,
    GrafanaNormaliser,
    SourcePolicy,
    sql_intake_unit_of_work,
)
from roottrail_safety.budget import BudgetSettings
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import AuditEventStore

BASE_URL: Final = "http://roottrail.test"
LIFETIMES: Final = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)
SECURITY: Final = SecuritySettings(
    roles=RoleGroupSettings(viewer=("team-a",), operator=("ops",), auditor=("security",)),
    platform_operator_group="platform",
)
CONNECTIONS: Final = {"prom": "prometheus", "logs": "elasticsearch"}
AM_TOKEN: Final = "am-token-0123456789"  # noqa: S105 - test-only token
GRAFANA_TOKEN: Final = "grafana-token-0123456789"  # noqa: S105 - test-only token
SOURCES: Final[Mapping[str, AlertSourceSettings]] = {
    "local-alertmanager": AlertSourceSettings.model_validate(
        {"type": "ALERTMANAGER", "token": AM_TOKEN}
    ),
    "grafana-main": AlertSourceSettings.model_validate(
        {"type": "GRAFANA", "token": SecretStr(GRAFANA_TOKEN)}
    ),
    # Flood guard (security review M3): at most 2 new investigations per hour.
    "capped-alertmanager": AlertSourceSettings.model_validate(
        {"type": "ALERTMANAGER", "token": AM_TOKEN, "max_new_investigations_per_hour": 2}
    ),
    # Flood guard: STOPPED/CAPPED groups do not use up the cap (test_intake_api.py).
    "stopped-alertmanager": AlertSourceSettings.model_validate(
        {"type": "ALERTMANAGER", "token": AM_TOKEN, "max_new_investigations_per_hour": 1}
    ),
}


@dataclass
class ApiClient:
    client: httpx.AsyncClient
    store: InMemorySessionStore
    catalog: ServiceCatalogService
    csrf: dict[str, str] = field(default_factory=dict[str, str])

    async def login(self, *groups: str, subject: str = "alice") -> None:
        created = await self.store.create_session(
            Identity(subject=subject, display_name=subject.title(), groups=tuple(groups)), None
        )
        self.client.cookies.set(PLAIN_COOKIES.session, created.session_id)
        self.client.cookies.set(PLAIN_COOKIES.csrf, created.csrf_token)
        self.csrf = {CSRF_HEADER: created.csrf_token}


@pytest.fixture
async def api(app_engine: AsyncEngine) -> AsyncIterator[ApiClient]:
    redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
    sessions = async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False)
    clock = SystemClock()
    store = InMemorySessionStore(LIFETIMES)
    catalog = ServiceCatalogService(
        sessions,
        AuditEventStore(redactor),
        clock,
        budget=BudgetSettings(),
        connections=CONNECTIONS,
    )
    resources = ApiResources(
        security=SecurityServices(
            session_store=store,
            lifetimes=LIFETIMES,
            role_mapper=RoleMapper.from_settings(SECURITY),
            access_policy=RoleOnlyServiceAccessPolicy(),
            service_keys=PostgresServiceKeyLookup(app_engine),
            oidc=None,
            cookies=PLAIN_COOKIES,
        ),
        health=HealthRegistry(),
        service_catalog=catalog,
        intake=IntakeEndpoints(
            sources=SOURCES,
            alertmanager=AlertmanagerNormaliser(redactor, clock),
            grafana=GrafanaNormaliser(redactor, clock),
            intake=AlertIntakeService(
                sql_intake_unit_of_work(sessions, AuditEventStore(redactor)), clock
            ),
            policies={
                name: SourcePolicy(source.investigation_cap(dev_profile=True))
                for name, source in SOURCES.items()
            },
        ),
        redelivery=build_redelivery(app_engine, clock),
    )
    app = create_app(resources)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url=BASE_URL
    ) as client:
        yield ApiClient(client=client, store=store, catalog=catalog)
