"""T052b: the worker-call queue for `/mcp` tool calls against real Postgres (plan P15, R18).

- a call enqueued by the client is executed by one of two concurrent executors exactly once and its
  result is returned within the timeout;
- with no worker running the client times out, the row becomes `CANCELLED` and a late worker never
  executes it; cancelling a running call cancels the handler (connector contract C4);
- a call past `deadline_at` becomes `TIMED_OUT`;
- executor slots are the executor's own (4 per replica by default), independent of the
  investigation concurrency cap;
- stored results contain no seeded canary secret (the redactor runs before the row is written);
- rows completed longer ago than the retention are deleted by the retention purge.
"""

import asyncio
import uuid
from collections import Counter
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import insert, select, text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.config.worker_call_settings import WorkerCallSettings
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.workercall.client import (
    WorkerCallClient,
    WorkerCallRequest,
    WorkerCallTimeoutError,
)
from roottrail_app.workercall.executor import (
    ABANDONED_GRACE,
    ClaimedWorkerCall,
    WorkerCallExecutor,
    WorkerCallFailedError,
    WorkerCallHandler,
)
from roottrail_app.workercall.listener import NotificationListener
from roottrail_app.workercall.retention import purge_completed_worker_calls
from roottrail_app.workercall.sanitizer import RedactingResultSanitizer
from roottrail_app.workercall.tables import (
    WORKER_CALL_CHANNEL,
    WORKER_CALL_DONE_CHANNEL,
    worker_call,
)
from roottrail_domain.model import WorkerCallKind, WorkerCallStatus
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

pytestmark = pytest.mark.integration

CANARY = "AKIAIOSFODNN7CANARYQ"  # AWS access key id shape: must never reach the row
SETTINGS = WorkerCallSettings(
    mcp_timeout=timedelta(seconds=10), poll_interval=timedelta(milliseconds=100)
)
SANITIZER = RedactingResultSanitizer(PipelineRedactor(HmacPseudonymiser(b"k" * 32)))


@pytest.fixture
async def engine(postgres: RoottrailPostgres) -> AsyncIterator[AsyncEngine]:
    engine = postgres.engine(DbRole.APP)
    async with engine.begin() as conn:
        await conn.execute(text("DELETE FROM roottrail.worker_call"))
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def service_id(engine: AsyncEngine) -> uuid.UUID:
    sid = uuid.uuid4()
    async with engine.begin() as conn:
        await conn.execute(
            text(
                "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref,"
                " budget_max_tokens, budget_max_tool_calls)"
                " VALUES (:id, :key, 'Worker call test', 'shadow', 1000, 10)"
            ),
            {"id": sid, "key": f"wc-{sid.hex[:12]}"},
        )
    return sid


@pytest.fixture
async def listener(postgres: RoottrailPostgres) -> AsyncIterator[NotificationListener]:
    listener = NotificationListener(
        postgres.conninfo(DbRole.APP), [WORKER_CALL_CHANNEL, WORKER_CALL_DONE_CHANNEL]
    )
    listener.start()
    assert await listener.wait_listening(10)
    try:
        yield listener
    finally:
        await listener.stop()


def request_for(service_id: uuid.UUID, tool: str = "metrics.instant_query") -> WorkerCallRequest:
    return WorkerCallRequest(
        kind=WorkerCallKind.MCP_TOOL_CALL,
        requested_by="alice",
        requested_groups=frozenset({"ops"}),
        service_id=service_id,
        tool=tool,
        request={"query": "up"},
    )


def executor(
    engine: AsyncEngine,
    handler: WorkerCallHandler,
    *,
    replica: str,
    listener: NotificationListener | None = None,
    settings: WorkerCallSettings = SETTINGS,
) -> WorkerCallExecutor:
    return WorkerCallExecutor(
        engine,
        settings,
        {WorkerCallKind.MCP_TOOL_CALL: handler},
        SANITIZER,
        replica_id=replica,
        listener=listener,
    )


async def status_of(engine: AsyncEngine, call_id: uuid.UUID) -> str:
    async with engine.connect() as conn:
        return (
            await conn.execute(select(worker_call.c.status).where(worker_call.c.id == call_id))
        ).scalar_one()


async def test_two_executors_run_each_call_exactly_once(
    engine: AsyncEngine, service_id: uuid.UUID, listener: NotificationListener
) -> None:
    executions: Counter[uuid.UUID] = Counter()
    replicas: dict[uuid.UUID, str] = {}

    def handler_for(replica: str) -> WorkerCallHandler:
        async def handle(call: ClaimedWorkerCall) -> Mapping[str, object]:
            executions[call.id] += 1
            replicas[call.id] = replica
            await asyncio.sleep(0.05)
            return {"tool": call.tool, "query": call.request["query"]}

        return handle

    stop = asyncio.Event()
    workers = [
        asyncio.create_task(
            executor(engine, handler_for(name), replica=name, listener=listener).run(stop)
        )
        for name in ("worker-a", "worker-b")
    ]
    client = WorkerCallClient(engine, SETTINGS, listener=listener)
    try:
        outcomes = await asyncio.wait_for(
            asyncio.gather(*(client.call(request_for(service_id)) for _ in range(12))),
            timeout=SETTINGS.mcp_timeout.total_seconds(),
        )
    finally:
        stop.set()
        await asyncio.gather(*workers)
    assert all(o.status is WorkerCallStatus.SUCCEEDED for o in outcomes)
    assert all(o.result == {"tool": "metrics.instant_query", "query": "up"} for o in outcomes)
    assert {o.id for o in outcomes} == set(executions)
    assert set(executions.values()) == {1}
    async with engine.connect() as conn:
        leases = (await conn.execute(select(worker_call.c.lease_owner))).scalars().all()
    assert set(leases) <= {"worker-a", "worker-b"}
    assert set(replicas.values()) <= {"worker-a", "worker-b"}


async def test_without_worker_the_call_is_cancelled_and_never_executed(
    engine: AsyncEngine, service_id: uuid.UUID, listener: NotificationListener
) -> None:
    short = WorkerCallSettings(
        mcp_timeout=timedelta(seconds=1), poll_interval=timedelta(milliseconds=100)
    )
    client = WorkerCallClient(engine, short, listener=listener)
    with pytest.raises(WorkerCallTimeoutError) as raised:
        await client.call(request_for(service_id))
    call_id = raised.value.call_id
    assert await status_of(engine, call_id) == WorkerCallStatus.CANCELLED

    executed: list[uuid.UUID] = []

    async def handle(call: ClaimedWorkerCall) -> Mapping[str, object]:
        executed.append(call.id)
        return {}

    late = executor(engine, handle, replica="late")
    assert await late.run_once() == 0
    assert executed == []
    assert await status_of(engine, call_id) == WorkerCallStatus.CANCELLED


async def test_cancelling_a_running_call_cancels_the_handler(
    engine: AsyncEngine, service_id: uuid.UUID, listener: NotificationListener
) -> None:
    started, cancelled = asyncio.Event(), asyncio.Event()

    async def slow(call: ClaimedWorkerCall) -> Mapping[str, object]:
        del call
        started.set()
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {}

    stop = asyncio.Event()
    worker = asyncio.create_task(executor(engine, slow, replica="w", listener=listener).run(stop))
    short = WorkerCallSettings(
        mcp_timeout=timedelta(seconds=2), poll_interval=timedelta(milliseconds=100)
    )
    try:
        with pytest.raises(WorkerCallTimeoutError) as raised:
            await WorkerCallClient(engine, short, listener=listener).call(request_for(service_id))
        assert started.is_set()
        await asyncio.wait_for(cancelled.wait(), timeout=5)
    finally:
        stop.set()
        await worker
    assert await status_of(engine, raised.value.call_id) == WorkerCallStatus.CANCELLED


async def test_unclaimed_call_past_its_deadline_times_out(
    engine: AsyncEngine, service_id: uuid.UUID
) -> None:
    call_id = uuid.uuid4()
    created = datetime.now(UTC) - timedelta(minutes=2)
    async with engine.begin() as conn:
        await conn.execute(
            insert(worker_call).values(
                id=call_id,
                kind=WorkerCallKind.MCP_TOOL_CALL.value,
                status=WorkerCallStatus.PENDING.value,
                requested_by="alice",
                requested_groups=["ops"],
                service_id=service_id,
                tool="logs.search",
                request={},
                created_at=created,
                deadline_at=created + timedelta(seconds=60),
            )
        )
    executed: list[uuid.UUID] = []

    async def handle(call: ClaimedWorkerCall) -> Mapping[str, object]:
        executed.append(call.id)
        return {}

    assert await executor(engine, handle, replica="w").run_once() == 0
    assert executed == []
    assert await status_of(engine, call_id) == WorkerCallStatus.TIMED_OUT


async def test_running_call_whose_api_is_gone_times_out(
    engine: AsyncEngine, service_id: uuid.UUID
) -> None:
    """Nobody cancels (the API replica died): the worker stops the call after deadline + grace."""
    cancelled = asyncio.Event()

    async def slow(call: ClaimedWorkerCall) -> Mapping[str, object]:
        del call
        try:
            await asyncio.sleep(60)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return {}

    call_id = uuid.uuid4()
    created = datetime.now(UTC)
    async with engine.begin() as conn:
        await conn.execute(
            insert(worker_call).values(
                id=call_id,
                kind=WorkerCallKind.MCP_TOOL_CALL.value,
                status=WorkerCallStatus.PENDING.value,
                requested_by="alice",
                requested_groups=["ops"],
                service_id=service_id,
                tool="logs.search",
                request={},
                created_at=created,
                deadline_at=created + timedelta(milliseconds=500),
            )
        )
    stop = asyncio.Event()
    worker = asyncio.create_task(executor(engine, slow, replica="w").run(stop))
    try:
        await asyncio.wait_for(cancelled.wait(), timeout=ABANDONED_GRACE.total_seconds() + 5)
        for _ in range(50):
            if await status_of(engine, call_id) == WorkerCallStatus.TIMED_OUT:
                break
            await asyncio.sleep(0.1)
    finally:
        stop.set()
        await worker
    assert await status_of(engine, call_id) == WorkerCallStatus.TIMED_OUT


async def test_slots_are_the_executors_own(engine: AsyncEngine, service_id: uuid.UUID) -> None:
    gate = asyncio.Event()
    running = 0
    peak = 0

    async def blocking(call: ClaimedWorkerCall) -> Mapping[str, object]:
        nonlocal running, peak
        del call
        running += 1
        peak = max(peak, running)
        await gate.wait()
        running -= 1
        return {"ok": True}

    client = WorkerCallClient(engine, SETTINGS)
    calls = [asyncio.create_task(client.call(request_for(service_id))) for _ in range(6)]
    await asyncio.sleep(0.5)  # all six rows are PENDING
    worker = executor(engine, blocking, replica="w")
    assert SETTINGS.slots == 4
    assert await worker.run_once() == 4  # its own 4 slots, no other cap involved
    assert worker.running_count == 4
    assert await worker.run_once() == 0  # full
    gate.set()
    stop = asyncio.Event()
    loop_task = asyncio.create_task(worker.run(stop))
    outcomes = await asyncio.wait_for(asyncio.gather(*calls), timeout=10)
    stop.set()
    await loop_task
    assert peak == 4
    assert all(o.status is WorkerCallStatus.SUCCEEDED for o in outcomes)


async def test_failed_call_stores_the_error_code(
    engine: AsyncEngine, service_id: uuid.UUID, listener: NotificationListener
) -> None:
    async def deny(call: ClaimedWorkerCall) -> Mapping[str, object]:
        del call
        raise WorkerCallFailedError("POLICY_DENIED")

    stop = asyncio.Event()
    worker = asyncio.create_task(executor(engine, deny, replica="w", listener=listener).run(stop))
    try:
        outcome = await WorkerCallClient(engine, SETTINGS, listener=listener).call(
            request_for(service_id)
        )
    finally:
        stop.set()
        await worker
    assert outcome.status is WorkerCallStatus.FAILED
    assert outcome.error_code == "POLICY_DENIED"
    assert outcome.result is None


async def test_results_contain_no_canary_secret(
    engine: AsyncEngine, service_id: uuid.UUID, listener: NotificationListener
) -> None:
    async def leaky(call: ClaimedWorkerCall) -> Mapping[str, object]:
        del call
        return {"lines": [f"aws_access_key_id={CANARY}", "ok"], "note": f"key {CANARY}"}

    stop = asyncio.Event()
    worker = asyncio.create_task(executor(engine, leaky, replica="w", listener=listener).run(stop))
    try:
        outcome = await WorkerCallClient(engine, SETTINGS, listener=listener).call(
            request_for(service_id)
        )
    finally:
        stop.set()
        await worker
    assert outcome.status is WorkerCallStatus.SUCCEEDED
    async with engine.connect() as conn:
        stored = (
            await conn.execute(
                text("SELECT result::text FROM roottrail.worker_call WHERE id = :id"),
                {"id": outcome.id},
            )
        ).scalar_one()
    assert CANARY not in stored
    assert CANARY not in str(outcome.result)


async def test_retention_deletes_only_old_completed_rows(
    engine: AsyncEngine, service_id: uuid.UUID
) -> None:
    now = datetime.now(UTC)

    def row(status: WorkerCallStatus, completed_hours_ago: float | None) -> dict[str, object]:
        created = now - timedelta(hours=48)
        values: dict[str, object] = {
            "id": uuid.uuid4(),
            "kind": WorkerCallKind.MCP_TOOL_CALL.value,
            "status": status.value,
            "requested_by": "alice",
            "requested_groups": [],
            "service_id": service_id,
            "tool": "k8s.events",
            "request": {},
            "created_at": created,
            "deadline_at": created + timedelta(seconds=60),
        }
        values["completed_at"] = (
            None if completed_hours_ago is None else now - timedelta(hours=completed_hours_ago)
        )
        values["result"] = {} if status is WorkerCallStatus.SUCCEEDED else None
        return values

    old = row(WorkerCallStatus.SUCCEEDED, 25)
    old_cancelled = row(WorkerCallStatus.CANCELLED, 30)
    recent = row(WorkerCallStatus.SUCCEEDED, 1)
    pending = row(WorkerCallStatus.PENDING, None)
    async with engine.begin() as conn:
        await conn.execute(insert(worker_call), [old, old_cancelled, recent, pending])
    deleted = await purge_completed_worker_calls(
        engine, now=now, retention=timedelta(hours=SETTINGS.retention_hours)
    )
    assert deleted == 2
    async with engine.connect() as conn:
        remaining = set((await conn.execute(select(worker_call.c.id))).scalars().all())
    assert remaining == {recent["id"], pending["id"]}
