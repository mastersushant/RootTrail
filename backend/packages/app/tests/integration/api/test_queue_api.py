"""T161: `GET /api/v1/queue` (FR-018, FR-040): running and queued investigations in claim order
(severity, then age), scoped to the caller's visible services, with the global concurrency limit.
"""

import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.api.queue import QueueEndpoint
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.group_service_access_policy import GroupServiceAccessPolicy
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, Identity, SessionLifetimes
from roottrail_app.testing.grading import park
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_investigation.query import InvestigationQueryRepository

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
T0: Final = datetime(2026, 12, 12, 9, 0, tzinfo=UTC)
LIMIT: Final = 7


@dataclass
class Seed:
    key_a: str
    key_b: str
    running: list[uuid.UUID]
    queued: list[uuid.UUID]
    hidden: uuid.UUID
    """Queued, of team-b's service."""


def _service(conn: Any, key: str, group: str) -> uuid.UUID:
    service_id = uuid.uuid4()
    conn.execute(
        "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
        "budget_max_tokens, budget_max_tool_calls, owning_groups) "
        "VALUES (%s, %s, 'S', 'chan', 30000, 10, %s)",
        (service_id, key, [group]),
    )
    return service_id


def _investigation(
    conn: Any, service_id: uuid.UUID, status: str, rank: int, first_alert_at: datetime
) -> uuid.UUID:
    investigation_id = uuid.uuid4()
    started = first_alert_at if status != "QUEUED" else None
    outcome = "RCA" if status == "COMPLETED" else None
    conn.execute(
        "INSERT INTO roottrail.investigation (id, service_id, status, outcome, severity_rank, "
        "group_opened_at, first_alert_at, queued_at, started_at, completed_at) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            investigation_id,
            service_id,
            status,
            outcome,
            rank,
            first_alert_at,
            first_alert_at,
            first_alert_at,
            started,
            started if status == "COMPLETED" else None,
        ),
    )
    return investigation_id


@pytest.fixture
def seed(postgres: RoottrailPostgres) -> Iterator[Seed]:
    suffix = uuid.uuid4().hex[:10]
    key_a, key_b = f"queue-a-{suffix}", f"queue-b-{suffix}"
    with postgres.connect(DbRole.APP) as conn:
        a = _service(conn, key_a, "team-a")
        b = _service(conn, key_b, "team-b")
        reporting = _investigation(conn, a, "REPORTING", 3, T0)
        running = _investigation(conn, a, "RUNNING", 1, T0 + timedelta(minutes=3))
        warning_old = _investigation(conn, a, "QUEUED", 2, T0 - timedelta(hours=1))
        critical_new = _investigation(conn, a, "QUEUED", 1, T0 + timedelta(minutes=9))
        critical_old = _investigation(conn, a, "QUEUED", 1, T0 + timedelta(minutes=1))
        _investigation(conn, a, "COMPLETED", 1, T0)  # finished: in neither list
        hidden = _investigation(conn, b, "QUEUED", 1, T0)
    seeded = Seed(
        key_a,
        key_b,
        running=[running, reporting],
        queued=[critical_old, critical_new, warning_old],
        hidden=hidden,
    )
    try:
        yield seeded
    finally:
        park(postgres, *seeded.running, *seeded.queued, hidden)


@dataclass
class Client:
    http: httpx.AsyncClient
    store: InMemorySessionStore

    async def login(self, *groups: str) -> None:
        created = await self.store.create_session(
            Identity(subject="quinn", display_name="Quinn", groups=tuple(groups)), None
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
        queue_endpoint=QueueEndpoint(InvestigationQueryRepository(app_engine), LIMIT),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(resources)), base_url="http://rt.test"
    ) as http:
        yield Client(http, store)


def _mine(items: list[dict[str, Any]], *keys: str) -> list[str]:
    """The shared session database holds other tests' rows: keep this test's services only."""
    return [item["id"] for item in items if item["service"] in keys]


async def test_queue_in_claim_order_for_a_viewer(client: Client, seed: Seed) -> None:
    await client.login("team-a")
    response = await client.http.get("/api/v1/queue")
    assert response.status_code == 200, response.text
    body = response.json()
    assert body["concurrencyLimit"] == LIMIT

    assert _mine(body["running"], seed.key_a, seed.key_b) == [str(i) for i in seed.running]
    assert _mine(body["queued"], seed.key_a, seed.key_b) == [str(i) for i in seed.queued]
    every = [item["id"] for item in body["running"] + body["queued"]]
    assert str(seed.hidden) not in every, "team-b's investigation is not visible"
    assert not [item for item in body["queued"] + body["running"] if item["service"] == seed.key_b]

    queued = [item for item in body["queued"] if item["service"] == seed.key_a]
    assert all(item["status"] == "QUEUED" for item in queued)
    positions = [item["queuePosition"] for item in queued]
    assert positions == sorted(positions)
    assert all(p is not None and p >= 1 for p in positions)
    running = [item for item in body["running"] if item["service"] == seed.key_a]
    assert [item["status"] for item in running] == ["RUNNING", "REPORTING"]
    assert all(item["queuePosition"] is None for item in running)


async def test_queue_for_all_services_and_errors(client: Client, seed: Seed) -> None:
    unauthenticated = await client.http.get("/api/v1/queue")
    assert unauthenticated.status_code == 401

    await client.login("security")  # an auditor sees every service
    body = (await client.http.get("/api/v1/queue")).json()
    queued = _mine(body["queued"], seed.key_a, seed.key_b)
    # team-b's critical (rank 1) investigation, oldest of all: first in the queue.
    assert queued == [str(i) for i in [seed.hidden, *seed.queued]]

    await client.login("team-b")
    theirs = (await client.http.get("/api/v1/queue")).json()
    assert _mine(theirs["queued"], seed.key_a, seed.key_b) == [str(seed.hidden)]
    assert _mine(theirs["running"], seed.key_a, seed.key_b) == []
