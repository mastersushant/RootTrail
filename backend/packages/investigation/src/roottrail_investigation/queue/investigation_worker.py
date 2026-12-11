"""Claims queued investigations and runs each as its own asyncio task (R12, FR-018).

The worker never runs more than `max_concurrent` investigations itself, and the claim transaction
enforces the same number deployment-wide. Each claimed investigation gets a sibling heartbeat task
that extends its lease every `heartbeat_interval`; if the lease is lost (another worker recovered
it) the run is cancelled. Expired leases of crashed workers are recovered on every poll.

Kill switch at dequeue: when `is_blocked(None)` is true (global switch active, or its state cannot
be confirmed: fail closed, FR-038) nothing is claimed; per-service switches are excluded by the
claim query itself. Stopping running investigations is T106 (with T090's cancellation mechanics).

The pipeline is reached only through `RunInvestigation`, bound by the composition root (T094). The
callable is expected to drive the investigation to a final status; if it returns or raises while the
investigation is still `RUNNING`/`REPORTING`, the worker marks it `FAILED` (never silently lost).
"""

import asyncio
import contextlib
from collections.abc import Callable, Coroutine
from datetime import timedelta
from typing import Annotated, Any, Self
from uuid import UUID

import structlog
from pydantic import BaseModel, ConfigDict, Field, model_validator

from roottrail_investigation.queue.queue_repository import (
    WORKER_ERROR,
    ClaimedInvestigation,
    QueueRepository,
)

_log = structlog.get_logger(__name__)

RunInvestigation = Callable[[ClaimedInvestigation], Coroutine[Any, Any, None]]
"""Runs one claimed investigation to a final status (the pipeline, wired in T094)."""
KillSwitchCheck = Callable[[UUID | None], bool]
"""`KillSwitchGuard.is_blocked`: true when the scope (`None` = global) must not start work."""


class QueueSettings(BaseModel):
    """`roottrail.investigation.*` queue settings (R12, FR-018)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_concurrent: Annotated[int, Field(ge=1, le=100)] = 10
    """Global cap on `RUNNING`/`REPORTING` investigations, and each worker's own task bound."""
    heartbeat_interval: timedelta = timedelta(seconds=10)
    lease_ttl: timedelta = timedelta(seconds=30)
    poll_interval: timedelta = timedelta(seconds=2)
    """Fallback poll; `NOTIFY` on the queued channel wakes the worker earlier."""
    shutdown_grace: timedelta = timedelta(seconds=20)
    """How long running investigations may finish after stop before they are cancelled (their
    leases then expire and they are re-queued once)."""

    @model_validator(mode="after")
    def _lease_outlives_heartbeats(self) -> Self:
        if self.lease_ttl < 2 * self.heartbeat_interval:
            msg = "lease-ttl must be at least twice the heartbeat interval"
            raise ValueError(msg)
        if self.heartbeat_interval <= timedelta(0) or self.poll_interval <= timedelta(0):
            msg = "heartbeat and poll intervals must be positive"
            raise ValueError(msg)
        return self


def _never_blocked(scope: UUID | None) -> bool:
    del scope
    return False


class InvestigationWorker:
    def __init__(
        self,
        queue: QueueRepository,
        run: RunInvestigation,
        *,
        owner: str,
        settings: QueueSettings | None = None,
        is_blocked: KillSwitchCheck = _never_blocked,
    ) -> None:
        self._queue = queue
        self._run = run
        self._owner = owner
        self._settings = settings or QueueSettings()
        self._is_blocked = is_blocked
        self._tasks: dict[UUID, asyncio.Task[None]] = {}
        self._wake = asyncio.Event()

    @property
    def running(self) -> frozenset[UUID]:
        """Ids of the investigations this worker is running."""
        return frozenset(self._tasks)

    def wake(self) -> None:
        """Poll now (called from the `NOTIFY` listener; thread-unsafe, use the event loop)."""
        self._wake.set()

    async def poll_once(self) -> int:
        """Recover expired leases, then claim and start as many investigations as allowed."""
        recovered = await self._queue.recover_expired()
        if recovered.requeued or recovered.failed:
            _log.warning(
                "investigation_leases_expired",
                requeued=len(recovered.requeued),
                failed=len(recovered.failed),
            )
        started = 0
        while len(self._tasks) < self._settings.max_concurrent:
            if self._is_blocked(None):
                break
            claim = await self._queue.claim(
                self._owner,
                max_active=self._settings.max_concurrent,
                lease_ttl=self._settings.lease_ttl,
            )
            if claim is None:
                break
            task = asyncio.create_task(self._execute(claim), name=f"investigation-{claim.id}")
            self._tasks[claim.id] = task
            task.add_done_callback(self._finished)
            started += 1
        return started

    async def run(self, stop: asyncio.Event) -> None:
        """Poll until `stop` is set, then let running investigations finish (bounded)."""
        try:
            while not stop.is_set():
                try:
                    await self.poll_once()
                except Exception as exc:  # noqa: BLE001 - keep polling; the DB may come back
                    _log.error("investigation_poll_failed", exception_type=type(exc).__name__)
                self._wake.clear()
                await self._sleep(stop)
        finally:
            await self._drain()

    async def _sleep(self, stop: asyncio.Event) -> None:
        waiters = [
            asyncio.create_task(stop.wait()),
            asyncio.create_task(self._wake.wait()),
        ]
        try:
            await asyncio.wait(
                waiters,
                timeout=self._settings.poll_interval.total_seconds(),
                return_when=asyncio.FIRST_COMPLETED,
            )
        finally:
            for waiter in waiters:
                waiter.cancel()

    async def _drain(self) -> None:
        tasks = list(self._tasks.values())
        if not tasks:
            return
        _, pending = await asyncio.wait(
            tasks, timeout=self._settings.shutdown_grace.total_seconds()
        )
        for task in pending:
            task.cancel()
        if pending:
            await asyncio.gather(*pending, return_exceptions=True)

    def _finished(self, task: "asyncio.Task[None]") -> None:
        for investigation_id, candidate in list(self._tasks.items()):
            if candidate is task:
                del self._tasks[investigation_id]
        self._wake.set()  # a slot is free

    async def _execute(self, claim: ClaimedInvestigation) -> None:
        run_task = asyncio.create_task(self._run(claim), name=f"pipeline-{claim.id}")
        heartbeat = asyncio.create_task(self._heartbeat(claim, run_task))
        try:
            await run_task
        except asyncio.CancelledError:
            if not run_task.cancelled():
                raise  # this task was cancelled (shutdown): the lease expires, recovery re-queues
            # The heartbeat cancelled the run because the lease was lost: nothing is ours to settle.
        except Exception as exc:  # noqa: BLE001 - recorded as FAILED below, type only
            _log.error(
                "investigation_run_failed",
                investigation_id=str(claim.id),
                exception_type=type(exc).__name__,
            )
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
        await self._settle(claim, WORKER_ERROR)

    async def _settle(self, claim: ClaimedInvestigation, problem: str) -> None:
        try:
            if await self._queue.fail_if_unfinished(claim.id, self._owner, problem):
                _log.error("investigation_left_unfinished", investigation_id=str(claim.id))
            await self._queue.release(claim.id, self._owner)
        except Exception as exc:  # noqa: BLE001 - the lease expires and recovery takes over
            _log.error(
                "investigation_settle_failed",
                investigation_id=str(claim.id),
                exception_type=type(exc).__name__,
            )

    async def _heartbeat(self, claim: ClaimedInvestigation, run_task: asyncio.Task[None]) -> None:
        interval = self._settings.heartbeat_interval.total_seconds()
        while not run_task.done():
            await asyncio.sleep(interval)
            try:
                owned = await self._queue.heartbeat(claim.id, self._owner, self._settings.lease_ttl)
            except Exception as exc:  # noqa: BLE001 - retry next beat; the lease may still hold
                _log.warning(
                    "investigation_heartbeat_failed",
                    investigation_id=str(claim.id),
                    exception_type=type(exc).__name__,
                )
                continue
            if not owned and not run_task.done():
                _log.warning("investigation_lease_lost", investigation_id=str(claim.id))
                run_task.cancel()
                return
