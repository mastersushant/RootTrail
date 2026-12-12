"""Registry and runner of the worker's periodic tasks.

Tasks (retention, historical import processing, memory embedding, memory-promotion bookkeeping,
grade reminders, silences polling, KPI snapshots, assist-waiver expiry) register a `ScheduledTask`
in `SCHEDULED_TASKS` in the tasks that implement them.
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
    """A coroutine run every `interval` until the worker stops.

    With `wake`, setting the event (e.g. from a `NOTIFY` handler) runs the task at once instead of
    waiting for the rest of the interval.
    """

    name: str
    interval: timedelta
    run: Callable[[], Awaitable[None]]
    wake: asyncio.Event | None = None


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
        if task.wake is not None:
            task.wake.clear()  # a wake-up during the run below triggers the next run at once
        await task.run()
        if task.wake is None:
            try:
                await asyncio.wait_for(stop.wait(), timeout=task.interval.total_seconds())
            except TimeoutError:
                continue
        else:
            await _wait_any(stop, task.wake, task.interval)


async def _wait_any(stop: asyncio.Event, wake: asyncio.Event, interval: timedelta) -> None:
    waiters = {asyncio.create_task(stop.wait()), asyncio.create_task(wake.wait())}
    try:
        await asyncio.wait(
            waiters, timeout=interval.total_seconds(), return_when=asyncio.FIRST_COMPLETED
        )
    finally:
        for waiter in waiters:
            waiter.cancel()
        await asyncio.gather(*waiters, return_exceptions=True)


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
