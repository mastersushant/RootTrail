"""Registry and runner of the worker's periodic tasks.

Tasks (retention, historical import processing, memory-promotion bookkeeping, grade reminders,
silences polling, KPI snapshots, assist-waiver expiry) register a `ScheduledTask` in
`SCHEDULED_TASKS` in the tasks that implement them.
"""

import asyncio
from collections.abc import Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta


@dataclass(frozen=True, slots=True)
class ScheduledTask:
    """A coroutine run every `interval` until the worker stops."""

    name: str
    interval: timedelta
    run: Callable[[], Awaitable[None]]


SCHEDULED_TASKS: tuple[ScheduledTask, ...] = ()


async def _run_periodically(task: ScheduledTask, stop: asyncio.Event) -> None:
    while not stop.is_set():
        await task.run()
        try:
            await asyncio.wait_for(stop.wait(), timeout=task.interval.total_seconds())
        except TimeoutError:
            continue


async def run_scheduler(tasks: Sequence[ScheduledTask], stop: asyncio.Event) -> None:
    """Run every task periodically until `stop` is set; an exception in a task stops the worker."""
    async with asyncio.TaskGroup() as group:
        for task in tasks:
            group.create_task(_run_periodically(task, stop), name=task.name)
        group.create_task(stop.wait(), name="stop")
