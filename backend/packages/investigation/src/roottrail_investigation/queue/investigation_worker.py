"""Claims queued investigations and runs each as its own asyncio task (R12, FR-018).

The worker never runs more than `max_concurrent` investigations itself, and the claim transaction
enforces the same number deployment-wide. Each claimed investigation gets a sibling heartbeat task
that extends its lease every `heartbeat_interval`; if the lease is lost (another worker recovered
it) the run is cancelled. Expired leases of crashed workers are recovered on every poll.

Kill switch (T106; FR-017, FR-038; the cancellation mechanics and `HALTED` are T090's): the worker
watches its `KillSwitchGuard` (every `kill_switch_check_interval`, independent of the database,
and at every poll).

- **Dequeue**: nothing is claimed while the global switch is active or the state is unconfirmed;
  per-service switches are excluded by the claim query itself.
- **Running investigations**: when the scope of a running investigation is blocked, its
  `CancelToken` is cancelled with reason `KILL_SWITCH` (active global or service switch) or
  `KILL_SWITCH_UNCONFIRMED` (state not confirmed within the staleness limit); the pipeline then
  interrupts the in-flight call, writes its `KILL_SWITCH` trace step and ends `HALTED`.
- **Unconfirmed state**: the worker stops heartbeating (its leases expire), skips lease recovery
  and claims nothing until a confirmed read. If the run could not finalise its investigation (the
  database was unreachable), the worker marks it `HALTED` itself once the database answers again.
  The first poll after confirmation passes the unconfirmed window to lease recovery, so leases
  that expired meanwhile end `HALTED` (`KILL_SWITCH_UNCONFIRMED`) instead of being re-queued.

The pipeline is reached only through `RunInvestigation`, bound by the composition root (T094). The
callable is expected to drive the investigation to a final status; if it returns or raises while the
investigation is still `RUNNING`/`REPORTING`, the worker marks it `FAILED` (never silently lost),
or `HALTED` when it had cancelled the run for the kill switch.
"""

import asyncio
import contextlib
from collections.abc import Callable, Coroutine
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Annotated, Any, Protocol, Self
from uuid import UUID

import structlog
from pydantic import BaseModel, ConfigDict, Field, model_validator

from roottrail_investigation.pipeline.cancellation import CancelToken
from roottrail_investigation.queue.queue_repository import (
    HALT_REASONS,
    KILL_SWITCH,
    KILL_SWITCH_UNCONFIRMED,
    WORKER_ERROR,
    ClaimedInvestigation,
    QueueRepository,
)
from roottrail_safety.killswitch import KillSwitchDecision, KillSwitchReason

_log = structlog.get_logger(__name__)

RunInvestigation = Callable[[ClaimedInvestigation, CancelToken], Coroutine[Any, Any, None]]
"""Runs one claimed investigation to a final status, watching the worker's cancel token (the
pipeline's `run_claimed`, wired in T094)."""

DEFAULT_KILL_SWITCH_CHECK_INTERVAL = timedelta(milliseconds=500)


class KillSwitchView(Protocol):
    """What the worker reads from `KillSwitchGuard` (in memory, never the database)."""

    @property
    def confirmed_at(self) -> datetime | None: ...

    def decision(self, service_id: UUID | None = None) -> KillSwitchDecision: ...


class _NoKillSwitch:
    """For tests and tools without a kill switch: always allowed."""

    @property
    def confirmed_at(self) -> datetime | None:
        return None

    def decision(self, service_id: UUID | None = None) -> KillSwitchDecision:
        del service_id
        return KillSwitchDecision(blocked=False)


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


@dataclass(frozen=True, slots=True)
class _Run:
    claim: ClaimedInvestigation
    token: CancelToken


def _halt_reason(decision: KillSwitchDecision) -> str:
    if decision.reason is KillSwitchReason.UNCONFIRMED:
        return KILL_SWITCH_UNCONFIRMED
    return KILL_SWITCH


class InvestigationWorker:
    def __init__(
        self,
        queue: QueueRepository,
        run: RunInvestigation,
        *,
        owner: str,
        settings: QueueSettings | None = None,
        kill_switch: KillSwitchView | None = None,
        kill_switch_check_interval: timedelta = DEFAULT_KILL_SWITCH_CHECK_INTERVAL,
    ) -> None:
        self._queue = queue
        self._run = run
        self._owner = owner
        self._settings = settings or QueueSettings()
        self._kill_switch: KillSwitchView = kill_switch or _NoKillSwitch()
        self._check_interval = kill_switch_check_interval.total_seconds()
        self._tasks: dict[UUID, asyncio.Task[None]] = {}
        self._runs: dict[UUID, _Run] = {}
        self._wake = asyncio.Event()
        self._ever_confirmed = False
        self._unconfirmed_since: datetime | None = None
        self._pending_halts: dict[UUID, str] = {}

    @property
    def running(self) -> frozenset[UUID]:
        """Ids of the investigations this worker is running."""
        return frozenset(self._tasks)

    @property
    def unconfirmed_since(self) -> datetime | None:
        """Start of the current unconfirmed kill-switch window, until a poll has recovered it."""
        return self._unconfirmed_since

    def wake(self) -> None:
        """Poll now (called from the `NOTIFY` listener; thread-unsafe, use the event loop)."""
        self._wake.set()

    def _unconfirmed(self) -> bool:
        return self._kill_switch.decision(None).reason is KillSwitchReason.UNCONFIRMED

    def enforce_kill_switch(self) -> int:
        """Cancel every running investigation whose scope is blocked; return how many were
        cancelled now. Tracks the unconfirmed window (in memory only, never the database)."""
        if self._unconfirmed():
            if self._unconfirmed_since is None and self._ever_confirmed:
                self._unconfirmed_since = self._kill_switch.confirmed_at or datetime.now(UTC)
                _log.warning("kill_switch_unconfirmed", running=len(self._runs))
        else:
            self._ever_confirmed = True
        cancelled = 0
        for investigation_id, run in list(self._runs.items()):
            if run.token.cancelled:
                continue
            decision = self._kill_switch.decision(run.claim.service_id)
            if decision.blocked:
                reason = _halt_reason(decision)
                run.token.cancel(reason)
                cancelled += 1
                _log.warning(
                    "investigation_halted_by_kill_switch",
                    investigation_id=str(investigation_id),
                    reason=reason,
                )
        return cancelled

    async def poll_once(self) -> int:
        """Recover expired leases, then claim and start as many investigations as allowed."""
        self.enforce_kill_switch()
        if self._unconfirmed():
            return 0  # fail closed: no recovery, no claim until a confirmed read (FR-038)
        await self._finish_pending_halts()
        window = self._unconfirmed_since
        recovered = await self._queue.recover_expired(halt_since=self._halt_since)
        if recovered.requeued or recovered.failed or recovered.halted:
            _log.warning(
                "investigation_leases_expired",
                requeued=len(recovered.requeued),
                failed=len(recovered.failed),
                halted=len(recovered.halted),
            )
        if window is not None and self._unconfirmed_since is window and not self._unconfirmed():
            self._unconfirmed_since = None  # this recovery pass covered the window
        started = 0
        while len(self._tasks) < self._settings.max_concurrent:
            if self._kill_switch.decision(None).blocked:
                break
            claim = await self._queue.claim(
                self._owner,
                max_active=self._settings.max_concurrent,
                lease_ttl=self._settings.lease_ttl,
            )
            if claim is None:
                break
            token = CancelToken()
            self._runs[claim.id] = _Run(claim, token)
            task = asyncio.create_task(
                self._execute(claim, token), name=f"investigation-{claim.id}"
            )
            self._tasks[claim.id] = task
            task.add_done_callback(self._finished)
            started += 1
        self.enforce_kill_switch()  # a switch that flipped during the claim
        return started

    def _halt_since(self) -> datetime | None:
        return self._unconfirmed_since

    async def _finish_pending_halts(self) -> None:
        for investigation_id, reason in list(self._pending_halts.items()):
            if await self._queue.halt_if_unfinished(investigation_id, self._owner, reason):
                _log.warning("investigation_halted_late", investigation_id=str(investigation_id))
            del self._pending_halts[investigation_id]
            await self._queue.release(investigation_id, self._owner)

    async def run(self, stop: asyncio.Event) -> None:
        """Poll until `stop` is set, then let running investigations finish (bounded)."""
        watcher = asyncio.create_task(self._watch(stop), name="kill-switch-watch")
        try:
            while not stop.is_set():
                try:
                    await self.poll_once()
                except Exception as exc:  # noqa: BLE001 - keep polling; the DB may come back
                    _log.error("investigation_poll_failed", exception_type=type(exc).__name__)
                self._wake.clear()
                await self._sleep(stop)
        finally:
            watcher.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await watcher
            await self._drain()

    async def _watch(self, stop: asyncio.Event) -> None:
        """Enforce the kill switch on running investigations, independent of the poll loop
        (which may hang on an unreachable database)."""
        while not stop.is_set():
            self.enforce_kill_switch()
            await asyncio.sleep(self._check_interval)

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
                self._runs.pop(investigation_id, None)
        self._wake.set()  # a slot is free

    async def _execute(self, claim: ClaimedInvestigation, token: CancelToken) -> None:
        run_task = asyncio.create_task(self._run(claim, token), name=f"pipeline-{claim.id}")
        heartbeat = asyncio.create_task(self._heartbeat(claim, run_task))
        try:
            await run_task
        except asyncio.CancelledError:
            if not run_task.cancelled():
                raise  # this task was cancelled (shutdown): the lease expires, recovery re-queues
            # The heartbeat cancelled the run because the lease was lost: nothing is ours to settle.
        except Exception as exc:  # noqa: BLE001 - recorded as FAILED/HALTED below, type only
            _log.error(
                "investigation_run_failed",
                investigation_id=str(claim.id),
                exception_type=type(exc).__name__,
            )
        finally:
            heartbeat.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await heartbeat
        await self._settle(claim, token)

    async def _settle(self, claim: ClaimedInvestigation, token: CancelToken) -> None:
        halt = token.reason if token.reason in HALT_REASONS else None
        try:
            if halt is not None:
                if await self._queue.halt_if_unfinished(claim.id, self._owner, halt):
                    _log.warning("investigation_halted_by_worker", investigation_id=str(claim.id))
            elif await self._queue.fail_if_unfinished(claim.id, self._owner, WORKER_ERROR):
                _log.error("investigation_left_unfinished", investigation_id=str(claim.id))
            await self._queue.release(claim.id, self._owner)
        except Exception as exc:  # noqa: BLE001 - the lease expires and recovery takes over
            if halt is not None:
                self._pending_halts[claim.id] = halt  # retried once the state is confirmed
            _log.error(
                "investigation_settle_failed",
                investigation_id=str(claim.id),
                exception_type=type(exc).__name__,
            )

    async def _heartbeat(self, claim: ClaimedInvestigation, run_task: asyncio.Task[None]) -> None:
        interval = self._settings.heartbeat_interval.total_seconds()
        while not run_task.done():
            await asyncio.sleep(interval)
            if self._unconfirmed():
                continue  # FR-038: let the lease expire while the state cannot be confirmed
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
