"""Security review H1f and L4: kill-switch changes are not held up by an audit flood (FR-017).

- A flood of unauthenticated, rejected Mattermost callbacks and intake webhooks from many caller
  networks runs concurrently with a global activation; the flood's audit writes stay bounded
  (`AuditFloodLimiter`) and the activation completes well within the 10 s bound of FR-017.
- While a change waits for the audit-chain lock it does not hold the kill-switch row
  (`KillSwitchService` takes the audit-chain lock first).
- Two concurrent first changes of a service's switch both find the row, and the second audits the
  first's state as its "before" (L4).
"""

import asyncio
import ipaddress
import time
import uuid
from typing import Any, Final

import psycopg
import psycopg.rows
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.security.webhook_guard import RejectionAuditor, sql_audit_writer
from roottrail_app.testing.postgres import RoottrailPostgres
from roottrail_delivery.mattermost.callback_handler import MattermostActionHandler
from roottrail_delivery.mattermost.callback_signer import CallbackSigner
from roottrail_domain.clock import SystemClock
from roottrail_domain.model import Role
from roottrail_safety.killswitch import KillSwitchService
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import (
    AUDIT_CHAIN_LOCK_KEY,
    DEFAULT_REJECTION_AUDIT_CAP,
    AuditEventStore,
    SessionTraceWriter,
    TraceStepStore,
    WebhookAuthRejectedAudit,
    WebhookAuthRejectReason,
)

pytestmark = pytest.mark.integration

FR017_BOUND_S: Final = 10.0
FLOOD_TASKS: Final = 40
PRESSES_PER_TASK: Final = 100


def count(postgres: RoottrailPostgres, sql: str, *params: object) -> int:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)  # pyright: ignore[reportArgumentType]
        row = cur.fetchone()
        assert row is not None
        return int(row["n"])


def kill_switch_events(postgres: RoottrailPostgres, scope: str) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(
            "SELECT before, after FROM roottrail.audit_event WHERE action IN "
            "('KILL_SWITCH_ACTIVATED', 'KILL_SWITCH_RELEASED') AND target_id = %s "
            "ORDER BY occurred_at",
            (scope,),
        )
        return list(cur.fetchall())


@pytest.fixture
def sessions(app_engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    return async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False)


@pytest.fixture
def audit() -> AuditEventStore:
    return AuditEventStore(PipelineRedactor(HmacPseudonymiser(b"k" * 32)))


def callback_handler(
    sessions: async_sessionmaker[AsyncSession], audit: AuditEventStore
) -> MattermostActionHandler:
    """Only the rejection path is exercised: the other collaborators are never reached."""
    redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
    none: Any = None
    return MattermostActionHandler(
        signer=CallbackSigner(b"s" * 32),
        nonces=none,
        client=none,
        investigations=none,
        services=none,
        access=none,
        identities=none,
        acknowledgements=none,
        writer=SessionTraceWriter(sessions, TraceStepStore(redactor), audit),
        clock=SystemClock(),
        bot_user_id="b" * 26,
        actions_url="http://roottrail.test/api/v1/integrations/mattermost/actions",
    )


async def test_rejection_flood_does_not_delay_kill_switch_activation(
    sessions: async_sessionmaker[AsyncSession],
    audit: AuditEventStore,
    postgres: RoottrailPostgres,
) -> None:
    handler = callback_handler(sessions, audit)
    auditor = RejectionAuditor(sql_audit_writer(sessions, audit), SystemClock())
    service = KillSwitchService(sessions, audit)
    callbacks_before = count(
        postgres,
        "SELECT count(*) AS n FROM roottrail.audit_event WHERE action = 'CALLBACK_REJECTED'",
    )
    webhooks_before = count(
        postgres,
        "SELECT count(*) AS n FROM roottrail.audit_event WHERE action = 'WEBHOOK_AUTH_REJECTED'",
    )
    stop = asyncio.Event()
    base = ipaddress.IPv6Address("2001:db8::")

    async def callback_flood(task: int) -> None:
        for i in range(PRESSES_PER_TASK):
            if stop.is_set():
                return
            await handler.handle_action({}, f"10.{task}.{i % 250}.0/24")

    async def webhook_flood(task: int) -> None:
        for i in range(PRESSES_PER_TASK):
            if stop.is_set():
                return
            address = base + (task << 64) + i
            await auditor.rejected(
                WebhookAuthRejectedAudit(
                    endpoint="/api/v1/intake/alertmanager",
                    reason=WebhookAuthRejectReason.TOKEN_INVALID,
                    caller_address=str(address),
                )
            )

    floods = [asyncio.create_task(callback_flood(t)) for t in range(FLOOD_TASKS)] + [
        asyncio.create_task(webhook_flood(t)) for t in range(FLOOD_TASKS)
    ]
    await asyncio.sleep(0.05)  # the flood is under way
    started = time.monotonic()
    try:
        record = await asyncio.wait_for(
            service.set_global(
                active=True, reason="flood test", actor="platform-alice", role=Role.OPERATOR
            ),
            timeout=FR017_BOUND_S,
        )
        elapsed = time.monotonic() - started
        assert record.active
    finally:
        stop.set()
        await asyncio.gather(*floods)
        await service.set_global(
            active=False, reason="flood test over", actor="platform-alice", role=Role.OPERATOR
        )

    assert elapsed < FR017_BOUND_S / 2, f"activation took {elapsed:.2f} s under the flood"
    callbacks = (
        count(
            postgres,
            "SELECT count(*) AS n FROM roottrail.audit_event WHERE action = 'CALLBACK_REJECTED'",
        )
        - callbacks_before
    )
    webhooks = (
        count(
            postgres,
            "SELECT count(*) AS n FROM roottrail.audit_event "
            "WHERE action = 'WEBHOOK_AUTH_REJECTED'",
        )
        - webhooks_before
    )
    flood_size = FLOOD_TASKS * PRESSES_PER_TASK
    # At most the cap per minute (plus one summary each if the run spans a minute boundary).
    assert 1 <= callbacks <= 2 * DEFAULT_REJECTION_AUDIT_CAP + 2 < flood_size
    assert 1 <= webhooks <= 2 * DEFAULT_REJECTION_AUDIT_CAP + 2 < flood_size


async def test_a_change_waiting_for_the_audit_chain_does_not_hold_the_row(
    sessions: async_sessionmaker[AsyncSession],
    audit: AuditEventStore,
    postgres: RoottrailPostgres,
) -> None:
    service = KillSwitchService(sessions, audit)
    service_id = uuid.uuid4()
    scope = f"SERVICE:{service_id}"
    await service.set_service(
        service_id, active=False, reason="create the row", actor="alice", role=Role.OPERATOR
    )
    with postgres.connect() as holder:
        holder.execute("BEGIN")
        holder.execute("SELECT pg_advisory_xact_lock(%s)", (AUDIT_CHAIN_LOCK_KEY,))
        change = asyncio.create_task(
            service.set_service(
                service_id, active=True, reason="waits for the chain", actor="bob", role=None
            )
        )
        await asyncio.sleep(0.5)  # the change is now waiting for the audit-chain lock
        assert not change.done()
        with postgres.connect() as probe:
            probe.execute("BEGIN")
            # Would raise LockNotAvailable if the waiting change held the row.
            probe.execute(
                "SELECT 1 FROM roottrail.kill_switch WHERE scope = %s FOR UPDATE NOWAIT", (scope,)
            )
            probe.execute("ROLLBACK")
        holder.execute("COMMIT")
    record = await asyncio.wait_for(change, timeout=FR017_BOUND_S)
    assert record.active


async def test_concurrent_first_changes_audit_the_right_before(
    sessions: async_sessionmaker[AsyncSession],
    audit: AuditEventStore,
    postgres: RoottrailPostgres,
) -> None:
    service = KillSwitchService(sessions, audit)
    service_id = uuid.uuid4()
    scope = f"SERVICE:{service_id}"

    await asyncio.gather(
        *(
            service.set_service(
                service_id, active=True, reason=f"first {n}", actor=f"op-{n}", role=Role.OPERATOR
            )
            for n in range(2)
        )
    )

    first, second = kill_switch_events(postgres, scope)
    assert first["before"]["active"] is False
    assert second["before"]["active"] is True
    assert second["before"]["reason"] == first["after"]["reason"]
