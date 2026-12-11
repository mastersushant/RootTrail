"""T079: the worker loop over a fake queue (the SQL queue is tested in the app's integration tests).

Concurrency bound, kill-switch guard at dequeue, heartbeats, lease loss and the "never silently
lost" rule (a run that ends without a final status is marked FAILED).
"""

import asyncio
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid4

import pytest

from roottrail_investigation.queue import (
    ClaimedInvestigation,
    InvestigationWorker,
    QueueSettings,
    RecoveryReport,
)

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
            service_id=uuid4(),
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
        if self.owners.get(investigation_id) == owner and investigation_id in self.unfinished:
            self.unfinished.discard(investigation_id)
            self.failed[investigation_id] = problem
            return True
        return False

    async def recover_expired(self, *, limit: int = 100) -> RecoveryReport:
        del limit
        self.recoveries += 1
        return RecoveryReport()


async def test_runs_at_most_max_concurrent_and_finishes_everything() -> None:
    queue = FakeQueue(queued=[uuid4() for _ in range(5)])
    active = 0
    peak = 0
    done: list[UUID] = []

    async def run(claim: ClaimedInvestigation) -> None:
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
    blocked = True

    async def run(claim: ClaimedInvestigation) -> None:
        queue.unfinished.discard(claim.id)

    worker = InvestigationWorker(
        queue, run, owner="w1", settings=FAST, is_blocked=lambda scope: blocked and scope is None
    )
    assert await worker.poll_once() == 0
    assert len(queue.queued) == 1, "nothing is claimed while the switch is active or unconfirmed"
    blocked = False
    assert await worker.poll_once() == 1


async def test_a_run_that_raises_is_marked_failed() -> None:
    investigation_id = uuid4()
    queue = FakeQueue(queued=[investigation_id])

    async def run(claim: ClaimedInvestigation) -> None:
        del claim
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

    async def run(claim: ClaimedInvestigation) -> None:
        del claim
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
