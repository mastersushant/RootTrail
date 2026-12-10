"""Worker side of the worker-call queue (plan P15, research R18, T052a).

`roottrail-worker` claims `PENDING` rows with `FOR UPDATE SKIP LOCKED` in its own slots
(`roottrail.worker-call.slots`, default 4 per replica), separate from the investigation
concurrency cap, and dispatches each to the handler registered for its kind (`MCP_TOOL_CALL` →
the MCP tool executor, T181a). Kinds without a registered handler are never claimed, so such calls
time out instead of failing in a half-wired worker.

- A row whose `deadline_at` has passed is never started; unclaimed (or abandoned) overdue rows are
  marked `TIMED_OUT`.
- A running call is cancelled (asyncio cancellation, connector contract C4) when the API marks it
  `CANCELLED` (notification on `roottrail_worker_call_done`, with a polling fallback) or when its
  deadline passes (`TIMED_OUT`).
- The result passes the configured `ResultSanitizer` (the redactor, bound by the wiring) before it
  is stored, so only redacted content reaches the row even if a handler slipped.
- Every completion sends `NOTIFY roottrail_worker_call_done` with the id.
"""

import asyncio
import contextlib
import uuid
from collections.abc import Callable, Coroutine, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Final, Protocol

import structlog
from sqlalchemy import and_, or_, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.config.worker_call_settings import WorkerCallSettings
from roottrail_app.workercall.client import notify
from roottrail_app.workercall.listener import NotificationListener
from roottrail_app.workercall.tables import (
    WORKER_CALL_CHANNEL,
    WORKER_CALL_DONE_CHANNEL,
    worker_call,
)
from roottrail_domain.clock import Clock, SystemClock
from roottrail_domain.model import WorkerCallKind, WorkerCallStatus

_log = structlog.get_logger(__name__)

INTERNAL_ERROR: Final = "INTERNAL_ERROR"
"""Error code for an unexpected handler failure (details are logged by type only)."""

ABANDONED_GRACE: Final = timedelta(seconds=5)
"""Past its deadline by this much, a running call is stopped by the worker itself (`TIMED_OUT`),
and a `RUNNING` row is treated as abandoned by a dead replica."""


@dataclass(frozen=True, slots=True)
class ClaimedWorkerCall:
    """A call this replica is executing."""

    id: uuid.UUID
    kind: WorkerCallKind
    requested_by: str
    requested_groups: frozenset[str]
    service_id: uuid.UUID | None
    investigation_id: uuid.UUID | None
    tool: str | None
    request: Mapping[str, object]
    created_at: datetime
    deadline_at: datetime


class WorkerCallFailedError(Exception):
    """Raised by a handler to fail a call with a data-model `WorkerCall.error_code`.

    Codes: a `ConnectorError` subclass name, `POLICY_DENIED`, `BUDGET_EXHAUSTED` or
    `KILL_SWITCH_ACTIVE`.
    """

    def __init__(self, error_code: str) -> None:
        super().__init__(error_code)
        self.error_code = error_code


WorkerCallHandler = Callable[[ClaimedWorkerCall], Coroutine[object, object, Mapping[str, object]]]
"""Executes a call and returns its (redacted, capped) result; may raise `WorkerCallFailedError`."""


class ResultSanitizer(Protocol):
    """Last redaction pass over a result before it is stored."""

    def __call__(
        self, call: ClaimedWorkerCall, result: Mapping[str, object]
    ) -> dict[str, object]: ...


class WorkerCallExecutor:
    """Claims and executes worker calls until stopped."""

    def __init__(
        self,
        engine: AsyncEngine,
        settings: WorkerCallSettings,
        handlers: Mapping[WorkerCallKind, WorkerCallHandler],
        sanitizer: ResultSanitizer,
        *,
        replica_id: str,
        listener: NotificationListener | None = None,
        clock: Clock | None = None,
    ) -> None:
        if not replica_id:
            msg = "replica_id must not be empty"
            raise ValueError(msg)
        self._engine = engine
        self._settings = settings
        self._handlers = dict(handlers)
        self._sanitizer = sanitizer
        self._replica_id = replica_id
        self._listener = listener
        self._clock: Clock = clock or SystemClock()
        self._slots = asyncio.Semaphore(settings.slots)
        self._wake = asyncio.Event()
        self._running: dict[uuid.UUID, asyncio.Task[None]] = {}
        self._cancel_signals: dict[str, asyncio.Event] = {}

    @property
    def running_count(self) -> int:
        return len(self._running)

    # -- notifications -----------------------------------------------------------------------

    def _on_new_call(self, _payload: str) -> None:
        self._wake.set()

    def _on_call_done(self, payload: str) -> None:
        signal = self._cancel_signals.get(payload)
        if signal is not None:
            signal.set()

    # -- main loop ---------------------------------------------------------------------------

    async def run(self, stop: asyncio.Event) -> None:
        """Run until `stop` is set; running calls are cancelled and handed back on stop."""
        if self._listener is not None:
            self._listener.add_handler(WORKER_CALL_CHANNEL, self._on_new_call)
            self._listener.add_handler(WORKER_CALL_DONE_CHANNEL, self._on_call_done)
        try:
            while not stop.is_set():
                await self.run_once()
                self._wake.clear()
                waiters = [
                    asyncio.ensure_future(stop.wait()),
                    asyncio.ensure_future(self._wake.wait()),
                ]
                _, pending = await asyncio.wait(
                    waiters,
                    timeout=self._settings.poll_interval.total_seconds(),
                    return_when=asyncio.FIRST_COMPLETED,
                )
                for waiter in pending:
                    waiter.cancel()
        finally:
            if self._listener is not None:
                self._listener.remove_handler(WORKER_CALL_CHANNEL, self._on_new_call)
                self._listener.remove_handler(WORKER_CALL_DONE_CHANNEL, self._on_call_done)
            await self._shutdown()

    async def run_once(self) -> int:
        """Expire overdue rows and fill free slots; returns how many calls were started."""
        await self.expire_overdue()
        started = 0
        while not self._slots.locked() and self._handlers:
            await self._slots.acquire()
            try:
                call = await self._claim()
            except BaseException:
                self._slots.release()
                raise
            if call is None:
                self._slots.release()
                break
            task = asyncio.create_task(self._execute(call), name=f"worker-call-{call.id}")
            self._running[call.id] = task
            started += 1
        return started

    async def _shutdown(self) -> None:
        tasks = list(self._running.values())
        for task in tasks:
            task.cancel()
        for task in tasks:
            with contextlib.suppress(asyncio.CancelledError):
                await task

    # -- database steps ----------------------------------------------------------------------

    async def expire_overdue(self) -> int:
        """Mark unclaimed (or abandoned) calls past their deadline `TIMED_OUT`."""
        now = self._clock.now()
        async with self._engine.begin() as conn:
            rows = (
                await conn.execute(
                    update(worker_call)
                    .where(
                        or_(
                            and_(
                                worker_call.c.status == WorkerCallStatus.PENDING.value,
                                worker_call.c.deadline_at <= now,
                            ),
                            and_(
                                worker_call.c.status == WorkerCallStatus.RUNNING.value,
                                worker_call.c.deadline_at <= now - ABANDONED_GRACE,
                            ),
                        )
                    )
                    .values(
                        status=WorkerCallStatus.TIMED_OUT.value,
                        completed_at=now,
                        started_at=worker_call.c.started_at,
                    )
                    .returning(worker_call.c.id)
                )
            ).all()
            for row in rows:
                await notify(conn, WORKER_CALL_DONE_CHANNEL, str(row.id))
        return len(rows)

    async def _claim(self) -> ClaimedWorkerCall | None:
        now = self._clock.now()
        kinds = [kind.value for kind in self._handlers]
        candidate = (
            select(worker_call.c.id)
            .where(
                worker_call.c.status == WorkerCallStatus.PENDING.value,
                worker_call.c.kind.in_(kinds),
                worker_call.c.deadline_at > now,
            )
            .order_by(worker_call.c.created_at)
            .limit(1)
            .with_for_update(skip_locked=True)
            .scalar_subquery()
        )
        async with self._engine.begin() as conn:
            row = (
                await conn.execute(
                    update(worker_call)
                    .where(worker_call.c.id == candidate)
                    .values(
                        status=WorkerCallStatus.RUNNING.value,
                        started_at=now,
                        lease_owner=self._replica_id,
                    )
                    .returning(worker_call)
                )
            ).one_or_none()
        if row is None:
            return None
        return ClaimedWorkerCall(
            id=row.id,
            kind=WorkerCallKind(row.kind),
            requested_by=row.requested_by,
            requested_groups=frozenset(row.requested_groups),
            service_id=row.service_id,
            investigation_id=row.investigation_id,
            tool=row.tool,
            request=row.request,
            created_at=row.created_at,
            deadline_at=row.deadline_at,
        )

    async def _finish(
        self,
        call_id: uuid.UUID,
        status: WorkerCallStatus,
        *,
        result: Mapping[str, object] | None = None,
        error_code: str | None = None,
    ) -> bool:
        """Store the outcome unless the API cancelled the call meanwhile."""
        async with self._engine.begin() as conn:
            updated = (
                await conn.execute(
                    update(worker_call)
                    .where(
                        worker_call.c.id == call_id,
                        worker_call.c.status == WorkerCallStatus.RUNNING.value,
                        worker_call.c.lease_owner == self._replica_id,
                    )
                    .values(
                        status=status.value,
                        result=result,
                        error_code=error_code,
                        completed_at=self._clock.now(),
                    )
                    .returning(worker_call.c.id)
                )
            ).one_or_none()
            if updated is not None:
                await notify(conn, WORKER_CALL_DONE_CHANNEL, str(call_id))
        return updated is not None

    async def _release(self, call_id: uuid.UUID) -> None:
        """Hand a call back to the queue (worker shutdown), unless it already ended."""
        async with self._engine.begin() as conn:
            await conn.execute(
                update(worker_call)
                .where(
                    worker_call.c.id == call_id,
                    worker_call.c.status == WorkerCallStatus.RUNNING.value,
                    worker_call.c.lease_owner == self._replica_id,
                )
                .values(status=WorkerCallStatus.PENDING.value, started_at=None, lease_owner=None)
            )
            await notify(conn, WORKER_CALL_CHANNEL, str(call_id))

    async def _is_cancelled(self, call_id: uuid.UUID) -> bool:
        async with self._engine.connect() as conn:
            status = (
                await conn.execute(select(worker_call.c.status).where(worker_call.c.id == call_id))
            ).scalar_one_or_none()
        return status != WorkerCallStatus.RUNNING.value

    # -- execution ---------------------------------------------------------------------------

    async def _execute(self, call: ClaimedWorkerCall) -> None:
        key = str(call.id)
        cancel_signal = asyncio.Event()
        self._cancel_signals[key] = cancel_signal
        try:
            await self._execute_guarded(call, cancel_signal)
        except asyncio.CancelledError:
            # Worker shutdown: give the call back so another replica can run it in time.
            with contextlib.suppress(Exception):
                await asyncio.shield(self._release(call.id))
            raise
        finally:
            self._cancel_signals.pop(key, None)
            self._running.pop(call.id, None)
            self._slots.release()
            self._wake.set()

    async def _execute_guarded(self, call: ClaimedWorkerCall, cancel_signal: asyncio.Event) -> None:
        handler = self._handlers[call.kind]
        until_deadline = (call.deadline_at - self._clock.now()).total_seconds()
        if until_deadline <= 0:
            await self._finish(call.id, WorkerCallStatus.TIMED_OUT)
            return
        # The API cancels at the deadline (its await timeout); the worker's own deadline stop
        # follows after a grace period, so it only fires when the API is gone.
        remaining = until_deadline + ABANDONED_GRACE.total_seconds()
        work = asyncio.create_task(handler(call), name=f"worker-call-handler-{call.id}")
        watch = asyncio.create_task(self._watch_cancel(call.id, cancel_signal))
        try:
            done, _ = await asyncio.wait(
                {work, watch}, timeout=remaining, return_when=asyncio.FIRST_COMPLETED
            )
        except asyncio.CancelledError:
            work.cancel()
            watch.cancel()
            raise
        watch.cancel()
        if work not in done:
            # Cancelled by the API (row no longer RUNNING) or past the deadline (C4).
            work.cancel()
            with contextlib.suppress(asyncio.CancelledError, Exception):
                await work
            if watch not in done:
                await self._finish(call.id, WorkerCallStatus.TIMED_OUT)
            _log.info("worker_call_cancelled", worker_call_id=key_of(call))
            return
        try:
            result = work.result()
        except WorkerCallFailedError as exc:
            await self._finish(call.id, WorkerCallStatus.FAILED, error_code=exc.error_code)
            return
        except Exception as exc:  # noqa: BLE001 - any handler failure fails the call
            _log.warning(
                "worker_call_failed", worker_call_id=key_of(call), error=type(exc).__name__
            )
            await self._finish(call.id, WorkerCallStatus.FAILED, error_code=INTERNAL_ERROR)
            return
        try:
            sanitized = self._sanitizer(call, result)
        except Exception as exc:  # noqa: BLE001 - fail closed: nothing unredacted is stored
            _log.warning(
                "worker_call_redaction_failed",
                worker_call_id=key_of(call),
                error=type(exc).__name__,
            )
            await self._finish(call.id, WorkerCallStatus.FAILED, error_code=INTERNAL_ERROR)
            return
        await self._finish(call.id, WorkerCallStatus.SUCCEEDED, result=sanitized)

    async def _watch_cancel(self, call_id: uuid.UUID, cancel_signal: asyncio.Event) -> None:
        poll = self._settings.poll_interval.total_seconds()
        while True:
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(cancel_signal.wait(), timeout=poll)
            cancel_signal.clear()
            if await self._is_cancelled(call_id):
                return


def key_of(call: ClaimedWorkerCall) -> str:
    return str(call.id)
