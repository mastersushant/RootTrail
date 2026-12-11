"""T115: investigation-level human acknowledgement (FR-036, research R20).

`POST /api/v1/investigations/{id}/acknowledge` records a `ROOTTRAIL_ACTION`: the investigation's
first human action is set once (first wins), the resolver is filled from it, and the member
alerts' acknowledgement only moves earlier (an earlier Alertmanager silence stays). Re-delivery
requests record the same acknowledgement through the `AcknowledgementRecorder` port. 404 outside
the caller's services, 403 for roles that may not act (AUDITOR).
"""

import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx
import psycopg.rows
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.acknowledge import build_acknowledge
from roottrail_app.api.delivery import build_redelivery
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.csrf import CSRF_HEADER
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.group_service_access_policy import GroupServiceAccessPolicy
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, Identity, SessionLifetimes
from roottrail_app.testing.postgres import RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_domain.clock import SystemClock
from roottrail_domain.model import HumanActionSource
from roottrail_investigation.ack import AcknowledgementService
from roottrail_investigation.catalog import ServiceCatalogService
from roottrail_safety.budget import BudgetSettings
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import AuditEventStore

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
class Api:
    client: httpx.AsyncClient
    store: InMemorySessionStore
    csrf: dict[str, str]

    async def login(self, subject: str, *groups: str) -> None:
        created = await self.store.create_session(
            Identity(subject=subject, display_name=subject, groups=groups), None
        )
        self.client.cookies.set(PLAIN_COOKIES.session, created.session_id)
        self.client.cookies.set(PLAIN_COOKIES.csrf, created.csrf_token)
        self.csrf.clear()
        self.csrf[CSRF_HEADER] = created.csrf_token

    async def acknowledge(self, investigation_id: uuid.UUID) -> httpx.Response:
        return await self.client.post(
            f"/api/v1/investigations/{investigation_id}/acknowledge", headers=self.csrf
        )


@pytest.fixture
async def api(app_engine: AsyncEngine) -> AsyncIterator[Api]:
    redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
    sessions = async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False)
    clock = SystemClock()
    catalog = ServiceCatalogService(
        sessions, AuditEventStore(redactor), clock, budget=BudgetSettings(), connections={}
    )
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
        service_catalog=catalog,
        redelivery=build_redelivery(app_engine, clock),
        acknowledgement=build_acknowledge(app_engine, catalog, clock),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(resources)), base_url="http://roottrail.test"
    ) as client:
        yield Api(client, store, {})


def rows(postgres: RoottrailPostgres, sql: str, *params: object) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)  # pyright: ignore[reportArgumentType]
        return list(cur.fetchall())


def seed(postgres: RoottrailPostgres, *, alerts: int = 2) -> uuid.UUID:
    """A service owned by `team-a` and `ops` with one COMPLETED investigation and its alerts."""
    service_id, investigation_id = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    with postgres.connect() as conn:
        conn.execute(
            "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
            "budget_max_tokens, budget_max_tool_calls, owning_groups, enabled) "
            "VALUES (%s, %s, 'Ack test', 'shadowchannel0000000000000', 40000, 10, %s, true)",
            (service_id, f"ack-{uuid.uuid4().hex[:10]}", ["team-a", "ops"]),
        )
        conn.execute(
            "INSERT INTO roottrail.investigation (id, service_id, status, outcome, severity_rank, "
            "group_opened_at, first_alert_at, queued_at, started_at, completed_at) "
            "VALUES (%s, %s, 'COMPLETED', 'RCA', 1, %s, %s, %s, %s, %s)",
            (investigation_id, service_id, now, now, now, now, now),
        )
        for index in range(alerts):
            conn.execute(
                "INSERT INTO roottrail.alert (id, alert_key, source_type, source_instance, "
                "investigation_id, service_id, name, severity, severity_rank, status, starts_at, "
                "first_received_at, last_seen_at, membership, intake_disposition) VALUES (%s, "
                "%s, 'ALERTMANAGER', 'am', %s, %s, 'A', 'CRITICAL', 1, 'FIRING', %s, %s, %s, "
                "%s, 'INVESTIGATED')",
                (
                    uuid.uuid4(),
                    uuid.uuid4().hex * 2,
                    investigation_id,
                    service_id,
                    now,
                    now,
                    now,
                    "PRIMARY" if index == 0 else "CORRELATED",
                ),
            )
    return investigation_id


def investigation(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> dict[str, Any]:
    return rows(
        postgres,
        "SELECT human_action_at, human_action_source, human_action_by, resolver, "
        "acknowledged_at, ack_source, acknowledged_by FROM roottrail.investigation WHERE id = %s",
        investigation_id,
    )[0]


def alert_acks(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> list[dict[str, Any]]:
    return rows(
        postgres,
        "SELECT acknowledged_at, ack_source, acknowledged_by FROM roottrail.alert "
        "WHERE investigation_id = %s ORDER BY membership",
        investigation_id,
    )


async def test_acknowledge_records_a_roottrail_action_first_wins(
    api: Api, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    await api.login("alice", "team-a")

    first = await api.acknowledge(investigation_id)

    assert first.status_code == 204, first.text
    recorded = investigation(postgres, investigation_id)
    assert recorded["human_action_source"] == "ROOTTRAIL_ACTION"
    assert recorded["human_action_by"] == "alice"
    assert recorded["resolver"] == "alice"
    assert recorded["ack_source"] == "ROOTTRAIL_ACTION"
    assert recorded["acknowledged_at"] == recorded["human_action_at"]
    acks = alert_acks(postgres, investigation_id)
    assert [(a["ack_source"], a["acknowledged_by"]) for a in acks] == [
        ("ROOTTRAIL_ACTION", "alice"),
        ("ROOTTRAIL_ACTION", "alice"),
    ]

    await api.login("bob", "ops")
    second = await api.acknowledge(investigation_id)

    assert second.status_code == 204, second.text
    assert investigation(postgres, investigation_id) == recorded


async def test_an_earlier_silence_stays_the_first_acknowledgement(
    api: Api, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    silenced_at = datetime.now(UTC) - timedelta(minutes=30)
    with postgres.connect() as conn:
        conn.execute(
            "UPDATE roottrail.alert SET silenced_at = %s, silence_ref = 'am:1', "
            "acknowledged_at = %s, ack_source = 'ALERTMANAGER_SILENCE', acknowledged_by = 'oncall' "
            "WHERE investigation_id = %s AND membership = 'PRIMARY'",
            (silenced_at, silenced_at, investigation_id),
        )
    await api.login("alice", "team-a")

    assert (await api.acknowledge(investigation_id)).status_code == 204

    acks = alert_acks(postgres, investigation_id)
    assert acks[1]["ack_source"] == "ALERTMANAGER_SILENCE"  # PRIMARY sorts after CORRELATED
    assert acks[1]["acknowledged_at"] == silenced_at
    assert acks[0]["ack_source"] == "ROOTTRAIL_ACTION"
    recorded = investigation(postgres, investigation_id)
    assert recorded["acknowledged_at"] == silenced_at
    assert recorded["ack_source"] == "ALERTMANAGER_SILENCE"
    assert recorded["human_action_source"] == "ROOTTRAIL_ACTION"


async def test_access_is_scoped_to_the_owning_groups(api: Api, postgres: RoottrailPostgres) -> None:
    investigation_id = seed(postgres)

    await api.login("mallory", "team-b")
    assert (await api.acknowledge(investigation_id)).status_code == 404
    await api.login("auditor", "security")
    assert (await api.acknowledge(investigation_id)).status_code == 403
    await api.login("alice", "team-a")
    assert (await api.acknowledge(uuid.uuid4())).status_code == 404
    assert investigation(postgres, investigation_id)["human_action_at"] is None


async def test_redelivery_request_counts_as_an_acknowledgement(
    api: Api, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    with postgres.connect() as conn:
        conn.execute(
            "INSERT INTO roottrail.rca_report (investigation_id, version, outcome, summary, "
            "rendered_markdown, rendered_json, sources_checked, manual_next_steps, created_at) "
            "VALUES (%s, 1, 'RCA', '{}', '# RCA', '{}', '[]', '[]', now())",
            (investigation_id,),
        )
        conn.execute(
            "INSERT INTO roottrail.delivery_attempt (id, investigation_id, rca_version, "
            "channel_type, channel_ref, posting_mode_at_delivery, attempt_no, status, error, "
            "created_at) VALUES (%s, %s, 1, 'MATTERMOST', 'shadowchannel0000000000000', "
            "'SHADOW', 1, 'FAILED', 'boom', clock_timestamp())",
            (uuid.uuid4(), investigation_id),
        )
    await api.login("olivia", "ops")

    response = await api.client.post(
        f"/api/v1/investigations/{investigation_id}/delivery/retry", headers=api.csrf
    )

    assert response.status_code == 202, response.text
    recorded = investigation(postgres, investigation_id)
    assert recorded["human_action_source"] == "ROOTTRAIL_ACTION"
    assert recorded["human_action_by"] == "olivia"


async def test_service_returns_whether_it_set_the_acknowledgement(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres, alerts=1)
    service = AcknowledgementService(app_engine)
    at = datetime.now(UTC)

    assert await service.record(
        investigation_id, HumanActionSource.MATTERMOST_ACKNOWLEDGE, "carol", at
    )
    assert not await service.record(
        investigation_id, HumanActionSource.ROOTTRAIL_ACTION, "dave", at - timedelta(minutes=1)
    )
    assert not await service.record(uuid.uuid4(), HumanActionSource.ROOTTRAIL_ACTION, "x", at)
    with pytest.raises(ValueError, match="acting identity"):
        await service.record(investigation_id, HumanActionSource.ROOTTRAIL_ACTION, "", at)
    assert investigation(postgres, investigation_id)["human_action_by"] == "carol"
