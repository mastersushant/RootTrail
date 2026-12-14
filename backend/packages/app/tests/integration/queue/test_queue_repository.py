"""T079: the Postgres investigation queue (R12, FR-018) as `roottrail_app`.

Order by severity then age, the deployment-wide concurrency cap counted in the claim transaction,
`SKIP LOCKED` claims by concurrent workers, kill switches skipped at dequeue, lease heartbeats, one
re-queue on an expired lease, then `FAILED`.
"""

import asyncio
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg.rows
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_investigation.pipeline.cancellation import CancelToken
from roottrail_investigation.queue import (
    KILL_SWITCH,
    KILL_SWITCH_UNCONFIRMED,
    LEASE_EXPIRED,
    WORKER_ERROR,
    ClaimedInvestigation,
    InvestigationWorker,
    PostgresQueueRepository,
    QueueSettings,
)

pytestmark = pytest.mark.integration

TTL = timedelta(seconds=30)
T0 = datetime(2026, 12, 10, 8, 0, tzinfo=UTC)


def sql(postgres: RoottrailPostgres, statement: str, *params: object) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(statement, params)  # pyright: ignore[reportArgumentType]
        return list(cur.fetchall()) if cur.description else []


@pytest.fixture
def quiet_queue(postgres: RoottrailPostgres) -> Iterator[None]:
    """Other tests share the session database: park their active investigations and switches."""
    park = (
        "UPDATE roottrail.investigation SET status = 'FAILED', outcome = 'FAILED', "
        "lease_owner = NULL, lease_expires_at = NULL "
        "WHERE status IN ('QUEUED', 'RUNNING', 'REPORTING')"
    )
    sql(postgres, park)
    sql(postgres, "UPDATE roottrail.kill_switch SET active = false")
    yield
    sql(postgres, park)
    sql(postgres, "UPDATE roottrail.kill_switch SET active = false")


@pytest.fixture
def queue(app_engine: AsyncEngine, quiet_queue: None) -> PostgresQueueRepository:
    del quiet_queue
    return PostgresQueueRepository(app_engine)


def service(postgres: RoottrailPostgres) -> uuid.UUID:
    service_id = uuid.uuid4()
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
            "budget_max_tokens, budget_max_tool_calls) VALUES (%s, %s, 'Q', 'chan', 30000, 10)",
            (service_id, f"queue-{service_id.hex[:10]}"),
        )
    return service_id


def enqueue(
    postgres: RoottrailPostgres, service_id: uuid.UUID, rank: int, first_alert_at: datetime
) -> uuid.UUID:
    investigation_id = uuid.uuid4()
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.investigation (id, service_id, status, severity_rank, "
            "group_opened_at, first_alert_at, queued_at) "
            "VALUES (%s, %s, 'QUEUED', %s, %s, %s, now())",
            (investigation_id, service_id, rank, first_alert_at, first_alert_at),
        )
    return investigation_id


def status(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> dict[str, Any]:
    (row,) = sql(
        postgres,
        "SELECT status, outcome, lease_owner, started_at, queued_at, limitations "
        "FROM roottrail.investigation WHERE id = %s",
        investigation_id,
    )
    return row


def expire(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> None:
    sql(
        postgres,
        "UPDATE roottrail.investigation SET lease_expires_at = now() - interval '1 second' "
        "WHERE id = %s",
        investigation_id,
    )


async def test_claims_by_severity_then_age(
    queue: PostgresQueueRepository, postgres: RoottrailPostgres
) -> None:
    svc = service(postgres)
    warning_old = enqueue(postgres, svc, 3, T0)
    critical_new = enqueue(postgres, svc, 1, T0 + timedelta(minutes=5))
    critical_old = enqueue(postgres, svc, 1, T0 + timedelta(minutes=1))

    order = [await queue.claim("w1", max_active=10, lease_ttl=TTL) for _ in range(4)]

    assert [c.id if c else None for c in order] == [critical_old, critical_new, warning_old, None]
    first = order[0]
    assert first is not None
    assert first.lease_owner == "w1"
    assert first.lease_expires_at > first.started_at
    row = status(postgres, critical_old)
    assert row["status"] == "RUNNING"
    assert row["lease_owner"] == "w1"


async def test_global_cap_counts_running_and_reporting(
    queue: PostgresQueueRepository, postgres: RoottrailPostgres
) -> None:
    svc = service(postgres)
    ids = [enqueue(postgres, svc, 2, T0 + timedelta(seconds=i)) for i in range(3)]
    assert await queue.claim("w1", max_active=2, lease_ttl=TTL) is not None
    assert await queue.claim("w2", max_active=2, lease_ttl=TTL) is not None
    assert await queue.claim("w3", max_active=2, lease_ttl=TTL) is None, "a third replica waits"

    sql(postgres, "UPDATE roottrail.investigation SET status = 'REPORTING' WHERE id = %s", ids[0])
    assert await queue.claim("w3", max_active=2, lease_ttl=TTL) is None
    sql(
        postgres,
        "UPDATE roottrail.investigation SET status = 'COMPLETED', outcome = 'RCA' WHERE id = %s",
        ids[0],
    )
    claimed = await queue.claim("w3", max_active=2, lease_ttl=TTL)
    assert claimed is not None
    assert claimed.id == ids[2]


async def test_concurrent_claims_never_take_the_same_investigation(
    queue: PostgresQueueRepository, postgres: RoottrailPostgres
) -> None:
    svc = service(postgres)
    ids = {enqueue(postgres, svc, 2, T0 + timedelta(seconds=i)) for i in range(6)}
    claims = await asyncio.gather(
        *(queue.claim(f"w{i}", max_active=4, lease_ttl=TTL) for i in range(8))
    )
    claimed = [c.id for c in claims if c is not None]
    assert len(claimed) == 4, "the cap holds across concurrent claimers"
    assert len(set(claimed)) == 4
    assert set(claimed) <= ids


async def test_kill_switches_are_skipped_at_dequeue(
    queue: PostgresQueueRepository, postgres: RoottrailPostgres
) -> None:
    stopped, running = service(postgres), service(postgres)
    blocked = enqueue(postgres, stopped, 1, T0)
    allowed = enqueue(postgres, running, 5, T0)
    sql(
        postgres,
        "INSERT INTO roottrail.kill_switch (scope, active, reason, changed_by) "
        "VALUES (%s, true, 'test', 'tester')",
        f"SERVICE:{stopped}",
    )
    claimed = await queue.claim("w1", max_active=10, lease_ttl=TTL)
    assert claimed is not None
    assert claimed.id == allowed
    assert await queue.claim("w1", max_active=10, lease_ttl=TTL) is None
    assert status(postgres, blocked)["status"] == "QUEUED", "stays queued until release"

    sql(postgres, "UPDATE roottrail.kill_switch SET active = true WHERE scope = 'GLOBAL'")
    sql(postgres, "UPDATE roottrail.kill_switch SET active = false WHERE scope <> 'GLOBAL'")
    assert await queue.claim("w1", max_active=10, lease_ttl=TTL) is None
    sql(postgres, "UPDATE roottrail.kill_switch SET active = false")
    released = await queue.claim("w1", max_active=10, lease_ttl=TTL)
    assert released is not None
    assert released.id == blocked


async def test_heartbeat_only_for_the_owner(
    queue: PostgresQueueRepository, postgres: RoottrailPostgres
) -> None:
    investigation = enqueue(postgres, service(postgres), 1, T0)
    claimed = await queue.claim("w1", max_active=10, lease_ttl=TTL)
    assert claimed is not None
    assert await queue.heartbeat(investigation, "w1", TTL)
    assert not await queue.heartbeat(investigation, "w2", TTL)


async def test_heartbeat_after_completed_keeps_ownership_until_release(
    queue: PostgresQueueRepository, postgres: RoottrailPostgres
) -> None:
    """Regression (T187a): the run delivers the RCA after `COMPLETED`; a heartbeat in that window
    must not report the lease as lost (which cancelled the delivery and posted it ~2 min late)."""
    investigation = enqueue(postgres, service(postgres), 1, T0)
    assert await queue.claim("w1", max_active=10, lease_ttl=TTL) is not None
    sql(
        postgres,
        "UPDATE roottrail.investigation SET status = 'COMPLETED', outcome = 'RCA', "
        "completed_at = now() WHERE id = %s",
        investigation,
    )
    before = sql(
        postgres,
        "SELECT lease_expires_at FROM roottrail.investigation WHERE id = %s",
        investigation,
    )[0]["lease_expires_at"]
    assert await queue.heartbeat(investigation, "w1", TTL)
    assert not await queue.heartbeat(investigation, "w2", TTL)
    after = sql(
        postgres,
        "SELECT lease_expires_at FROM roottrail.investigation WHERE id = %s",
        investigation,
    )[0]["lease_expires_at"]
    assert after == before, "a finished investigation's lease is not extended"
    await queue.release(investigation, "w1")
    assert not await queue.heartbeat(investigation, "w1", TTL)


async def test_heartbeat_during_post_completion_delivery_does_not_cancel_the_run(
    queue: PostgresQueueRepository, postgres: RoottrailPostgres
) -> None:
    """Regression (T187a): the worker's heartbeat fires while the pipeline delivers after
    `COMPLETED`; the run must finish undisturbed."""
    investigation = enqueue(postgres, service(postgres), 1, T0)
    delivered: list[uuid.UUID] = []

    async def run(claim: ClaimedInvestigation, token: CancelToken) -> None:
        del token
        sql(
            postgres,
            "UPDATE roottrail.investigation SET status = 'COMPLETED', outcome = 'RCA', "
            "completed_at = now() WHERE id = %s",
            claim.id,
        )
        await asyncio.sleep(0.5)  # "delivery": several heartbeats fire meanwhile
        delivered.append(claim.id)

    settings = QueueSettings(
        heartbeat_interval=timedelta(milliseconds=100),
        lease_ttl=timedelta(seconds=1),
        poll_interval=timedelta(milliseconds=50),
    )
    worker = InvestigationWorker(queue, run, owner="worker-hb", settings=settings)
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run(stop))
    for _ in range(100):
        if delivered:
            break
        await asyncio.sleep(0.05)
    stop.set()
    await task

    assert delivered == [investigation]
    row = status(postgres, investigation)
    assert row["status"] == "COMPLETED"
    assert row["lease_owner"] is None


async def test_expired_lease_requeues_once_then_fails(
    queue: PostgresQueueRepository, postgres: RoottrailPostgres
) -> None:
    investigation = enqueue(postgres, service(postgres), 1, T0)
    await queue.claim("crashed-1", max_active=10, lease_ttl=TTL)
    first_start = status(postgres, investigation)["started_at"]

    expire(postgres, investigation)
    report = await queue.recover_expired()
    assert report.requeued == (investigation,)
    row = status(postgres, investigation)
    assert row["status"] == "QUEUED"
    assert row["lease_owner"] is None

    again = await queue.claim("crashed-2", max_active=10, lease_ttl=TTL)
    assert again is not None
    assert again.id == investigation
    assert again.started_at == first_start, "started_at is the first start"

    expire(postgres, investigation)
    report = await queue.recover_expired()
    assert report.failed == (investigation,)
    row = status(postgres, investigation)
    assert row["status"] == "FAILED"
    assert row["outcome"] == "FAILED"
    assert row["lease_owner"] is None
    assert row["limitations"][-1]["problem"] == LEASE_EXPIRED


async def test_expired_reporting_fails(
    queue: PostgresQueueRepository, postgres: RoottrailPostgres
) -> None:
    investigation = enqueue(postgres, service(postgres), 1, T0)
    await queue.claim("w1", max_active=10, lease_ttl=TTL)
    sql(
        postgres,
        "UPDATE roottrail.investigation SET status = 'REPORTING' WHERE id = %s",
        investigation,
    )
    expire(postgres, investigation)
    report = await queue.recover_expired()
    assert report.failed == (investigation,)


async def test_unfinished_run_is_failed_and_lease_released(
    queue: PostgresQueueRepository, postgres: RoottrailPostgres
) -> None:
    investigation = enqueue(postgres, service(postgres), 1, T0)
    await queue.claim("w1", max_active=10, lease_ttl=TTL)
    assert not await queue.fail_if_unfinished(investigation, "w2", WORKER_ERROR)
    assert await queue.fail_if_unfinished(investigation, "w1", WORKER_ERROR)
    row = status(postgres, investigation)
    assert row["status"] == "FAILED"
    assert row["limitations"][-1]["problem"] == WORKER_ERROR

    finished = enqueue(postgres, service(postgres), 1, T0)
    await queue.claim("w1", max_active=10, lease_ttl=TTL)
    sql(
        postgres,
        "UPDATE roottrail.investigation SET status = 'REPORTING' WHERE id = %s; ",
        finished,
    )
    sql(
        postgres,
        "UPDATE roottrail.investigation SET status = 'COMPLETED', outcome = 'RCA' WHERE id = %s",
        finished,
    )
    await queue.release(finished, "w1")
    assert status(postgres, finished)["lease_owner"] is None


async def test_worker_runs_claimed_investigations_end_to_end(
    queue: PostgresQueueRepository, postgres: RoottrailPostgres
) -> None:
    svc = service(postgres)
    ids = {enqueue(postgres, svc, 2, T0 + timedelta(seconds=i)) for i in range(3)}
    seen: list[uuid.UUID] = []

    async def run(claim: ClaimedInvestigation, token: CancelToken) -> None:
        del token
        seen.append(claim.id)
        sql(
            postgres,
            "UPDATE roottrail.investigation SET status = 'REPORTING' WHERE id = %s",
            claim.id,
        )
        sql(
            postgres,
            "UPDATE roottrail.investigation SET status = 'COMPLETED', outcome = 'RCA', "
            "completed_at = now() WHERE id = %s",
            claim.id,
        )

    settings = QueueSettings(max_concurrent=2, poll_interval=timedelta(milliseconds=50))
    worker = InvestigationWorker(queue, run, owner="worker-it", settings=settings)
    stop = asyncio.Event()
    task = asyncio.create_task(worker.run(stop))
    for _ in range(200):
        if set(seen) == ids:
            break
        await asyncio.sleep(0.05)
    stop.set()
    await task

    assert set(seen) == ids
    for investigation in ids:
        row = status(postgres, investigation)
        assert row["status"] == "COMPLETED"
        assert row["lease_owner"] is None


# --- T106: kill switch, fail closed (FR-038) ---------------------------------------------------


def db_now(postgres: RoottrailPostgres) -> datetime:
    (row,) = sql(postgres, "SELECT now() AS now")
    now: datetime = row["now"]
    return now


def halted_row(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> dict[str, Any]:
    (row,) = sql(
        postgres,
        "SELECT status, lease_owner, completed_at, verification_status, excluded_from_accuracy, "
        "limitations FROM roottrail.investigation WHERE id = %s",
        investigation_id,
    )
    return row


async def test_leases_expired_in_the_unconfirmed_window_are_halted_not_requeued(
    queue: PostgresQueueRepository, postgres: RoottrailPostgres
) -> None:
    svc = service(postgres)
    outage = enqueue(postgres, svc, 1, T0)
    crashed = enqueue(postgres, svc, 1, T0 + timedelta(seconds=1))
    await queue.claim("w1", max_active=10, lease_ttl=TTL)
    await queue.claim("w2", max_active=10, lease_ttl=TTL)
    expire(postgres, outage)  # expired a second ago: inside the window
    sql(
        postgres,
        "UPDATE roottrail.investigation SET lease_expires_at = now() - interval '1 hour' "
        "WHERE id = %s",
        crashed,
    )
    window_start = db_now(postgres) - timedelta(seconds=10)

    report = await queue.recover_expired(halt_since=lambda: window_start)

    assert report.halted == (outage,)
    assert report.requeued == (crashed,), "an expiry before the window is a crash: re-queued"
    row = halted_row(postgres, outage)
    assert row["status"] == "HALTED"
    assert row["lease_owner"] is None
    assert row["completed_at"] is not None
    assert row["verification_status"] == "UNVERIFIED_KILL_SWITCH"
    assert row["excluded_from_accuracy"] is True
    assert row["limitations"][-1]["problem"] == KILL_SWITCH_UNCONFIRMED
    assert row["limitations"][-1]["source"] == "kill-switch"


async def test_owner_halts_its_unfinished_investigation(
    queue: PostgresQueueRepository, postgres: RoottrailPostgres
) -> None:
    investigation = enqueue(postgres, service(postgres), 1, T0)
    await queue.claim("w1", max_active=10, lease_ttl=TTL)

    assert not await queue.halt_if_unfinished(investigation, "w2", KILL_SWITCH), "not the owner"
    assert await queue.halt_if_unfinished(investigation, "w1", KILL_SWITCH)
    assert not await queue.halt_if_unfinished(investigation, "w1", KILL_SWITCH), "already ended"
    row = halted_row(postgres, investigation)
    assert row["status"] == "HALTED"
    assert row["limitations"][-1]["problem"] == KILL_SWITCH
    await queue.release(investigation, "w1")
