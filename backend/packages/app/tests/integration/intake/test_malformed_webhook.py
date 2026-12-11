"""T103a: malformed webhook bodies from an authenticated, allow-listed source (FR-001, FR-041).

Invalid JSON, a body violating `AlertmanagerWebhook` / `GrafanaWebhook` (missing `alerts`,
`labels` or `startsAt`, wrong `status`), more than 1000 alerts, an unknown Alertmanager payload
version and a body above the size limit get a 400 or 413 RFC 7807 problem. Nothing is recorded
(no `alert` or `investigation` row) and nothing is audited (no `WEBHOOK_AUTH_REJECTED` or any other
event: the caller authenticated); the rejection is a structured log line and increments
`roottrail.intake.rejected{reason}`. A valid payload right after is accepted (spec edge cases).
"""

import copy
import json
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import timedelta
from typing import Any, Final

import httpx
import psycopg.rows
import pytest
import structlog.testing
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, MetricsData, Sum
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.intake import IntakeEndpoints, IntakeMetrics
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config.alert_sources import AlertSourceSettings
from roottrail_app.config.security_settings import SecuritySettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, SessionLifetimes
from roottrail_app.security.source_rate_limiter import SourceRateLimiter
from roottrail_app.security.webhook_guard import RejectionAuditor, WebhookGuard, sql_audit_writer
from roottrail_app.testing.postgres import RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_domain.clock import SystemClock
from roottrail_domain.ports import RoleOnlyServiceAccessPolicy
from roottrail_investigation.intake import (
    AlertIntakeService,
    AlertmanagerNormaliser,
    GrafanaNormaliser,
    SourcePolicy,
    sql_intake_unit_of_work,
)
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import AuditEventStore

pytestmark = pytest.mark.integration

TOKEN: Final = "malformed-token-0123456789"  # noqa: S105 - test-only token
ADDRESS: Final = "10.30.1.2"
BODY_LIMIT: Final = 256 * 1024
LIFETIMES: Final = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)


@dataclass
class Intake:
    client: httpx.AsyncClient
    reader: InMemoryMetricReader
    alertmanager: str
    grafana: str

    async def post(self, url: str, content: bytes) -> httpx.Response:
        return await self.client.post(
            url,
            content=content,
            headers={
                "Authorization": f"Bearer {TOKEN}",
                "Content-Type": "application/json",
                "X-Forwarded-For": ADDRESS,
            },
        )


@pytest.fixture
async def intake(app_engine: AsyncEngine) -> AsyncIterator[Intake]:
    suffix = uuid.uuid4().hex[:8]
    am, grafana = f"am-{suffix}", f"grafana-{suffix}"
    sources = {
        name: AlertSourceSettings.model_validate(
            {"type": kind, "token": TOKEN, "allowed-cidrs": ["10.30.0.0/16"]}
        )
        for name, kind in ((am, "ALERTMANAGER"), (grafana, "GRAFANA"))
    }
    redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
    sessions = async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False)
    clock = SystemClock()
    audit = AuditEventStore(redactor)
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("test")
    resources = ApiResources(
        security=SecurityServices(
            session_store=InMemorySessionStore(LIFETIMES),
            lifetimes=LIFETIMES,
            role_mapper=RoleMapper.from_settings(SecuritySettings()),
            access_policy=RoleOnlyServiceAccessPolicy(),
            service_keys=PostgresServiceKeyLookup(app_engine),
            oidc=None,
            cookies=PLAIN_COOKIES,
        ),
        health=HealthRegistry(),
        intake=IntakeEndpoints(
            sources=sources,
            alertmanager=AlertmanagerNormaliser(redactor, clock),
            grafana=GrafanaNormaliser(redactor, clock),
            intake=AlertIntakeService(sql_intake_unit_of_work(sessions, audit), clock),
            policies={name: SourcePolicy(100) for name in sources},
            max_body_bytes=BODY_LIMIT,
            guard=WebhookGuard(
                sources,
                RejectionAuditor(sql_audit_writer(sessions, audit), clock),
                trusted_proxy_cidrs=["127.0.0.0/8"],  # the ASGI test client plays the Ingress
            ),
            rate_limiter=SourceRateLimiter({n: s.rate_limit for n, s in sources.items()}),
            metrics=IntakeMetrics.create(meter),
        ),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(resources)), base_url="http://roottrail.test"
    ) as client:
        yield Intake(
            client,
            reader,
            f"/api/v1/intake/alertmanager?source={am}",
            f"/api/v1/intake/grafana?source={grafana}",
        )


MARKER: Final = f"malformed-{uuid.uuid4().hex[:8]}"
"""The `service` label of every alert sent here; no row may carry it."""


def alert(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "status": "firing",
        "labels": {"alertname": "HighErrorRate", "service": MARKER},
        "startsAt": "2026-12-10T09:00:00Z",
        "fingerprint": uuid.uuid4().hex[:16],
    }
    base.update(overrides)
    return base


def alertmanager(**overrides: Any) -> dict[str, Any]:
    body: dict[str, Any] = {"version": "4", "status": "firing", "alerts": [alert()]}
    body.update(overrides)
    return body


def without(body: dict[str, Any], *path: str | int) -> dict[str, Any]:
    broken = copy.deepcopy(body)
    target: Any = broken
    for step in path[:-1]:
        target = target[step]
    del target[path[-1]]
    return broken


def dump(body: object) -> bytes:
    return json.dumps(body).encode()


AM_CASES: Final[dict[str, bytes]] = {
    "invalid JSON": b'{"version": "4", "alerts": [',
    "not an object": b"[]",
    "missing alerts": dump(without(alertmanager(), "alerts")),
    "missing labels": dump(without(alertmanager(), "alerts", 0, "labels")),
    "missing startsAt": dump(without(alertmanager(), "alerts", 0, "startsAt")),
    "wrong status": dump(alertmanager(status="burning")),
    "wrong alert status": dump(alertmanager(alerts=[alert(status="pending")])),
    "labels not strings": dump(alertmanager(alerts=[alert(labels={"service": 1})])),
    "more than 1000 alerts": dump(alertmanager(alerts=[alert() for _ in range(1001)])),
    "unknown version": dump(alertmanager(version="3")),
}
GRAFANA_CASES: Final[dict[str, bytes]] = {
    "invalid JSON": b"{",
    "missing alerts": dump({"status": "firing"}),
    "alerts not a list": dump({"status": "firing", "alerts": {"a": 1}}),
    "more than 1000 alerts": dump({"status": "firing", "alerts": [alert() for _ in range(1001)]}),
}


def rows(postgres: RoottrailPostgres, sql: str, *params: object) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)  # pyright: ignore[reportArgumentType]
        return list(cur.fetchall())


def audit_count(postgres: RoottrailPostgres) -> int:
    return int(rows(postgres, "SELECT count(*) AS n FROM roottrail.audit_event")[0]["n"])


def rejected(reader: InMemoryMetricReader) -> dict[str, int]:
    data: MetricsData | None = reader.get_metrics_data()
    totals: dict[str, int] = {}
    for resource in data.resource_metrics if data else ():
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                if metric.name != "roottrail.intake.rejected" or not isinstance(metric.data, Sum):
                    continue
                for point in metric.data.data_points:
                    reason = str((point.attributes or {}).get("reason"))
                    totals[reason] = totals.get(reason, 0) + int(point.value)
    return totals


def assert_nothing_recorded(postgres: RoottrailPostgres) -> None:
    assert (
        rows(postgres, "SELECT 1 FROM roottrail.alert WHERE labels ->> 'service' = %s", MARKER)
        == []
    )
    assert (
        rows(
            postgres,
            "SELECT 1 FROM roottrail.investigation i JOIN roottrail.service s "
            "ON s.id = i.service_id WHERE s.key = %s",
            MARKER,
        )
        == []
    )


@pytest.mark.parametrize("case", sorted(AM_CASES))
async def test_malformed_alertmanager_body_is_400(
    intake: Intake, postgres: RoottrailPostgres, case: str
) -> None:
    await check_rejected(intake, postgres, intake.alertmanager, AM_CASES[case], 400)


@pytest.mark.parametrize("case", sorted(GRAFANA_CASES))
async def test_malformed_grafana_body_is_400(
    intake: Intake, postgres: RoottrailPostgres, case: str
) -> None:
    await check_rejected(intake, postgres, intake.grafana, GRAFANA_CASES[case], 400)


async def test_body_above_the_size_limit_is_413(
    intake: Intake, postgres: RoottrailPostgres
) -> None:
    oversized = dump(alertmanager(padding="x" * BODY_LIMIT))
    await check_rejected(intake, postgres, intake.alertmanager, oversized, 413)


async def check_rejected(
    intake: Intake, postgres: RoottrailPostgres, url: str, body: bytes, status: int
) -> None:
    audited = audit_count(postgres)
    reason = "INVALID_PAYLOAD" if status == 400 else "PAYLOAD_TOO_LARGE"

    with structlog.testing.capture_logs() as logs:
        response = await intake.post(url, body)

    assert response.status_code == status, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    problem = response.json()
    assert problem["status"] == status
    assert {"type", "title"} <= problem.keys()
    assert MARKER not in response.text, "the problem never echoes the payload"
    assert_nothing_recorded(postgres)
    assert audit_count(postgres) == audited, "malformed bodies are not audited"
    assert [entry["reason"] for entry in logs if entry["event"] == "intake_payload_rejected"] == [
        reason
    ]
    assert rejected(intake.reader) == {reason: 1}

    valid = alert(labels={"alertname": "HighErrorRate", "service": f"ok-{uuid.uuid4().hex[:8]}"})
    accepted = await intake.post(intake.alertmanager, dump(alertmanager(alerts=[valid])))
    assert accepted.status_code == 202, accepted.text
    assert [a["disposition"] for a in accepted.json()["alerts"]] == ["NOT_ONBOARDED"]
