"""T187: intake p95 < 300 ms and investigation list p95 < 1 s at 100k seeded investigations.

Own Postgres container (see conftest.py). Twenty services are onboarded through the real
`ServiceCatalogService`; then 100,000 investigations spread over the last year (mostly
`COMPLETED`, some `NOT_INVESTIGATED`, `FAILED` and `HALTED`), one primary alert each, and a grade
on every 20th completed one are bulk-inserted server-side (`INSERT ... SELECT generate_series`, no
ORM loop), followed by `ANALYZE`. Requests go through the real FastAPI app (ASGI, in process):

- **Intake**: Alertmanager webhooks with new alerts (each opens or joins an alert group) and
  re-sends of those alerts (deduplication), round-robin over the services.
- **List**: `GET /api/v1/investigations` as an all-services operator and as a group-scoped viewer,
  unfiltered and with the service, status, outcome, grade and time-range filters, and page 2 via
  the cursor.

The p50/p95 per variant are printed and written to `reports/perf/list_and_intake.json`.
"""

import asyncio
import json
import math
import time
import uuid
from collections.abc import AsyncIterator, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from roottrail_app.api.intake import IntakeEndpoints
from roottrail_app.api.investigations import build_investigation_endpoints
from roottrail_app.api.services import ServiceWriteBody, to_definition
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config.alert_sources import AlertSourceSettings
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.group_service_access_policy import GroupServiceAccessPolicy
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, Identity, SessionLifetimes
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres, selector_event_loop_factory
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_domain.clock import SystemClock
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
from roottrail_safety.trace import SYSTEM_ACTOR, AuditEventStore

pytestmark = pytest.mark.integration

INVESTIGATIONS: Final = 100_000
SERVICES: Final = 20
INTAKE_P95_MS: Final = 300.0
LIST_P95_MS: Final = 1000.0
INTAKE_REQUESTS: Final = 200
LIST_REPEATS: Final = 20
WARM_UP: Final = 5

AM_TOKEN: Final = "am-perf-token-0123456789"  # noqa: S105 - test-only token
AM_URL: Final = "/api/v1/intake/alertmanager?source=perf-alertmanager"
REPORT: Final = Path(__file__).resolve().parents[5] / "reports" / "perf" / "list_and_intake.json"
LIFETIMES: Final = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)
SECURITY: Final = SecuritySettings(
    roles=RoleGroupSettings(
        viewer=("team-0", "team-1", "team-2", "team-3"), operator=("ops",), auditor=("security",)
    ),
    platform_operator_group="platform",
)
CONNECTIONS: Final = {"prom": "prometheus", "logs": "elasticsearch"}


def percentile(samples: Sequence[float], pct: float) -> float:
    """Nearest-rank percentile (`pct` in 0..100) of a non-empty sample."""
    ordered = sorted(samples)
    return ordered[max(1, math.ceil(pct / 100 * len(ordered))) - 1]


def service_key(n: int) -> str:
    return f"perf-svc-{n:02d}"


def service_body(n: int) -> ServiceWriteBody:
    key = service_key(n)
    return ServiceWriteBody.model_validate(
        {
            "key": key,
            "displayName": key,
            "postingMode": "SHADOW",
            "shadowChannel": "perfshadowchannel000000000",
            "dataSources": [
                {
                    "kind": "METRICS",
                    "connectorType": "prometheus",
                    "connectionRef": "prom",
                    "scope": {"required_matchers": [{"label": "service", "op": "=", "value": key}]},
                },
                {
                    "kind": "LOGS",
                    "connectorType": "elasticsearch",
                    "connectionRef": "logs",
                    "scope": {"index_patterns": ["logs-*"]},
                },
            ],
            "routingRules": [
                {"priority": 1, "matchers": [{"label": "service", "op": "=", "value": key}]}
            ],
            "budget": {"maxTokens": 40000, "maxToolCalls": 10},
            "owningGroups": [f"team-{n % 4}"],
            "enabled": True,
        }
    )


def catalog(sessions: async_sessionmaker[AsyncSession]) -> ServiceCatalogService:
    redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
    return ServiceCatalogService(
        sessions,
        AuditEventStore(redactor),
        SystemClock(),
        budget=BudgetSettings(),
        connections=CONNECTIONS,
    )


async def _onboard(postgres: RoottrailPostgres) -> None:
    engine = postgres.engine(DbRole.APP)
    try:
        services = catalog(async_sessionmaker[AsyncSession](engine, expire_on_commit=False))
        for n in range(SERVICES):
            await services.create(
                to_definition(service_body(n)),
                actor=SYSTEM_ACTOR,
                role=None,
                platform_operator=True,
            )
    finally:
        await engine.dispose()


# Server-side bulk seed (one statement per table). Investigation n is listed n minutes * 5.25
# before "two hours ago", i.e. spread over the last year; nothing lands in the intake's last hour.
_SEED_INVESTIGATIONS: Final = """
INSERT INTO roottrail.investigation (
    id, service_id, status, outcome, not_investigated_reason, verification_status,
    severity_rank, group_opened_at, first_alert_at, queued_at, started_at, completed_at,
    usage, budget_snapshot)
SELECT md5('inv' || n)::uuid,
       svc.ids[1 + n %% %(services)s],
       CASE WHEN n %% 100 < 85 THEN 'COMPLETED' WHEN n %% 100 < 93 THEN 'NOT_INVESTIGATED'
            WHEN n %% 100 < 98 THEN 'FAILED' ELSE 'HALTED' END,
       CASE WHEN n %% 100 < 70 THEN 'RCA' WHEN n %% 100 < 85 THEN 'INSUFFICIENT_EVIDENCE'
            WHEN n %% 100 < 93 THEN NULL WHEN n %% 100 < 98 THEN 'FAILED' ELSE 'RCA' END,
       CASE WHEN n %% 100 BETWEEN 85 AND 92 THEN
            CASE WHEN n %% 2 = 0 THEN 'STOPPED' ELSE 'CAPPED' END END,
       CASE WHEN n %% 100 < 85 THEN 'VERIFIED' END,
       1 + n %% 5,
       t.at, t.at,
       CASE WHEN n %% 100 NOT BETWEEN 85 AND 92 THEN t.at + interval '2 seconds' END,
       CASE WHEN n %% 100 NOT BETWEEN 85 AND 92 THEN t.at + interval '5 seconds' END,
       CASE WHEN n %% 100 NOT BETWEEN 85 AND 92 THEN t.at + interval '4 minutes' END,
       '{"wallClockMs": 240000, "tokens": 12000, "toolCalls": 6, "rounds": 2}'::jsonb,
       '{"wallClockS": 480, "maxTokens": 40000, "maxToolCalls": 10, "maxRounds": 3}'::jsonb
  FROM generate_series(1, %(count)s) AS n
 CROSS JOIN (SELECT array_agg(id ORDER BY key) AS ids FROM roottrail.service) AS svc
 CROSS JOIN LATERAL (
     SELECT now() - interval '2 hours' - n * interval '315 seconds' AS at) AS t
"""
_SEED_ALERTS: Final = """
INSERT INTO roottrail.alert (
    id, alert_key, source_type, source_instance, source_fingerprint, investigation_id, service_id,
    name, severity, severity_rank, labels, annotations, status, starts_at, ends_at,
    first_received_at, last_seen_at, dedup_open, membership, intake_disposition)
SELECT md5('alert' || i.id::text)::uuid,
       md5('k1' || i.id::text) || md5('k2' || i.id::text),
       'ALERTMANAGER', 'perf-alertmanager', left(md5(i.id::text), 16), i.id, i.service_id,
       'HighErrorRate',
       (ARRAY['CRITICAL', 'HIGH', 'WARNING', 'INFO', 'UNKNOWN'])[i.severity_rank],
       i.severity_rank,
       jsonb_build_object('alertname', 'HighErrorRate', 'service', s.key),
       '{"summary": "error ratio above 5%%"}'::jsonb,
       'RESOLVED', i.first_alert_at, i.first_alert_at + interval '20 minutes',
       i.first_alert_at, i.first_alert_at + interval '20 minutes', false, 'PRIMARY',
       CASE WHEN i.status = 'NOT_INVESTIGATED' THEN i.not_investigated_reason
            ELSE 'INVESTIGATED' END
  FROM roottrail.investigation i JOIN roottrail.service s ON s.id = i.service_id
"""
_SEED_GRADES: Final = """
INSERT INTO roottrail.grade (
    id, investigation_id, verdict, actual_root_cause, grader, channel, created_at)
SELECT md5('grade' || i.id::text)::uuid, i.id,
       (ARRAY['CORRECT', 'PARTIALLY_CORRECT', 'WRONG'])[1 + abs(hashtext(i.id::text)) %% 3],
       'the recorded actual cause', 'perf-grader', 'WEB', i.completed_at + interval '1 hour'
  FROM roottrail.investigation i
 WHERE i.status = 'COMPLETED' AND abs(hashtext(i.id::text)) %% 20 = 0
"""


@dataclass(frozen=True, slots=True)
class Seeded:
    postgres: RoottrailPostgres
    seconds: float
    investigations: int


@pytest.fixture(scope="module")
def seeded(perf_postgres: RoottrailPostgres) -> Seeded:
    with ThreadPoolExecutor(max_workers=1) as executor:
        executor.submit(
            asyncio.run, _onboard(perf_postgres), loop_factory=selector_event_loop_factory()
        ).result()
    started = time.perf_counter()
    with perf_postgres.connect() as conn:
        params = {"count": INVESTIGATIONS, "services": SERVICES}
        conn.execute(_SEED_INVESTIGATIONS, params)  # pyright: ignore[reportArgumentType]
        conn.execute(_SEED_ALERTS.replace("%%", "%"))  # pyright: ignore[reportArgumentType]
        conn.execute(_SEED_GRADES.replace("%%", "%"))  # pyright: ignore[reportArgumentType]
        conn.execute("ANALYZE")
        row = conn.execute("SELECT count(*) FROM roottrail.investigation").fetchone()
    assert row is not None
    return Seeded(perf_postgres, time.perf_counter() - started, int(row[0]))


@dataclass
class Client:
    http: httpx.AsyncClient
    store: InMemorySessionStore

    async def login(self, *groups: str) -> None:
        created = await self.store.create_session(
            Identity(subject="perf", display_name="Perf", groups=tuple(groups)), None
        )
        self.http.cookies.set(PLAIN_COOKIES.session, created.session_id)
        self.http.cookies.set(PLAIN_COOKIES.csrf, created.csrf_token)


@pytest.fixture
async def client(seeded: Seeded) -> AsyncIterator[Client]:
    engine = seeded.postgres.engine(DbRole.APP)
    redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
    sessions = async_sessionmaker[AsyncSession](engine, expire_on_commit=False)
    clock = SystemClock()
    store = InMemorySessionStore(LIFETIMES)
    sources = {
        "perf-alertmanager": AlertSourceSettings.model_validate(
            {"type": "ALERTMANAGER", "token": AM_TOKEN}
        )
    }
    resources = ApiResources(
        security=SecurityServices(
            session_store=store,
            lifetimes=LIFETIMES,
            role_mapper=RoleMapper.from_settings(SECURITY),
            access_policy=GroupServiceAccessPolicy(engine, platform_operator_group="platform"),
            service_keys=PostgresServiceKeyLookup(engine),
            oidc=None,
            cookies=PLAIN_COOKIES,
        ),
        health=HealthRegistry(),
        intake=IntakeEndpoints(
            sources=sources,
            alertmanager=AlertmanagerNormaliser(redactor, clock),
            grafana=GrafanaNormaliser(redactor, clock),
            intake=AlertIntakeService(
                sql_intake_unit_of_work(sessions, AuditEventStore(redactor)), clock
            ),
            policies={name: SourcePolicy(10_000) for name in sources},
        ),
        investigation_endpoints=build_investigation_endpoints(engine),
    )
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=create_app(resources)), base_url="http://perf.test"
        ) as http:
            yield Client(http, store)
    finally:
        await engine.dispose()


def webhook(service: str, fingerprint: str, now: datetime) -> dict[str, Any]:
    return {
        "version": "4",
        "groupKey": f'{{}}:{{service="{service}"}}',
        "truncatedAlerts": 0,
        "status": "firing",
        "receiver": "roottrail-intake",
        "groupLabels": {"service": service},
        "commonLabels": {"service": service},
        "commonAnnotations": {},
        "externalURL": "http://alertmanager:9093",
        "alerts": [
            {
                "status": "firing",
                "labels": {
                    "alertname": f"Perf{fingerprint[:6]}",
                    "service": service,
                    "severity": "critical",
                },
                "annotations": {"summary": "error ratio above 5%"},
                "startsAt": (now - timedelta(minutes=2)).isoformat(),
                "endsAt": "0001-01-01T00:00:00Z",
                "generatorURL": "http://prometheus:9090/graph",
                "fingerprint": fingerprint,
            }
        ],
    }


def write_report(section: str, data: dict[str, Any]) -> None:
    REPORT.parent.mkdir(parents=True, exist_ok=True)
    report: dict[str, Any] = (
        json.loads(REPORT.read_text(encoding="utf-8")) if REPORT.exists() else {}
    )
    report[section] = {**data, "at": datetime.now(UTC).isoformat()}
    REPORT.write_text(json.dumps(report, indent=2), encoding="utf-8")


def summary(samples: Sequence[float]) -> dict[str, float]:
    return {
        "n": len(samples),
        "p50Ms": round(percentile(samples, 50), 1),
        "p95Ms": round(percentile(samples, 95), 1),
        "maxMs": round(max(samples), 1),
    }


async def test_intake_p95_under_300_ms(client: Client, seeded: Seeded) -> None:
    assert seeded.investigations >= INVESTIGATIONS
    headers = {"Authorization": f"Bearer {AM_TOKEN}"}
    sent: list[tuple[str, str]] = []
    samples: list[float] = []
    for i in range(WARM_UP + INTAKE_REQUESTS):
        now = datetime.now(UTC)
        if i % 4 == 3 and sent:
            service, fingerprint = sent[i % len(sent)]  # a re-send: deduplicated
        else:
            service, fingerprint = service_key(i % SERVICES), uuid.uuid4().hex[:16]
            sent.append((service, fingerprint))
        started = time.perf_counter()
        response = await client.http.post(
            AM_URL, json=webhook(service, fingerprint, now), headers=headers
        )
        elapsed = (time.perf_counter() - started) * 1000
        assert response.status_code == 202, response.text
        if i >= WARM_UP:
            samples.append(elapsed)

    stats = summary(samples)
    write_report(
        "intake",
        {**stats, "seededInvestigations": seeded.investigations, "seedSeconds": seeded.seconds},
    )
    print(f"\nT187 intake at {seeded.investigations} investigations: {stats}")  # noqa: T201
    assert stats["p95Ms"] < INTAKE_P95_MS, stats


async def test_investigation_list_p95_under_1_s(client: Client, seeded: Seeded) -> None:
    year_ago = (datetime.now(UTC) - timedelta(days=200)).isoformat()
    month = (datetime.now(UTC) - timedelta(days=170)).isoformat()
    base = "/api/v1/investigations"
    operator_variants: dict[str, dict[str, Any]] = {
        "all": {},
        "limit200": {"limit": 200},
        "service": {"service": service_key(7)},
        "status=FAILED": {"status": "FAILED"},
        "outcome=INSUFFICIENT_EVIDENCE": {"outcome": "INSUFFICIENT_EVIDENCE"},
        "grade=WRONG": {"grade": "WRONG"},
        "grade=UNGRADED": {"grade": "UNGRADED"},
        "range": {"from": year_ago, "to": month},
        "status=QUEUED": {"status": "QUEUED"},
    }
    timings: dict[str, list[float]] = {}

    async def measure(name: str, params: dict[str, Any]) -> dict[str, Any]:
        body: dict[str, Any] = {}
        for i in range(WARM_UP + LIST_REPEATS):
            started = time.perf_counter()
            response = await client.http.get(base, params=params)
            elapsed = (time.perf_counter() - started) * 1000
            assert response.status_code == 200, (name, response.text)
            body = response.json()
            if i >= WARM_UP:
                timings.setdefault(name, []).append(elapsed)
        return body

    await client.login("ops", "platform")  # sees every service
    first = await measure("all", operator_variants["all"])
    assert len(first["items"]) == 50
    assert first["nextCursor"]
    for name, params in list(operator_variants.items())[1:]:
        await measure(name, params)
    await measure("page2", {"cursor": first["nextCursor"]})
    await client.login("team-1")  # a group-scoped viewer: 5 of the 20 services
    scoped = await measure("viewer-scoped", {})
    assert scoped["items"]
    await measure("viewer-scoped grade=CORRECT", {"grade": "CORRECT"})

    stats = {name: summary(samples) for name, samples in timings.items()}
    overall = summary([s for samples in timings.values() for s in samples])
    write_report("list", {"overall": overall, "variants": stats})
    print(f"\nT187 list at {seeded.investigations} investigations: {overall}")  # noqa: T201
    for name, variant in stats.items():
        print(f"  {name}: {variant}")  # noqa: T201
    slow = {name: v for name, v in stats.items() if v["p95Ms"] >= LIST_P95_MS}
    assert not slow, slow
