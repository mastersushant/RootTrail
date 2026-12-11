"""T107: `GET /api/v1/alerts` with the disposition filter (FR-003, US7-2).

Not-investigated alerts (`STOPPED`, `CAPPED`, `NOT_ONBOARDED`) are listed with their disposition;
the filter, the `from`/`to` window and keyset pagination; callers scoped to some services see only
their alerts (never the unrouted ones); `autoTriaged` is `false` for not-investigated alerts.
"""

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.api.alerts import AlertQuery
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, Identity, SessionLifetimes
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_domain.model import IntakeDisposition, ServiceScope
from roottrail_domain.ports import RoleOnlyServiceAccessPolicy

pytestmark = pytest.mark.integration

LIFETIMES: Final = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)
SECURITY: Final = SecuritySettings(
    roles=RoleGroupSettings(viewer=("team-a",), operator=("ops",), auditor=("security",)),
    platform_operator_group="platform",
)


class Seed:
    """One service with alerts of every disposition, received a minute apart, in a far-future
    window no other test writes to."""

    def __init__(self, postgres: RoottrailPostgres) -> None:
        self.base = datetime(2099, 1, 1, tzinfo=UTC) + timedelta(days=uuid.uuid4().int % 10_000)
        self.service_id = uuid.uuid4()
        self.key = f"alerts-{self.service_id.hex[:10]}"
        self.alerts: dict[str, uuid.UUID] = {}
        with postgres.connect(DbRole.APP) as conn:
            conn.execute(
                "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
                "budget_max_tokens, budget_max_tool_calls) VALUES (%s, %s, 'A', 'c', 30000, 10)",
                (self.service_id, self.key),
            )
            for minute, disposition in enumerate(
                ["INVESTIGATED", "STOPPED", "CAPPED", "NOT_ONBOARDED", "STOPPED"]
            ):
                at = self.base + timedelta(minutes=minute)
                investigation_id: uuid.UUID | None = None
                if disposition != "NOT_ONBOARDED":
                    investigation_id = uuid.uuid4()
                    status, reason = (
                        ("QUEUED", None)
                        if disposition == "INVESTIGATED"
                        else ("NOT_INVESTIGATED", disposition)
                    )
                    conn.execute(
                        "INSERT INTO roottrail.investigation (id, service_id, status, "
                        "not_investigated_reason, severity_rank, group_opened_at, "
                        "first_alert_at, queued_at) VALUES (%s, %s, %s, %s, 1, %s, %s, %s)",
                        (
                            investigation_id,
                            self.service_id,
                            status,
                            reason,
                            at,
                            at,
                            at if reason is None else None,
                        ),
                    )
                alert_id = uuid.uuid4()
                conn.execute(
                    "INSERT INTO roottrail.alert (id, alert_key, source_type, source_instance, "
                    "investigation_id, service_id, name, severity, severity_rank, status, "
                    "starts_at, first_received_at, last_seen_at, membership, intake_disposition, "
                    "labels, source_url) VALUES (%s, %s, 'ALERTMANAGER', 'am', %s, %s, 'A', "
                    "'CRITICAL', 1, 'FIRING', %s, %s, %s, %s, %s, %s, %s)",
                    (
                        alert_id,
                        uuid.uuid4().hex * 2,
                        investigation_id,
                        None if investigation_id is None else self.service_id,
                        at,
                        at,
                        at,
                        None if investigation_id is None else "PRIMARY",
                        disposition,
                        '{"service": "x"}',
                        "http://prometheus:9090/graph",
                    ),
                )
                self.alerts[f"{disposition}-{minute}"] = alert_id

    @property
    def window(self) -> dict[str, str]:
        return {"from": self.base.isoformat(), "to": (self.base + timedelta(hours=1)).isoformat()}


@pytest.fixture
async def client(app_engine: AsyncEngine) -> AsyncIterator[httpx.AsyncClient]:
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
        alert_query=AlertQuery(app_engine),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(resources)), base_url="http://rt.test"
    ) as http:
        created = await store.create_session(
            Identity(subject="vic", display_name="Vic", groups=("team-a",)), None
        )
        http.cookies.set(PLAIN_COOKIES.session, created.session_id)
        yield http


async def test_disposition_filter_and_window(
    client: httpx.AsyncClient, postgres: RoottrailPostgres
) -> None:
    seed = Seed(postgres)

    everything = await client.get("/api/v1/alerts", params=seed.window)
    assert everything.status_code == 200, everything.text
    items: list[dict[str, Any]] = everything.json()["items"]
    assert [i["id"] for i in items] == [str(a) for a in reversed(seed.alerts.values())]
    assert everything.json()["nextCursor"] is None

    stopped = await client.get("/api/v1/alerts", params={**seed.window, "disposition": "STOPPED"})
    assert stopped.status_code == 200
    stopped_items: list[dict[str, Any]] = stopped.json()["items"]
    assert {i["id"] for i in stopped_items} == {
        str(seed.alerts["STOPPED-1"]),
        str(seed.alerts["STOPPED-4"]),
    }
    one = stopped_items[0]
    assert one["disposition"] == "STOPPED"
    assert one["service"] == seed.key
    assert one["autoTriaged"] is False, "a not-investigated alert is never auto-triaged"
    assert one["investigationId"] is not None
    assert one["labels"] == {"service": "x"}

    [unrouted] = (
        await client.get("/api/v1/alerts", params={**seed.window, "disposition": "NOT_ONBOARDED"})
    ).json()["items"]
    assert unrouted["service"] is None
    assert unrouted["investigationId"] is None
    assert "membership" not in unrouted

    [investigated] = (
        await client.get("/api/v1/alerts", params={**seed.window, "disposition": "INVESTIGATED"})
    ).json()["items"]
    assert investigated["autoTriaged"] is None, "no post and no acknowledgement yet"

    bad = await client.get("/api/v1/alerts", params={"disposition": "NOPE"})
    assert bad.status_code == 400
    bad_cursor = await client.get("/api/v1/alerts", params={"cursor": "not-a-cursor"})
    assert bad_cursor.status_code == 400


async def test_keyset_pages_and_service_scope(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    seed = Seed(postgres)
    query = AlertQuery(app_engine)
    window = {
        "received_from": seed.base,
        "received_to": seed.base + timedelta(hours=1),
    }

    seen: list[str] = []
    cursor: str | None = None
    for _ in range(5):
        page = await query.page(ServiceScope.everything(), cursor=cursor, limit=2, **window)
        seen.extend(i["id"] for i in page.items)
        cursor = page.next_cursor
        if cursor is None:
            break
    assert seen == [str(a) for a in reversed(seed.alerts.values())]

    scoped = await query.page(ServiceScope(service_ids=frozenset({seed.service_id})), **window)
    assert str(seed.alerts["NOT_ONBOARDED-3"]) not in {i["id"] for i in scoped.items}
    assert len(scoped.items) == 4
    other = await query.page(ServiceScope(service_ids=frozenset({uuid.uuid4()})), **window)
    assert other.items == []
    nothing = await query.page(ServiceScope.nothing(), disposition=IntakeDisposition.STOPPED)
    assert nothing.items == []
