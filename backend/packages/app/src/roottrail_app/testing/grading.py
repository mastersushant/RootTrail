"""Helpers of the grading integration tests (T131, T131a): the grading API over a migrated
Postgres.

`GradingApi` logs in through an in-memory session store (no IdP round trip) and runs every request
through the real principal, CSRF and `GroupServiceAccessPolicy` checks. `RecordingMemorySink` stands
in for `MemoryWriter` (lane M, T141): it records what the memory side of a grade receives, inside
the grading transaction.
"""

import contextlib
import uuid
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx
import psycopg.rows
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.grading import build_grading
from roottrail_app.api.investigations import build_investigation_endpoints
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
from roottrail_domain.model import Caller, Role
from roottrail_investigation.ack import AcknowledgementService
from roottrail_knowledge.grading import GradeService, RedactedGrade
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import AuditEventStore

LIFETIMES: Final = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)
SECURITY: Final = SecuritySettings(
    roles=RoleGroupSettings(viewer=("team-a", "team-b"), operator=("ops",), auditor=("security",)),
    platform_operator_group="platform",
)
CANARY: Final = "AKIAIOSFODNN7CANARYQ"  # AWS access key id shape: must never be stored
EMAIL: Final = "jane.doe@example.com"


@dataclass
class RecordingMemorySink:
    """`GradedMemorySink` fake: what the memory side receives, and whether in a transaction."""

    received: list[tuple[uuid.UUID, RedactedGrade, bool]] = field(
        default_factory=list[tuple[uuid.UUID, RedactedGrade, bool]]
    )
    fail: bool = False

    async def grade_recorded(
        self, session: AsyncSession, investigation_id: uuid.UUID, grade: RedactedGrade
    ) -> None:
        # The grade row is visible on the same session: one transaction.
        stored = (
            await session.execute(
                text("SELECT count(*) FROM roottrail.grade WHERE id = :id"), {"id": grade.id}
            )
        ).scalar_one()
        self.received.append((investigation_id, grade, session.in_transaction() and stored == 1))
        if self.fail:
            msg = "memory writer failed"
            raise RuntimeError(msg)


@dataclass
class GradingApi:
    client: httpx.AsyncClient
    store: InMemorySessionStore
    service: GradeService
    sink: RecordingMemorySink
    csrf: dict[str, str] = field(default_factory=dict[str, str])

    async def login(self, subject: str, *groups: str) -> None:
        created = await self.store.create_session(
            Identity(subject=subject, display_name=subject, groups=groups), None
        )
        self.client.cookies.set(PLAIN_COOKIES.session, created.session_id)
        self.client.cookies.set(PLAIN_COOKIES.csrf, created.csrf_token)
        self.csrf.clear()
        self.csrf[CSRF_HEADER] = created.csrf_token

    async def grade(self, investigation_id: uuid.UUID, **body: Any) -> httpx.Response:
        return await self.client.post(
            f"/api/v1/investigations/{investigation_id}/grades", json=body, headers=self.csrf
        )

    async def history(self, investigation_id: uuid.UUID) -> httpx.Response:
        return await self.client.get(f"/api/v1/investigations/{investigation_id}/grades")


def mattermost_caller(subject: str = "carol", *groups: str) -> Caller:
    """The SSO identity a Mattermost dialog callback resolves to (T140 builds it)."""
    return Caller(
        subject=subject, groups=frozenset(groups or ("team-a",)), roles=frozenset({Role.VIEWER})
    )


@contextlib.asynccontextmanager
async def grading_api(app_engine: AsyncEngine) -> AsyncGenerator[GradingApi]:
    """The API app with grading and investigations, logged-in sessions in memory."""
    redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
    store = InMemorySessionStore(LIFETIMES)
    access = GroupServiceAccessPolicy(app_engine, platform_operator_group="platform")
    sink = RecordingMemorySink()
    grading = build_grading(app_engine, redactor, access, memory=sink, clock=SystemClock())
    resources = ApiResources(
        security=SecurityServices(
            session_store=store,
            lifetimes=LIFETIMES,
            role_mapper=RoleMapper.from_settings(SECURITY),
            access_policy=access,
            service_keys=PostgresServiceKeyLookup(app_engine),
            oidc=None,
            cookies=PLAIN_COOKIES,
        ),
        health=HealthRegistry(),
        grading_endpoint=grading,
        investigation_endpoints=build_investigation_endpoints(app_engine),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(resources)), base_url="http://roottrail.test"
    ) as client:
        yield GradingApi(client, store, grading.service, sink)


def direct_service(app_engine: AsyncEngine, sink: RecordingMemorySink) -> GradeService:
    """A `GradeService` as the Mattermost dialog handler (T140) will hold it."""
    redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
    return GradeService(
        async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False),
        redactor=redactor,
        audit=AuditEventStore(redactor),
        access=GroupServiceAccessPolicy(app_engine, platform_operator_group="platform"),
        acknowledgements=AcknowledgementService(app_engine),
        memory=sink,
        clock=SystemClock(),
    )


def rows(postgres: RoottrailPostgres, sql: str, *params: object) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)  # pyright: ignore[reportArgumentType]
        return list(cur.fetchall())


def seed(postgres: RoottrailPostgres, *, status: str = "COMPLETED") -> uuid.UUID:
    """A service owned by `team-a` and `ops` with one investigation and one alert."""
    service_id, investigation_id = uuid.uuid4(), uuid.uuid4()
    now = datetime.now(UTC)
    completed = now if status in {"COMPLETED", "HALTED", "FAILED"} else None
    with postgres.connect() as conn:
        conn.execute(
            "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
            "budget_max_tokens, budget_max_tool_calls, owning_groups, enabled) "
            "VALUES (%s, %s, 'Grading', 'shadowchannel0000000000000', 40000, 10, %s, true)",
            (service_id, f"grade-{uuid.uuid4().hex[:10]}", ["team-a", "ops"]),
        )
        conn.execute(
            "INSERT INTO roottrail.investigation (id, service_id, status, outcome, "
            "not_investigated_reason, severity_rank, group_opened_at, first_alert_at, queued_at, "
            "started_at, completed_at) VALUES (%s, %s, %s, %s, %s, 1, %s, %s, %s, %s, %s)",
            (
                investigation_id,
                service_id,
                status,
                "RCA" if completed else None,
                "CAPPED" if status == "NOT_INVESTIGATED" else None,
                now,
                now,
                now,
                now,
                completed,
            ),
        )
        conn.execute(
            "INSERT INTO roottrail.alert (id, alert_key, source_type, source_instance, "
            "investigation_id, service_id, name, severity, severity_rank, status, starts_at, "
            "first_received_at, last_seen_at, membership, intake_disposition) VALUES (%s, %s, "
            "'ALERTMANAGER', 'am', %s, %s, 'A', 'CRITICAL', 1, 'FIRING', %s, %s, %s, 'PRIMARY', "
            "'INVESTIGATED')",
            (uuid.uuid4(), uuid.uuid4().hex * 2, investigation_id, service_id, now, now, now),
        )
    return investigation_id


PARK_SQL: Final = (
    "UPDATE roottrail.investigation SET status = 'FAILED', outcome = 'FAILED', "
    "completed_at = coalesce(completed_at, now()), lease_owner = NULL, lease_expires_at = NULL "
    "WHERE id = ANY(%s) AND status IN ('QUEUED', 'RUNNING', 'REPORTING')"
)
"""Ends seeded unfinished investigations. The session database is shared: a seeded `QUEUED` row
would be claimed by a later test's worker, and a `RUNNING` row without a lease never expires and
fills the global concurrency cap."""


def park(postgres: RoottrailPostgres, *investigation_ids: uuid.UUID) -> None:
    """End seeded `QUEUED`/`RUNNING`/`REPORTING` investigations once a test no longer needs them."""
    with postgres.connect() as conn:
        conn.execute(PARK_SQL, (list(investigation_ids),))


def grade_rows(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> list[dict[str, Any]]:
    return rows(
        postgres,
        "SELECT * FROM roottrail.grade WHERE investigation_id = %s ORDER BY created_at, id",
        investigation_id,
    )


def audit_rows(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> list[dict[str, Any]]:
    return rows(
        postgres,
        "SELECT action, actor, actor_role, target_id, before, after FROM roottrail.audit_event "
        "WHERE investigation_id = %s AND action IN ('GRADE_RECORDED', 'GRADE_CHANGED') "
        "ORDER BY occurred_at, id",
        investigation_id,
    )
