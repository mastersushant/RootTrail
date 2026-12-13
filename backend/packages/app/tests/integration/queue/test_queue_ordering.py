"""T156: queue ordering, the global concurrency cap across worker processes, and expired leases
(US5, FR-018, research R12).

- Claims are ordered by severity, then age (`first_alert_at`), across services and claimers.
- Two workers, each with its own engine (its own connections, as two worker processes would have),
  claim from the same queue: together they never run more than the global cap, although each
  would run that many on its own.
- An expired lease is re-queued once, then the investigation is `FAILED` (`LEASE_EXPIRED`), also
  when the intake's clock (which sets `queued_at`) runs ahead of the database clock.
"""

import asyncio
import uuid
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

import psycopg.rows
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_investigation.pipeline.cancellation import CancelToken
from roottrail_investigation.queue import (
    LEASE_EXPIRED,
    ClaimedInvestigation,
    InvestigationWorker,
    PostgresQueueRepository,
    QueueSettings,
)

pytestmark = pytest.mark.integration

TTL = timedelta(seconds=30)
T0 = datetime(2026, 12, 11, 8, 0, tzinfo=UTC)
CAP = 3


def sql(postgres: RoottrailPostgres, statement: str, *params: object) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(statement, params)  # pyright: ignore[reportArgumentType]
        return list(cur.fetchall()) if cur.description else []


PARK = (
    "UPDATE roottrail.investigation SET status = 'FAILED', outcome = 'FAILED', "
    "lease_owner = NULL, lease_expires_at = NULL "
    "WHERE status IN ('QUEUED', 'RUNNING', 'REPORTING')"
)


@pytest.fixture
def quiet_queue(postgres: RoottrailPostgres) -> Iterator[None]:
    """The session database is shared: park other tests' active work and switches."""
    sql(postgres, PARK)
    sql(postgres, "UPDATE roottrail.kill_switch SET active = false")
    yield
    sql(postgres, PARK)
    sql(postgres, "UPDATE roottrail.kill_switch SET active = false")


@pytest.fixture
async def engines(
    postgres: RoottrailPostgres, quiet_queue: None
) -> AsyncIterator[tuple[AsyncEngine, AsyncEngine]]:
    """Two independent engines: two workers' separate connection pools."""
    del quiet_queue
    first, second = postgres.engine(DbRole.APP), postgres.engine(DbRole.APP)
    try:
        yield first, second
    finally:
        await first.dispose()
        await second.dispose()


def service(postgres: RoottrailPostgres) -> uuid.UUID:
    service_id = uuid.uuid4()
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
            "budget_max_tokens, budget_max_tool_calls) VALUES (%s, %s, 'Q', 'chan', 30000, 10)",
            (service_id, f"order-{service_id.hex[:10]}"),
        )
    return service_id


def enqueue(
    postgres: RoottrailPostgres,
    service_id: uuid.UUID,
    rank: int,
    first_alert_at: datetime,
    *,
    queued_ahead: timedelta = timedelta(0),
) -> uuid.UUID:
    """`queued_ahead`: the intake sets `queued_at` from its own clock, which may run ahead of the
    database's."""
    investigation_id = uuid.uuid4()
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.investigation (id, service_id, status, severity_rank, "
            "group_opened_at, first_alert_at, queued_at) "
            "VALUES (%s, %s, 'QUEUED', %s, %s, %s, now() + %s)",
            (investigation_id, service_id, rank, first_alert_at, first_alert_at, queued_ahead),
        )
    return investigation_id


def row(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> dict[str, Any]:
    (found,) = sql(
        postgres,
        "SELECT status, outcome, lease_owner, limitations FROM roottrail.investigation "
        "WHERE id = %s",
        investigation_id,
    )
    return found


def expire(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> None:
    sql(
        postgres,
        "UPDATE roottrail.investigation SET lease_expires_at = now() - interval '1 second' "
        "WHERE id = %s",
        investigation_id,
    )


def active(postgres: RoottrailPostgres) -> int:
    (found,) = sql(
        postgres,
        "SELECT count(*) AS n FROM roottrail.investigation "
        "WHERE status IN ('RUNNING', 'REPORTING')",
    )
    return int(found["n"])


async def test_claims_follow_severity_then_age_across_services_and_claimers(
    engines: tuple[AsyncEngine, AsyncEngine], postgres: RoottrailPostgres
) -> None:
    a, b = service(postgres), service(postgres)
    expected = [
        enqueue(postgres, b, 1, T0 + timedelta(minutes=1)),  # critical, oldest
        enqueue(postgres, a, 1, T0 + timedelta(minutes=4)),  # critical, newer
        enqueue(postgres, a, 2, T0),  # warning: after every critical one, oldest first
        enqueue(postgres, b, 2, T0 + timedelta(minutes=2)),
        enqueue(postgres, b, 4, T0 - timedelta(hours=1)),  # info: last, however old
    ]
    first, second = (PostgresQueueRepository(engine) for engine in engines)

    claimed: list[uuid.UUID] = []
    for i in range(len(expected)):
        claimer = first if i % 2 == 0 else second
        claim = await claimer.claim(f"claimer-{i % 2}", max_active=10, lease_ttl=TTL)
        assert claim is not None
        claimed.append(claim.id)

    assert claimed == expected
    assert await first.claim("claimer-0", max_active=10, lease_ttl=TTL) is None
    sql(
        postgres,
        "UPDATE roottrail.investigation SET status = 'FAILED', outcome = 'FAILED', "
        "lease_owner = NULL, lease_expires_at = NULL WHERE id = ANY(%s)",
        claimed,
    )


async def test_two_workers_share_the_global_cap(
    engines: tuple[AsyncEngine, AsyncEngine], postgres: RoottrailPostgres
) -> None:
    svc = service(postgres)
    ids = {enqueue(postgres, svc, 2, T0 + timedelta(seconds=i)) for i in range(8)}
    running: set[uuid.UUID] = set()
    peak = 0
    done: list[uuid.UUID] = []
    owners: dict[uuid.UUID, str] = {}
    release = asyncio.Event()

    def runner(owner: str) -> Any:
        async def run(claim: ClaimedInvestigation, token: CancelToken) -> None:
            nonlocal peak
            del token
            owners[claim.id] = owner
            running.add(claim.id)
            peak = max(peak, len(running))
            try:
                await release.wait()
                await asyncio.sleep(0.05)  # leave the others time to try to over-claim
            finally:
                running.discard(claim.id)
            sql(
                postgres,
                "UPDATE roottrail.investigation SET status = 'COMPLETED', outcome = 'RCA', "
                "completed_at = now() WHERE id = %s",
                claim.id,
            )
            done.append(claim.id)

        return run

    # Each worker's own bound equals the global cap: only the claim transaction can stop the
    # second worker from starting another CAP investigations.
    settings = QueueSettings(max_concurrent=CAP, poll_interval=timedelta(milliseconds=20))
    workers = [
        InvestigationWorker(
            PostgresQueueRepository(engine),
            runner(f"worker-{n}"),
            owner=f"worker-{n}",
            settings=settings,
        )
        for n, engine in enumerate(engines)
    ]
    stop = asyncio.Event()
    tasks = [asyncio.create_task(worker.run(stop)) for worker in workers]
    try:
        for _ in range(200):
            if len(running) == CAP:
                break
            await asyncio.sleep(0.02)
        await asyncio.sleep(0.3)  # several more polls by both workers while the cap is full
        assert len(running) == CAP
        assert active(postgres) == CAP
        assert sum(len(worker.running) for worker in workers) == CAP

        release.set()
        for _ in range(400):
            if set(done) == ids:
                break
            assert active(postgres) <= CAP
            await asyncio.sleep(0.02)
    finally:
        release.set()
        stop.set()
        await asyncio.gather(*tasks)

    assert set(done) == ids
    assert len(done) == len(ids), "each investigation ran once"
    assert peak == CAP
    assert set(owners.values()) == {"worker-0", "worker-1"}, "both workers took part"
    for investigation in ids:
        found = row(postgres, investigation)
        assert found["status"] == "COMPLETED"
        assert found["lease_owner"] is None


@pytest.mark.parametrize(
    "intake_clock_ahead",
    [timedelta(0), timedelta(seconds=5)],
    ids=["same-clock", "intake-clock-ahead"],
)
async def test_expired_lease_is_requeued_once_then_failed(
    engines: tuple[AsyncEngine, AsyncEngine],
    postgres: RoottrailPostgres,
    intake_clock_ahead: timedelta,
) -> None:
    crashed_queue, survivor_queue = (PostgresQueueRepository(engine) for engine in engines)
    investigation = enqueue(postgres, service(postgres), 1, T0, queued_ahead=intake_clock_ahead)

    first = await crashed_queue.claim("crashed-worker", max_active=10, lease_ttl=TTL)
    assert first is not None
    assert first.id == investigation
    expire(postgres, investigation)  # the worker died: no more heartbeats

    report = await survivor_queue.recover_expired()
    assert report.requeued == (investigation,), "the first expiry re-queues"
    assert report.failed == ()
    assert row(postgres, investigation)["status"] == "QUEUED"

    second = await survivor_queue.claim("survivor", max_active=10, lease_ttl=TTL)
    assert second is not None
    assert second.id == investigation
    assert second.started_at == first.started_at, "started_at stays the first start"
    expire(postgres, investigation)

    report = await crashed_queue.recover_expired()
    assert report.failed == (investigation,), "the second expiry fails it"
    assert report.requeued == ()
    found = row(postgres, investigation)
    assert found["status"] == "FAILED"
    assert found["outcome"] == "FAILED"
    assert found["lease_owner"] is None
    assert found["limitations"][-1]["problem"] == LEASE_EXPIRED
    assert await survivor_queue.claim("survivor", max_active=10, lease_ttl=TTL) is None
