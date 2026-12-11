"""T079: the worker loop over a fake queue (the SQL queue is tested in the app's integration tests).

Concurrency bound, kill-switch guard at dequeue, heartbeats, lease loss and the "never silently
lost" rule (a run that ends without a final status is marked FAILED). T106: running investigations
cancelled by the kill switch (active or unconfirmed), no heartbeat, recovery or claim while the
state is unconfirmed, and `HALTED` finalisation by the worker.
"""

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from roottrail_investigation.pipeline.cancellation import CancelToken
from roottrail_investigation.queue import (
    KILL_SWITCH,
    KILL_SWITCH_UNCONFIRMED,
    ClaimedInvestigation,
    HaltSince,
    InvestigationWorker,
    QueueSettings,
    RecoveryReport,
)
from roottrail_safety.killswitch import KillSwitchDecision, KillSwitchReason

FAST = QueueSettings(
    max_concurrent=2,
    heartbeat_interval=timedelta(milliseconds=10),
    lease_ttl=timedelta(milliseconds=50),
    poll_interval=timedelta(milliseconds=10),
    shutdown_grace=timedelta(milliseconds=200),
)
NOW = datetime(2026, 12, 10, tzinfo=UTC)


@dataclass
class FakeQueue:
    queued: list[UUID] = field(default_factory=list[UUID])
    owners: dict[UUID, str] = field(default_factory=dict[UUID, str])
    unfinished: set[UUID] = field(default_factory=set[UUID])
    failed: dict[UUID, str] = field(default_factory=dict[UUID, str])
    released: list[UUID] = field(default_factory=list[UUID])
    heartbeats: int = 0
    recoveries: int = 0
    claims_seen_max_active: set[int] = field(default_factory=set[int])
    halted: dict[UUID, str] = field(default_factory=dict[UUID, str])
    halt_windows: list[datetime | None] = field(default_factory=list[datetime | None])
    fail_settle: bool = False
    service_ids: dict[UUID, UUID] = field(default_factory=dict[UUID, UUID])

    async def claim(
        self, owner: str, *, max_active: int, lease_ttl: timedelta
    ) -> ClaimedInvestigation | None:
        self.claims_seen_max_active.add(max_active)
        if not self.queued:
            return None
        investigation_id = self.queued.pop(0)
        self.owners[investigation_id] = owner
        self.unfinished.add(investigation_id)
        return ClaimedInvestigation(
            id=investigation_id,
            service_id=self.service_ids.get(investigation_id) or uuid4(),
            severity_rank=1,
            first_alert_at=NOW,
            started_at=NOW,
            lease_owner=owner,
            lease_expires_at=NOW + lease_ttl,
        )

    async def heartbeat(self, investigation_id: UUID, owner: str, lease_ttl: timedelta) -> bool:
        del lease_ttl
        self.heartbeats += 1
        return self.owners.get(investigation_id) == owner

    async def release(self, investigation_id: UUID, owner: str) -> None:
        if self.owners.get(investigation_id) == owner:
            self.released.append(investigation_id)

    async def fail_if_unfinished(self, investigation_id: UUID, owner: str, problem: str) -> bool:
        if self.fail_settle:
            msg = "database unreachable"
            raise ConnectionError(msg)
        if self.owners.get(investigation_id) == owner and investigation_id in self.unfinished:
            self.unfinished.discard(investigation_id)
            self.failed[investigation_id] = problem
            return True
        return False

    async def halt_if_unfinished(self, investigation_id: UUID, owner: str, reason: str) -> bool:
        if self.fail_settle:
            msg = "database unreachable"
            raise ConnectionError(msg)
        if self.owners.get(investigation_id) == owner and investigation_id in self.unfinished:
            self.unfinished.discard(investigation_id)
            self.halted[investigation_id] = reason
            return True
        return False

    async def recover_expired(
        self, *, limit: int = 100, halt_since: HaltSince | None = None
    ) -> RecoveryReport:
        del limit
        self.recoveries += 1
        self.halt_windows.append(halt_since() if halt_since is not None else None)
        return RecoveryReport()


@dataclass
class FakeKillSwitch:
    """`KillSwitchGuard` as the worker sees it."""

    global_active: bool = False
    services: set[UUID] = field(default_factory=set[UUID])
    confirmed: bool = True
    confirmed_at: datetime | None = NOW

    def decision(self, service_id: UUID | None = None) -> KillSwitchDecision:
        if not self.confirmed:
            return KillSwitchDecision(blocked=True, reason=KillSwitchReason.UNCONFIRMED)
        if self.global_active:
            return KillSwitchDecision(blocked=True, reason=KillSwitchReason.ACTIVE_GLOBAL)
        if service_id in self.services:
            return KillSwitchDecision(blocked=True, reason=KillSwitchReason.ACTIVE_SERVICE)
        return KillSwitchDecision(blocked=False)


async def test_runs_at_most_max_concurrent_and_finishes_everything() -> None:
    queue = FakeQueue(queued=[uuid4() for _ in range(5)])
    active = 0
    peak = 0
    done: list[UUID] = []

    async def run(claim: ClaimedInvestigation, token: CancelToken) -> None:
        del token
        nonlocal active, peak
        active += 1
        peak = max(peak, active)
        await asyncio.sleep(0.03)
        active -= 1
        queue.unfinished.discard(claim.id)  # the pipeline reached a final status
        done.append(claim.id)

    worker = InvestigationWorker(queue, run, owner="w1", settings=FAST)
    stop = asyncio.Event()
    runner = asyncio.create_task(worker.run(stop))
    for _ in range(200):
        if len(done) == 5:
            break
        await asyncio.sleep(0.01)
    stop.set()
    await runner

    assert len(done) == 5
    assert peak == 2
    assert queue.claims_seen_max_active == {2}, "the global cap is passed to every claim"
    assert not queue.failed
    assert sorted(queue.released, key=str) == sorted(done, key=str)
    assert queue.heartbeats > 0
    assert queue.recoveries > 0


async def test_kill_switch_blocks_dequeue() -> None:
    queue = FakeQueue(queued=[uuid4()])
    switch = FakeKillSwitch(global_active=True)

    async def run(claim: ClaimedInvestigation, token: CancelToken) -> None:
        del token
        queue.unfinished.discard(claim.id)

    worker = InvestigationWorker(queue, run, owner="w1", settings=FAST, kill_switch=switch)
    assert await worker.poll_once() == 0
    assert len(queue.queued) == 1, "nothing is claimed while the switch is active"
    switch.global_active = False
    switch.confirmed = False
    assert await worker.poll_once() == 0
    assert len(queue.queued) == 1, "nothing is claimed while the state is unconfirmed"
    switch.confirmed = True
    assert await worker.poll_once() == 1


async def test_a_run_that_raises_is_marked_failed() -> None:
    investigation_id = uuid4()
    queue = FakeQueue(queued=[investigation_id])

    async def run(claim: ClaimedInvestigation, token: CancelToken) -> None:
        del claim, token
        msg = "boom with content that must not be logged"
        raise RuntimeError(msg)

    worker = InvestigationWorker(queue, run, owner="w1", settings=FAST)
    await worker.poll_once()
    for _ in range(100):
        if not worker.running:
            break
        await asyncio.sleep(0.01)
    assert queue.failed == {investigation_id: "WORKER_ERROR"}
    assert queue.released == [investigation_id]


async def test_lost_lease_cancels_the_run() -> None:
    investigation_id = uuid4()
    queue = FakeQueue(queued=[investigation_id])
    cancelled = asyncio.Event()

    async def run(claim: ClaimedInvestigation, token: CancelToken) -> None:
        del claim, token
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise

    worker = InvestigationWorker(queue, run, owner="w1", settings=FAST)
    await worker.poll_once()
    queue.owners[investigation_id] = "another-worker"  # recovered elsewhere after expiry
    await asyncio.wait_for(cancelled.wait(), timeout=2)
    for _ in range(100):
        if not worker.running:
            break
        await asyncio.sleep(0.01)
    assert not queue.failed, "the new owner's investigation is not touched"


def test_settings_validation() -> None:
    with pytest.raises(ValueError, match="twice the heartbeat"):
        QueueSettings(heartbeat_interval=timedelta(seconds=10), lease_ttl=timedelta(seconds=15))


# --- T106: kill switch on running investigations -------------------------------------------------


def halting_run(queue: FakeQueue, *, finalise: bool = True) -> object:
    """A pipeline stand-in: waits for the token, then (like T090) ends `HALTED` itself."""

    async def run(claim: ClaimedInvestigation, token: CancelToken) -> None:
        await token.wait()
        if finalise:
            queue.unfinished.discard(claim.id)
            queue.halted[claim.id] = f"pipeline:{token.reason}"

    return run


async def wait_until(condition: object, timeout_s: float = 2.0) -> None:
    for _ in range(int(timeout_s / 0.01)):
        if callable(condition) and condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not reached")


async def test_service_switch_cancels_only_that_services_investigation() -> None:
    stopped, other = uuid4(), uuid4()
    service = uuid4()
    queue = FakeQueue(queued=[stopped, other], service_ids={stopped: service})
    switch = FakeKillSwitch()
    tokens: dict[UUID, CancelToken] = {}

    async def run(claim: ClaimedInvestigation, token: CancelToken) -> None:
        tokens[claim.id] = token
        await token.wait()
        queue.unfinished.discard(claim.id)

    worker = InvestigationWorker(queue, run, owner="w1", settings=FAST, kill_switch=switch)
    assert await worker.poll_once() == 2
    await wait_until(lambda: len(tokens) == 2)
    switch.services.add(service)
    assert worker.enforce_kill_switch() == 1
    assert tokens[stopped].reason == KILL_SWITCH
    assert not tokens[other].cancelled
    switch.global_active = True
    assert worker.enforce_kill_switch() == 1
    assert tokens[other].reason == KILL_SWITCH
    await wait_until(lambda: not worker.running)


async def test_watch_loop_halts_within_the_check_interval() -> None:
    investigation_id = uuid4()
    queue = FakeQueue(queued=[investigation_id])
    switch = FakeKillSwitch()
    worker = InvestigationWorker(
        queue,
        halting_run(queue),  # pyright: ignore[reportArgumentType]
        owner="w1",
        settings=FAST,
        kill_switch=switch,
        kill_switch_check_interval=timedelta(milliseconds=10),
    )
    stop = asyncio.Event()
    runner = asyncio.create_task(worker.run(stop))
    await wait_until(lambda: investigation_id in worker.running)
    switch.global_active = True
    await wait_until(lambda: queue.halted)
    stop.set()
    await runner
    assert queue.halted == {investigation_id: f"pipeline:{KILL_SWITCH}"}
    assert not queue.failed


async def test_unconfirmed_cancels_stops_heartbeats_recovery_and_claims() -> None:
    running, waiting = uuid4(), uuid4()
    queue = FakeQueue(queued=[running])
    switch = FakeKillSwitch()
    worker = InvestigationWorker(
        queue,
        halting_run(queue, finalise=False),  # pyright: ignore[reportArgumentType]
        owner="w1",
        settings=FAST,
        kill_switch=switch,
    )
    assert await worker.poll_once() == 1
    queue.queued.append(waiting)
    last_read = NOW - timedelta(seconds=7)
    switch.confirmed, switch.confirmed_at = False, last_read
    recoveries = queue.recoveries
    assert await worker.poll_once() == 0
    assert queue.recoveries == recoveries, "no lease recovery while unconfirmed"
    assert queue.queued == [waiting], "nothing dequeued while unconfirmed"
    assert worker.unconfirmed_since == last_read
    await wait_until(lambda: not worker.running)
    # The run ended without a final status: the worker halts it (not FAILED).
    assert queue.halted == {running: KILL_SWITCH_UNCONFIRMED}
    assert not queue.failed
    beats = queue.heartbeats
    await asyncio.sleep(0.05)
    assert queue.heartbeats == beats


async def test_no_heartbeat_while_unconfirmed() -> None:
    investigation_id = uuid4()
    queue = FakeQueue(queued=[investigation_id])
    switch = FakeKillSwitch()

    async def run(claim: ClaimedInvestigation, token: CancelToken) -> None:
        del token
        await asyncio.sleep(0.2)  # ignores the token: a run stuck on an unreachable database
        queue.unfinished.discard(claim.id)

    worker = InvestigationWorker(queue, run, owner="w1", settings=FAST, kill_switch=switch)
    assert await worker.poll_once() == 1
    await wait_until(lambda: queue.heartbeats > 0)
    switch.confirmed = False
    await asyncio.sleep(0.02)
    beats = queue.heartbeats
    await asyncio.sleep(0.08)
    assert queue.heartbeats == beats, "the lease is left to expire"
    switch.confirmed = True
    await wait_until(lambda: queue.heartbeats > beats)
    await wait_until(lambda: not worker.running)


async def test_first_confirmed_poll_halts_leases_expired_in_the_window() -> None:
    investigation_id = uuid4()
    queue = FakeQueue(queued=[investigation_id], fail_settle=True)
    switch = FakeKillSwitch()
    worker = InvestigationWorker(
        queue,
        halting_run(queue, finalise=False),  # pyright: ignore[reportArgumentType]
        owner="w1",
        settings=FAST,
        kill_switch=switch,
    )
    assert await worker.poll_once() == 1
    last_read = NOW - timedelta(seconds=6)
    switch.confirmed, switch.confirmed_at = False, last_read
    worker.enforce_kill_switch()
    await wait_until(lambda: not worker.running)
    assert not queue.halted, "the database is unreachable: nothing could be written"

    queue.fail_settle = False
    switch.confirmed, switch.confirmed_at = True, NOW
    await worker.poll_once()
    assert queue.halted == {investigation_id: KILL_SWITCH_UNCONFIRMED}, "own run halted late"
    assert queue.halt_windows[-1] == last_read, "expired leases of the window are halted"
    assert worker.unconfirmed_since is None
    await worker.poll_once()
    assert queue.halt_windows[-1] is None, "later expiries are crashes again (re-queued)"


async def test_unconfirmed_at_start_is_no_outage_window() -> None:
    queue = FakeQueue()
    switch = FakeKillSwitch(confirmed=False, confirmed_at=None)
    worker = InvestigationWorker(
        queue,
        halting_run(queue),  # pyright: ignore[reportArgumentType]
        owner="w1",
        settings=FAST,
        kill_switch=switch,
    )
    assert await worker.poll_once() == 0
    assert worker.unconfirmed_since is None
    switch.confirmed, switch.confirmed_at = True, NOW
    await worker.poll_once()
    assert queue.halt_windows == [None]
