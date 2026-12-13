"""Posting mode and assist gate tests (T149, T149a): the services API over a migrated Postgres.

`GateApi.login(groups)` creates a server-side session directly (no IdP round trip); requests go
through the real principal, CSRF and `GroupServiceAccessPolicy` checks. The gate reads the real
`KpiQueries.shadow_accuracy` (`ShadowAccuracySource`). `seed_graded` writes finished
investigations with a delivered RCA and a verdict grade, as `roottrail_app`.
"""

import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import httpx
import psycopg.rows
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.services import build_posting_modes
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config import Settings
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.csrf import CSRF_HEADER
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.group_service_access_policy import GroupServiceAccessPolicy
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, Identity, SessionLifetimes
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_domain.clock import SystemClock
from roottrail_investigation.catalog import (
    PostingModeService,
    ServiceCatalogService,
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
    roles=RoleGroupSettings(viewer=("team-a", "team-b"), operator=("ops",), auditor=("security",)),
    platform_operator_group="platform",
)
CONNECTIONS: Final = {"prom": "prometheus", "logs": "elasticsearch"}
SHADOW_CHANNEL: Final = "shadowchannel0000000000000"
INCIDENT_CHANNEL: Final = "incidentchannel00000000000"


@dataclass
class GateApi:
    client: httpx.AsyncClient
    store: InMemorySessionStore
    catalog: ServiceCatalogService
    posting_modes: PostingModeService
    postgres: RoottrailPostgres
    csrf: dict[str, str] = field(default_factory=dict[str, str])

    async def login(self, *groups: str, subject: str = "alice") -> None:
        created = await self.store.create_session(
            Identity(subject=subject, display_name=subject.title(), groups=tuple(groups)), None
        )
        self.client.cookies.set(PLAIN_COOKIES.session, created.session_id)
        self.client.cookies.set(PLAIN_COOKIES.csrf, created.csrf_token)
        self.csrf = {CSRF_HEADER: created.csrf_token}

    async def onboard(self, *, incident: str | None = INCIDENT_CHANNEL) -> dict[str, Any]:
        """A new SHADOW service owned by `team-a`, created by a platform operator."""
        await self.login("ops", "platform", subject="platform-admin")
        response = await self.client.post(
            "/api/v1/services", json=service_body(incident=incident), headers=self.csrf
        )
        assert response.status_code == 201, response.text
        return response.json()

    async def switch(self, key: str, mode: str, reason: str | None = "pilot") -> httpx.Response:
        body: dict[str, Any] = {"mode": mode}
        if reason is not None:
            body["reason"] = reason
        return await self.client.put(
            f"/api/v1/services/{key}/posting-mode", json=body, headers=self.csrf
        )

    def audit(self, service_id: str, *actions: str) -> list[dict[str, Any]]:
        with (
            self.postgres.connect() as conn,
            conn.cursor(row_factory=psycopg.rows.dict_row) as cur,
        ):
            cur.execute(
                "SELECT action, actor, actor_role, before, after FROM roottrail.audit_event "
                "WHERE target_type = 'service' AND target_id = %s AND action = ANY(%s) "
                "ORDER BY occurred_at, id",
                (service_id, list(actions)),
            )
            return list(cur.fetchall())

    def mode(self, service_id: str) -> str:
        with self.postgres.connect() as conn:
            row = conn.execute(
                "SELECT posting_mode FROM roottrail.service WHERE id = %s", (service_id,)
            ).fetchone()
        assert row is not None
        return str(row[0])

    def new_investigation(self, service_id: str) -> uuid.UUID:
        """A COMPLETED investigation started now, with RCA versions 1 and 2, undelivered."""
        with self.postgres.connect(DbRole.APP) as conn:
            return seed_investigation(conn, service_id, datetime.now(UTC))

    def seed_graded(
        self,
        service_id: str,
        *,
        correct: int,
        incorrect: int = 0,
        mode: str = "SHADOW",
        unverified: int = 0,
    ) -> list[uuid.UUID]:
        """Finished investigations whose first RCA delivery was in `mode` a day ago, each with a
        verdict grade (`correct` CORRECT, `incorrect` WRONG); `unverified` more CORRECT ones
        labelled UNVERIFIED - partial (excluded from accuracy)."""
        at = datetime.now(UTC) - timedelta(days=1)
        ids: list[uuid.UUID] = []
        plan = (
            [("CORRECT", "VERIFIED")] * correct
            + [("WRONG", "VERIFIED")] * incorrect
            + [("CORRECT", "UNVERIFIED_DEADLINE")] * unverified
        )
        with self.postgres.connect(DbRole.APP) as conn:
            for verdict, verification in plan:
                investigation_id = seed_investigation(
                    conn, service_id, at, verification=verification
                )
                conn.execute(
                    "INSERT INTO roottrail.delivery_attempt (id, investigation_id, rca_version, "
                    "channel_type, channel_ref, posting_mode_at_delivery, attempt_no, status, "
                    "external_post_id, delivered_at) VALUES (%s, %s, 1, 'MATTERMOST', 'chan', "
                    "%s, 1, 'DELIVERED', 'post', %s)",
                    (uuid.uuid4(), investigation_id, mode, at),
                )
                conn.execute(
                    "INSERT INTO roottrail.grade (id, investigation_id, verdict, "
                    "actual_root_cause, grader, channel, created_at) "
                    "VALUES (%s, %s, %s, %s, 'grader', 'WEB', %s)",
                    (
                        uuid.uuid4(),
                        investigation_id,
                        verdict,
                        None if verdict == "CORRECT" else "something else",
                        at + timedelta(hours=1),
                    ),
                )
                ids.append(investigation_id)
        return ids


def seed_investigation(
    conn: Any, service_id: str, at: datetime, *, verification: str = "VERIFIED"
) -> uuid.UUID:
    """A COMPLETED investigation with RCA version 1 (never left RUNNING or QUEUED)."""
    investigation_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO roottrail.investigation (id, service_id, status, outcome, "
        "verification_status, excluded_from_accuracy, severity_rank, group_opened_at, "
        "first_alert_at, started_at, completed_at, usage) "
        "VALUES (%s, %s, 'COMPLETED', 'RCA', %s, %s, 2, %s, %s, %s, %s, %s)",
        (
            investigation_id,
            service_id,
            verification,
            verification.startswith("UNVERIFIED"),
            at,
            at,
            at,
            at + timedelta(minutes=5),
            json.dumps({"wall_clock_ms": 1000, "tool_calls": 2}),
        ),
    )
    for version in (1, 2):
        conn.execute(
            "INSERT INTO roottrail.rca_report (investigation_id, version, outcome, "
            "rendered_markdown, rendered_json) VALUES (%s, %s, 'RCA', 'md', '{}')",
            (investigation_id, version),
        )
    return investigation_id


def service_body(*, incident: str | None = INCIDENT_CHANNEL) -> dict[str, Any]:
    key = f"pm-{uuid.uuid4().hex[:10]}"
    return {
        "key": key,
        "displayName": "Posting mode demo",
        "postingMode": "SHADOW",
        "shadowChannel": SHADOW_CHANNEL,
        "incidentChannel": incident,
        "dataSources": [
            {
                "kind": "METRICS",
                "connectorType": "prometheus",
                "connectionRef": "prom",
                "scope": {
                    "required_matchers": [{"label": "namespace", "op": "=", "value": "demo"}]
                },
            },
            {
                "kind": "LOGS",
                "connectorType": "elasticsearch",
                "connectionRef": "logs",
                "scope": {"index_patterns": ["podinfo-logs-*"]},
            },
        ],
        "routingRules": [
            {"priority": 10, "matchers": [{"label": "service", "op": "=", "value": key}]}
        ],
        "budget": {"maxTokens": 60000, "maxToolCalls": 20},
        "owningGroups": ["team-a"],
        "enabled": True,
    }


def gate_settings(**gate: Any) -> Settings:
    return Settings.model_validate(
        {"ROOTTRAIL_PROFILE": "test", "posting_mode": {"assist_gate": gate}}
    )


def make_gate_api_fixture(**thresholds: Any) -> Any:
    @pytest.fixture
    async def fixture(
        app_engine: AsyncEngine, postgres: RoottrailPostgres
    ) -> AsyncIterator[GateApi]:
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
        posting_modes = build_posting_modes(
            gate_settings(**thresholds), app_engine, sessions, redactor, clock=clock
        )
        resources = ApiResources(
            security=SecurityServices(
                session_store=store,
                lifetimes=LIFETIMES,
                role_mapper=RoleMapper.from_settings(SECURITY),
                access_policy=GroupServiceAccessPolicy(
                    app_engine, platform_operator_group="platform"
                ),
                service_keys=PostgresServiceKeyLookup(app_engine),
                oidc=None,
                cookies=PLAIN_COOKIES,
            ),
            health=HealthRegistry(),
            service_catalog=catalog,
            posting_modes=posting_modes,
        )
        app = create_app(resources)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url=BASE_URL
        ) as client:
            yield GateApi(
                client=client,
                store=store,
                catalog=catalog,
                posting_modes=posting_modes,
                postgres=postgres,
            )

    return fixture


gate_api = make_gate_api_fixture()
"""Default thresholds: 0.50 top-1 accuracy over at least 20 graded RCAs in 90 days."""

lenient_gate_api = make_gate_api_fixture(min_top1_accuracy=Decimal(0), min_graded=1)
"""A gate met by one graded shadow-mode RCA (test profile), for the delivery tests."""
