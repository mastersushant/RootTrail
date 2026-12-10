"""Registry and runner of the worker's periodic tasks.

Tasks (retention, historical import processing, memory-promotion bookkeeping, grade reminders,
silences polling, KPI snapshots, assist-waiver expiry) register a `ScheduledTask` in
`SCHEDULED_TASKS` in the tasks that implement them.
"""

import asyncio
import time
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Final

HEARTBEAT_INTERVAL: Final = timedelta(seconds=5)


@dataclass(frozen=True, slots=True)
class ScheduledTask:
    """A coroutine run every `interval` until the worker stops."""

    name: str
    interval: timedelta
    run: Callable[[], Awaitable[None]]


SCHEDULED_TASKS: tuple[ScheduledTask, ...] = ()


@dataclass(slots=True)
class SchedulerHeartbeat:
    """Last tick of the scheduler loop; worker liveness fails when it is too old (T051)."""

    clock: Callable[[], float] = time.monotonic
    last_tick: float | None = field(default=None)

    def tick(self) -> None:
        self.last_tick = self.clock()

    def ticked_within(self, limit: timedelta) -> bool:
        return self.last_tick is not None and self.clock() - self.last_tick <= limit.total_seconds()


async def _beat(heartbeat: SchedulerHeartbeat, stop: asyncio.Event) -> None:
    while not stop.is_set():
        heartbeat.tick()
        try:
            await asyncio.wait_for(stop.wait(), timeout=HEARTBEAT_INTERVAL.total_seconds())
        except TimeoutError:
            continue


async def _run_periodically(task: ScheduledTask, stop: asyncio.Event) -> None:
    while not stop.is_set():
        await task.run()
        try:
            await asyncio.wait_for(stop.wait(), timeout=task.interval.total_seconds())
        except TimeoutError:
            continue


async def run_scheduler(
    tasks: Sequence[ScheduledTask],
    stop: asyncio.Event,
    heartbeat: SchedulerHeartbeat | None = None,
) -> None:
    """Run every task periodically until `stop` is set; an exception in a task stops the worker."""
    async with asyncio.TaskGroup() as group:
        if heartbeat is not None:
            group.create_task(_beat(heartbeat, stop), name="scheduler-heartbeat")
        for task in tasks:
            group.create_task(_run_periodically(task, stop), name=task.name)
        group.create_task(stop.wait(), name="stop")
