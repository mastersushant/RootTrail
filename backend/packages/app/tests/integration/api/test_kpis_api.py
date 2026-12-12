"""T144: `GET /api/v1/kpis` (FR-031, FR-040): inclusive UTC days, scoped by the caller's services.

- `from`/`to` are dates read as whole UTC days, both included;
- `perService` holds the caller's visible services keyed by service key, `overall` aggregates
  only those; a viewer of `team-a` never sees `team-b`'s service, even when filtering for it;
- `firstAckBySource` has every acknowledgement source plus `UNACKNOWLEDGED`;
- `to` before `from` and missing dates answer 400; no session answers 401.
"""

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.api.kpis import KpiEndpoint
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.group_service_access_policy import GroupServiceAccessPolicy
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, Identity, SessionLifetimes
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_knowledge.kpi import KpiQueries

pytestmark = pytest.mark.integration

LIFETIMES: Final = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)
SECURITY: Final = SecuritySettings(
    roles=RoleGroupSettings(viewer=("team-a", "team-b"), operator=("ops",), auditor=("security",)),
    platform_operator_group="platform",
)


@dataclass
class Seed:
    day: datetime
    key_a: str
    key_b: str


def _service(conn: Any, key: str, group: str) -> uuid.UUID:
    service_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
        "budget_max_tokens, budget_max_tool_calls, owning_groups) "
        "VALUES (%s, %s, 'S', 'chan', 30000, 10, %s)",
        (service_id, key, [group]),
    )
    return service_id


def _alert(conn: Any, service_id: uuid.UUID, at: datetime, ack_source: str | None) -> None:
    investigation_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO roottrail.investigation (id, service_id, status, outcome, severity_rank, "
        "group_opened_at, first_alert_at, started_at, completed_at) "
        "VALUES (%s, %s, 'COMPLETED', 'INSUFFICIENT_EVIDENCE', 2, %s, %s, %s, %s)",
        (investigation_id, service_id, at, at, at, at),
    )
    conn.execute(
        "INSERT INTO roottrail.alert (id, alert_key, source_type, source_instance, "
        "investigation_id, service_id, name, severity, severity_rank, status, starts_at, "
        "first_received_at, last_seen_at, dedup_open, membership, intake_disposition, "
        "acknowledged_at, ack_source) VALUES (%s, %s, 'ALERTMANAGER', 'am', %s, %s, 'A', 'HIGH', "
        "2, 'FIRING', %s, %s, %s, false, 'PRIMARY', 'INVESTIGATED', %s, %s)",
        (
            uuid.uuid4(),
            uuid.uuid4().hex * 2,
            investigation_id,
            service_id,
            at,
            at,
            at,
            at + timedelta(minutes=1) if ack_source else None,
            ack_source,
        ),
    )


@pytest.fixture
def seed(postgres: RoottrailPostgres) -> Seed:
    day = datetime(2600, 1, 1, tzinfo=UTC) + timedelta(days=uuid.uuid4().int % 100_000)
    suffix = uuid.uuid4().hex[:10]
    s = Seed(day, f"kpi-a-{suffix}", f"kpi-b-{suffix}")
    with postgres.connect(DbRole.APP) as conn:
        a = _service(conn, s.key_a, "team-a")
        b = _service(conn, s.key_b, "team-b")
        _alert(conn, a, day + timedelta(hours=23, minutes=59), "ROOTTRAIL_ACTION")  # end of `to`
        _alert(conn, a, day + timedelta(days=1), None)  # the next day: outside
        _alert(conn, b, day + timedelta(hours=1), None)
    return s


@dataclass
class Client:
    http: httpx.AsyncClient
    store: InMemorySessionStore

    async def login(self, *groups: str) -> None:
        created = await self.store.create_session(
            Identity(subject="vic", display_name="Vic", groups=tuple(groups)), None
        )
        self.http.cookies.set(PLAIN_COOKIES.session, created.session_id)


@pytest.fixture
async def client(app_engine: AsyncEngine) -> AsyncIterator[Client]:
    store = InMemorySessionStore(LIFETIMES)
    resources = ApiResources(
        security=SecurityServices(
            session_store=store,
            lifetimes=LIFETIMES,
            role_mapper=RoleMapper.from_settings(SECURITY),
            access_policy=GroupServiceAccessPolicy(app_engine, platform_operator_group="platform"),
            service_keys=PostgresServiceKeyLookup(app_engine),
            oidc=None,
            cookies=PLAIN_COOKIES,
        ),
        health=HealthRegistry(),
        kpi_endpoint=KpiEndpoint(KpiQueries(app_engine)),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(resources)), base_url="http://rt.test"
    ) as http:
        yield Client(http, store)


async def test_kpis_for_a_viewer_cover_only_their_services(client: Client, seed: Seed) -> None:
    await client.login("team-a")
    day = seed.day.date().isoformat()
    response = await client.http.get("/api/v1/kpis", params={"from": day, "to": day})
    assert response.status_code == 200, response.text
    body = response.json()
    assert seed.key_b not in body["perService"]
    mine = body["perService"][seed.key_a]
    assert mine["alerts"] == 1
    assert mine["firstAckBySource"] == {
        "ALERTMANAGER_SILENCE": 0,
        "MATTERMOST_ACKNOWLEDGE": 0,
        "ROOTTRAIL_ACTION": 1,
        "UNACKNOWLEDGED": 0,
    }
    assert mine["top1Accuracy"] is None
    assert mine["stormWindows"] == 0
    assert "gradingRateWithin7Days" in mine
    # Only team-a services are visible, so overall counts only their alerts of that day.
    assert body["overall"]["alerts"] == sum(s["alerts"] for s in body["perService"].values())

    filtered = await client.http.get(
        "/api/v1/kpis", params={"from": day, "to": day, "service": [seed.key_b]}
    )
    assert filtered.status_code == 200
    assert filtered.json()["perService"] == {}
    assert filtered.json()["overall"]["alerts"] == 0

    two_days = (seed.day + timedelta(days=1)).date().isoformat()
    wider = await client.http.get(
        "/api/v1/kpis", params={"from": day, "to": two_days, "service": [seed.key_a]}
    )
    assert wider.json()["perService"][seed.key_a]["alerts"] == 2


async def test_kpi_request_errors(client: Client, seed: Seed) -> None:
    day = seed.day.date()
    unauthenticated = await client.http.get(
        "/api/v1/kpis", params={"from": day.isoformat(), "to": day.isoformat()}
    )
    assert unauthenticated.status_code == 401
    await client.login("security")
    backwards = await client.http.get(
        "/api/v1/kpis",
        params={"from": day.isoformat(), "to": (day - timedelta(days=1)).isoformat()},
    )
    assert backwards.status_code == 400
    missing = await client.http.get("/api/v1/kpis", params={"from": day.isoformat()})
    assert missing.status_code == 400
