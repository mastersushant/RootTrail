"""T103: webhook hardening of the intake routes against Postgres (FR-041, US7-7, quickstart V18).

- A wrong token is 401 with a `WEBHOOK_AUTH_REJECTED` audit event (reason `TOKEN_INVALID`).
- A caller outside the source's `allowed-cidrs` (its address taken from the trusted Ingress hop of
  `X-Forwarded-For`, read only from a peer in `trusted-proxy-cidrs`; addresses further left are
  client-supplied and ignored) is 401, the same answer as an unknown source name (security review
  L3), with a `WEBHOOK_AUTH_REJECTED` event (`SOURCE_NOT_ALLOWED`), de-duplicated to one event per
  caller network (/24, /64) and reason per minute. Intake never writes `CALLBACK_REJECTED`.
- Above 10 requests/s (burst 50) a source gets 429 with `Retry-After`, counted in the
  `roottrail.intake.rate_limited` metric and not audited.
- A service whose hourly cap is reached gets its new alerts recorded as `CAPPED`, in a
  `NOT_INVESTIGATED` (`CAPPED`) investigation that is never queued.
"""

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx
import psycopg.rows
import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader, MetricsData, Sum
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.intake import IntakeEndpoints, IntakeMetrics
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config.alert_sources import AlertSourceSettings
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.csrf import CSRF_HEADER
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, Identity, SessionLifetimes
from roottrail_app.security.source_rate_limiter import SourceRateLimiter
from roottrail_app.security.webhook_guard import RejectionAuditor, WebhookGuard, sql_audit_writer
from roottrail_app.testing.postgres import RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import Severity
from roottrail_domain.ports import RoleOnlyServiceAccessPolicy
from roottrail_investigation.catalog import ServiceCatalogService
from roottrail_investigation.correlation import AlertGrouper, Placement
from roottrail_investigation.intake import (
    AlertIntakeService,
    AlertmanagerNormaliser,
    GrafanaNormaliser,
    SourcePolicy,
    sql_intake_unit_of_work,
)
from roottrail_investigation.intake.intake_store import SqlIntakeStore
from roottrail_safety.budget import BudgetSettings
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import AuditEventStore

pytestmark = pytest.mark.integration

T0: Final = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
TOKEN: Final = "hardening-token-0123456789"  # noqa: S105 - test-only token
ALLOWED: Final = "10.20.0.0/16"
INSIDE: Final = "10.20.3.4"
LIFETIMES: Final = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)
SECURITY: Final = SecuritySettings(
    roles=RoleGroupSettings(viewer=("team-a",), operator=("ops",), auditor=("security",)),
    platform_operator_group="platform",
)


@dataclass
class Hardened:
    client: httpx.AsyncClient
    source: str
    clock: FixedClock
    reader: InMemoryMetricReader
    store: InMemorySessionStore
    csrf: dict[str, str] = field(default_factory=dict[str, str])

    @property
    def url(self) -> str:
        return f"/api/v1/intake/alertmanager?source={self.source}"

    async def post(
        self, *, address: str = INSIDE, token: str = TOKEN, body: object = None
    ) -> httpx.Response:
        return await self.client.post(
            self.url,
            json=body if body is not None else notification(f"svc-{uuid.uuid4().hex[:8]}"),
            headers={
                "Authorization": f"Bearer {token}",
                # A client-supplied entry first, then the address the Ingress appended.
                "X-Forwarded-For": f"10.20.9.9, {address}",
            },
        )

    async def onboard(self, service: str, *, cap: int = 20) -> str:
        created = await self.store.create_session(
            Identity(subject="alice", display_name="Alice", groups=("ops", "platform")), None
        )
        self.client.cookies.set(PLAIN_COOKIES.session, created.session_id)
        self.client.cookies.set(PLAIN_COOKIES.csrf, created.csrf_token)
        response = await self.client.post(
            "/api/v1/services",
            json=service_body(service, cap),
            headers={CSRF_HEADER: created.csrf_token},
        )
        assert response.status_code == 201, response.text
        return str(response.json()["id"])


def service_body(service: str, cap: int) -> dict[str, Any]:
    return {
        "key": service,
        "displayName": service,
        "postingMode": "SHADOW",
        "shadowChannel": "shadowchannel0000000000000",
        "dataSources": [
            {
                "kind": "METRICS",
                "connectorType": "prometheus",
                "connectionRef": "prom",
                "scope": {"required_matchers": [{"label": "service", "op": "=", "value": service}]},
            },
            {
                "kind": "LOGS",
                "connectorType": "elasticsearch",
                "connectionRef": "logs",
                "scope": {"index_patterns": ["logs-*"]},
            },
        ],
        "routingRules": [
            {"priority": 1, "matchers": [{"label": "service", "op": "=", "value": service}]}
        ],
        "budget": {"maxTokens": 40000, "maxToolCalls": 10},
        "owningGroups": ["team-a"],
        "maxInvestigationsPerHour": cap,
        "enabled": True,
    }


def notification(service: str, fingerprint: str | None = None) -> dict[str, Any]:
    return {
        "version": "4",
        "status": "firing",
        "alerts": [
            {
                "status": "firing",
                "labels": {"alertname": "HighErrorRate", "service": service, "severity": "high"},
                "startsAt": "2026-12-10T09:00:00Z",
                "fingerprint": fingerprint or uuid.uuid4().hex[:16],
            }
        ],
    }


@pytest.fixture
async def hardened(app_engine: AsyncEngine) -> AsyncIterator[Hardened]:
    source = f"am-{uuid.uuid4().hex[:10]}"  # unique per test: audit rows are told apart by it
    sources = {
        source: AlertSourceSettings.model_validate(
            {"type": "ALERTMANAGER", "token": TOKEN, "allowed-cidrs": [ALLOWED]}
        )
    }
    redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
    sessions = async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False)
    clock = FixedClock(T0)
    audit = AuditEventStore(redactor)
    reader = InMemoryMetricReader()
    meter = MeterProvider(metric_readers=[reader]).get_meter("test")
    store = InMemorySessionStore(LIFETIMES)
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
        service_catalog=ServiceCatalogService(
            sessions,
            audit,
            clock,
            budget=BudgetSettings(),
            connections={"prom": "prometheus", "logs": "elasticsearch"},
        ),
        intake=IntakeEndpoints(
            sources=sources,
            alertmanager=AlertmanagerNormaliser(redactor, clock),
            grafana=GrafanaNormaliser(redactor, clock),
            intake=AlertIntakeService(sql_intake_unit_of_work(sessions, audit), clock),
            policies={source: SourcePolicy(100)},
            guard=WebhookGuard(
                sources,
                RejectionAuditor(sql_audit_writer(sessions, audit), clock),
                trusted_proxy_hops=1,
                trusted_proxy_cidrs=["127.0.0.0/8"],  # the ASGI test client's peer: the Ingress
            ),
            # Frozen time: the bucket never refills during the test.
            rate_limiter=SourceRateLimiter(
                {source: sources[source].rate_limit}, monotonic=lambda: 0.0, meter=meter
            ),
            metrics=IntakeMetrics.create(meter),
        ),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(resources)), base_url="http://roottrail.test"
    ) as client:
        yield Hardened(client, source, clock, reader, store)


def rows(postgres: RoottrailPostgres, sql: str, *params: object) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)  # pyright: ignore[reportArgumentType]
        return list(cur.fetchall())


def age_groups(postgres: RoottrailPostgres, service_key: str) -> None:
    """Move the service's groups out of its correlation window (T159), so the next alert opens a
    new group instead of joining one."""
    rows(
        postgres,
        "UPDATE roottrail.investigation i SET group_opened_at = group_opened_at - interval '1 day' "
        "FROM roottrail.service s WHERE s.id = i.service_id AND s.key = %s RETURNING i.id",
        service_key,
    )


def rejections(postgres: RoottrailPostgres, source: str) -> list[dict[str, Any]]:
    return rows(
        postgres,
        "SELECT target_id, after FROM roottrail.audit_event "
        "WHERE action = 'WEBHOOK_AUTH_REJECTED' AND actor = %s ORDER BY occurred_at",
        source,
    )


def counter(reader: InMemoryMetricReader, name: str) -> dict[str, int]:
    """Counter value per first attribute value."""
    data: MetricsData | None = reader.get_metrics_data()
    totals: dict[str, int] = {}
    for resource in data.resource_metrics if data else ():
        for scope in resource.scope_metrics:
            for metric in scope.metrics:
                if metric.name != name or not isinstance(metric.data, Sum):
                    continue
                for point in metric.data.data_points:
                    key = str(next(iter((point.attributes or {}).values()), ""))
                    totals[key] = totals.get(key, 0) + int(point.value)
    return totals


def callback_rejections(postgres: RoottrailPostgres) -> int:
    return len(
        rows(postgres, "SELECT 1 FROM roottrail.audit_event WHERE action = 'CALLBACK_REJECTED'")
    )


async def test_allow_listed_caller_with_the_token_is_accepted(hardened: Hardened) -> None:
    response = await hardened.post()
    assert response.status_code == 202, response.text


async def test_wrong_token_is_401_and_audited(
    hardened: Hardened, postgres: RoottrailPostgres
) -> None:
    callbacks = callback_rejections(postgres)

    response = await hardened.post(token="wrong-token")  # noqa: S106 - a wrong test token

    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.headers["content-type"].startswith("application/problem+json")
    (event,) = rejections(postgres, hardened.source)
    assert event["target_id"] == "/api/v1/intake/alertmanager"
    assert event["after"]["reason"] == "TOKEN_INVALID"
    assert event["after"]["source_instance"] == hardened.source
    assert event["after"]["caller_address"]
    assert TOKEN not in str(event)
    assert "wrong-token" not in str(event)
    assert callback_rejections(postgres) == callbacks, "intake never writes CALLBACK_REJECTED"


async def test_caller_outside_allowed_cidrs_is_401_deduplicated_per_minute(
    hardened: Hardened, postgres: RoottrailPostgres
) -> None:
    callbacks = callback_rejections(postgres)

    for _ in range(5):  # a flood from one address: one audit event per minute
        response = await hardened.post(address="192.0.2.10")
        assert response.status_code == 401
        assert response.headers["content-type"].startswith("application/problem+json")
    assert len(rejections(postgres, hardened.source)) == 1

    assert (await hardened.post(address="192.0.2.11")).status_code == 401  # same /24: deduped
    assert (await hardened.post(address="198.51.100.11")).status_code == 401  # another network
    # Outside the allow-list the token is never compared: still SOURCE_NOT_ALLOWED, deduplicated.
    assert (await hardened.post(address="192.0.2.10", token="nope")).status_code == 401  # noqa: S106
    hardened.clock.set(T0 + timedelta(seconds=61))
    assert (await hardened.post(address="192.0.2.10")).status_code == 401  # the next minute

    events = rejections(postgres, hardened.source)
    assert [e["after"]["reason"] for e in events] == ["SOURCE_NOT_ALLOWED"] * 3
    assert len({e["after"]["caller_address"] for e in events}) == 2
    assert callback_rejections(postgres) == callbacks


async def test_only_the_trusted_hop_counts(hardened: Hardened) -> None:
    """An allow-listed address supplied by the client (left of the Ingress hop) is ignored."""
    spoofed = await hardened.client.post(
        hardened.url,
        json=notification("svc-spoof"),
        headers={"Authorization": f"Bearer {TOKEN}", "X-Forwarded-For": f"{INSIDE}, 192.0.2.50"},
    )
    assert spoofed.status_code == 401
    missing = await hardened.client.post(
        hardened.url, json=notification("svc-none"), headers={"Authorization": f"Bearer {TOKEN}"}
    )
    assert missing.status_code == 401, "no trusted hop: no caller address, fail closed"


async def test_off_list_callers_cannot_tell_configured_source_names(hardened: Hardened) -> None:
    """Security review L3: a configured name and an unknown one get the same 401 off the list."""
    known = await hardened.post(address="192.0.2.10")
    unknown = await hardened.client.post(
        "/api/v1/intake/alertmanager?source=no-such-source",
        json=notification("svc-x"),
        headers={"Authorization": f"Bearer {TOKEN}", "X-Forwarded-For": "192.0.2.10"},
    )
    assert known.status_code == unknown.status_code == 401
    assert known.headers["www-authenticate"] == unknown.headers["www-authenticate"]
    assert {k: v for k, v in known.json().items() if k != "instance"} == {
        k: v for k, v in unknown.json().items() if k != "instance"
    }


async def test_rate_limit_is_429_with_retry_after_and_not_audited(
    hardened: Hardened, postgres: RoottrailPostgres
) -> None:
    malformed = {"version": "4", "status": "firing"}  # 400 after the rate limit: no DB work
    statuses = [(await hardened.post(body=malformed)).status_code for _ in range(50)]
    assert statuses == [400] * 50, "burst 50"

    limited = await hardened.post()
    assert limited.status_code == 429
    assert limited.headers["retry-after"] == "1"
    assert limited.headers["content-type"].startswith("application/problem+json")
    assert counter(hardened.reader, "roottrail.intake.rate_limited") == {hardened.source: 1}
    assert rejections(postgres, hardened.source) == [], "429s are counted, not audited"


async def test_hourly_cap_gives_capped_alerts(
    hardened: Hardened, postgres: RoottrailPostgres
) -> None:
    service = f"capped-{uuid.uuid4().hex[:8]}"
    await hardened.onboard(service, cap=2)

    dispositions: list[str] = []
    for _ in range(3):  # three unrelated notifications, each outside the correlation window
        age_groups(postgres, service)
        response = await hardened.post(body=notification(service))
        assert response.status_code == 202, response.text
        dispositions.extend(a["disposition"] for a in response.json()["alerts"])

    assert dispositions == ["INVESTIGATED", "INVESTIGATED", "CAPPED"]
    capped = rows(
        postgres,
        "SELECT a.investigation_id, i.status, i.not_investigated_reason, i.queued_at "
        "FROM roottrail.alert a JOIN roottrail.service s ON s.id = a.service_id "
        "JOIN roottrail.investigation i ON i.id = a.investigation_id "
        "WHERE s.key = %s AND a.intake_disposition = 'CAPPED'",
        service,
    )
    assert len(capped) == 1, "recorded and correlated"
    assert capped[0]["status"] == "NOT_INVESTIGATED"
    assert capped[0]["not_investigated_reason"] == "CAPPED"
    assert capped[0]["queued_at"] is None


async def test_capped_group_is_stored_not_investigated(
    hardened: Hardened, app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    """The grouper over the SQL store: cap read under the service lock, RECEIVED ->
    NOT_INVESTIGATED with the reason, queued_at null, and it does not count toward the cap."""
    service = f"grouped-{uuid.uuid4().hex[:8]}"
    service_id = uuid.UUID(await hardened.onboard(service, cap=1))
    sessions = async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False)

    placements: list[Placement] = []
    for _ in range(3):
        age_groups(postgres, service)  # each opens its own group
        async with sessions() as session, session.begin():
            store = SqlIntakeStore(session)
            await store.lock_service(service_id)
            batch = AlertGrouper().new_batch(datetime.now(UTC))
            placements.append(await batch.place(store, service_id, Severity.HIGH, T0))

    assert [p.disposition.value for p in placements] == ["INVESTIGATED", "CAPPED", "CAPPED"]
    stored = rows(
        postgres,
        "SELECT status, not_investigated_reason, queued_at FROM roottrail.investigation "
        "WHERE service_id = %s ORDER BY group_opened_at, id",
        service_id,
    )
    assert [(r["status"], r["not_investigated_reason"]) for r in stored] == [
        ("QUEUED", None),
        ("NOT_INVESTIGATED", "CAPPED"),
        ("NOT_INVESTIGATED", "CAPPED"),
    ]
    assert stored[0]["queued_at"] is not None
    assert all(r["queued_at"] is None for r in stored[1:])
