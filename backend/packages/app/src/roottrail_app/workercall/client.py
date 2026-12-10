"""API side of the worker-call queue (plan P15, research R18, T052a).

`roottrail-api` holds no connector credentials, so an `/mcp` tool call is handed to the worker: the
client inserts a `PENDING` `worker_call` row and sends `NOTIFY roottrail_worker_call` in the same
transaction, then awaits `NOTIFY roottrail_worker_call_done` carrying the id, with a polling
fallback (`roottrail.worker-call.poll-interval`, 500 ms), for at most
`roottrail.worker-call.mcp-timeout` (60 s). On timeout it marks the row `CANCELLED` (a running call
is then cancelled by the worker, connector contract C4) and raises `WorkerCallTimeoutError`.
"""

import asyncio
import contextlib
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy import func, insert, select, update
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from roottrail_app.config.worker_call_settings import WorkerCallSettings
from roottrail_app.workercall.listener import NotificationListener
from roottrail_app.workercall.tables import (
    WORKER_CALL_CHANNEL,
    WORKER_CALL_DONE_CHANNEL,
    worker_call,
)
from roottrail_domain.clock import Clock, SystemClock
from roottrail_domain.model import WorkerCallKind, WorkerCallStatus

TERMINAL_STATUSES = frozenset(
    {
        WorkerCallStatus.SUCCEEDED,
        WorkerCallStatus.FAILED,
        WorkerCallStatus.CANCELLED,
        WorkerCallStatus.TIMED_OUT,
    }
)


@dataclass(frozen=True, slots=True)
class WorkerCallRequest:
    """A call to hand to the worker; `request` holds arguments already validated by the API."""

    kind: WorkerCallKind
    requested_by: str
    requested_groups: frozenset[str]
    service_id: uuid.UUID
    tool: str
    request: Mapping[str, object]
    investigation_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class WorkerCallOutcome:
    id: uuid.UUID
    status: WorkerCallStatus
    result: Mapping[str, object] | None
    error_code: str | None


class WorkerCallTimeoutError(Exception):
    """No worker completed the call in time; the row is `CANCELLED`."""

    def __init__(self, call_id: uuid.UUID) -> None:
        super().__init__(f"worker call {call_id} timed out")
        self.call_id = call_id


async def notify(conn: AsyncConnection, channel: str, payload: str) -> None:
    """`pg_notify` inside the caller's transaction (delivered on commit)."""
    await conn.execute(select(func.pg_notify(channel, payload)))


@dataclass(slots=True)
class _Waiters:
    events: dict[str, asyncio.Event] = field(default_factory=lambda: dict[str, asyncio.Event]())

    def on_done(self, payload: str) -> None:
        event = self.events.get(payload)
        if event is not None:
            event.set()


class WorkerCallClient:
    """Enqueue a worker call and await its completion."""

    def __init__(
        self,
        engine: AsyncEngine,
        settings: WorkerCallSettings,
        *,
        listener: NotificationListener | None = None,
        clock: Clock | None = None,
    ) -> None:
        self._engine = engine
        self._settings = settings
        self._listener = listener
        self._clock: Clock = clock or SystemClock()
        self._waiters = _Waiters()
        if listener is not None:
            listener.add_handler(WORKER_CALL_DONE_CHANNEL, self._waiters.on_done)

    async def call(self, request: WorkerCallRequest) -> WorkerCallOutcome:
        """Enqueue `request` and return its outcome; `WorkerCallTimeoutError` on timeout."""
        call_id = uuid.uuid4()
        done = asyncio.Event()
        key = str(call_id)
        self._waiters.events[key] = done
        try:
            created_at = self._clock.now()
            deadline_at = created_at + self._settings.mcp_timeout
            await self._enqueue(call_id, request, created_at, deadline_at)
            return await self._await(call_id, done)
        finally:
            self._waiters.events.pop(key, None)

    async def _enqueue(
        self,
        call_id: uuid.UUID,
        request: WorkerCallRequest,
        created_at: datetime,
        deadline_at: datetime,
    ) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(worker_call).values(
                    id=call_id,
                    kind=request.kind.value,
                    status=WorkerCallStatus.PENDING.value,
                    requested_by=request.requested_by,
                    requested_groups=sorted(request.requested_groups),
                    service_id=request.service_id,
                    investigation_id=request.investigation_id,
                    tool=request.tool,
                    request=dict(request.request),
                    created_at=created_at,
                    deadline_at=deadline_at,
                )
            )
            await notify(conn, WORKER_CALL_CHANNEL, str(call_id))

    async def _await(self, call_id: uuid.UUID, done: asyncio.Event) -> WorkerCallOutcome:
        loop = asyncio.get_running_loop()
        give_up_at = loop.time() + self._settings.mcp_timeout.total_seconds()
        poll = self._settings.poll_interval.total_seconds()
        while True:
            outcome = await self._read(call_id)
            if outcome is not None and outcome.status in TERMINAL_STATUSES:
                return outcome
            remaining = give_up_at - loop.time()
            if remaining <= 0:
                break
            done.clear()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(done.wait(), timeout=min(poll, remaining))
        return await self._cancel(call_id)

    async def _read(self, call_id: uuid.UUID) -> WorkerCallOutcome | None:
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    select(
                        worker_call.c.status, worker_call.c.result, worker_call.c.error_code
                    ).where(worker_call.c.id == call_id)
                )
            ).one_or_none()
        if row is None:
            return None
        return WorkerCallOutcome(
            id=call_id,
            status=WorkerCallStatus(row.status),
            result=row.result,
            error_code=row.error_code,
        )

    async def _cancel(self, call_id: uuid.UUID) -> WorkerCallOutcome:
        async with self._engine.begin() as conn:
            cancelled = (
                await conn.execute(
                    update(worker_call)
                    .where(
                        worker_call.c.id == call_id,
                        worker_call.c.status.in_(
                            (WorkerCallStatus.PENDING.value, WorkerCallStatus.RUNNING.value)
                        ),
                    )
                    .values(
                        status=WorkerCallStatus.CANCELLED.value,
                        completed_at=self._clock.now(),
                        result=None,
                    )
                    .returning(worker_call.c.id)
                )
            ).one_or_none()
            if cancelled is not None:
                # Wakes the executor running it, which cancels the connector call (C4).
                await notify(conn, WORKER_CALL_DONE_CHANNEL, str(call_id))
        if cancelled is not None:
            raise WorkerCallTimeoutError(call_id)
        # Completed between the last read and the cancel: return what the worker stored.
        outcome = await self._read(call_id)
        if outcome is None or outcome.status not in TERMINAL_STATUSES:
            raise WorkerCallTimeoutError(call_id)
        return outcome
