"""T141: a scheduled task with a `wake` event runs at once when woken (NOTIFY
roottrail_memory_entry), not only every interval."""

import asyncio
from datetime import timedelta

from roottrail_app.worker.scheduler import ScheduledTask, run_scheduler


async def test_wake_runs_the_task_before_the_interval_ends() -> None:
    stop = asyncio.Event()
    wake = asyncio.Event()
    runs = 0
    second_run = asyncio.Event()

    async def tick() -> None:
        nonlocal runs
        runs += 1
        if runs == 2:
            second_run.set()

    task = ScheduledTask("memory-embedding", timedelta(hours=1), tick, wake=wake)
    scheduler = asyncio.create_task(run_scheduler([task], stop))
    await asyncio.sleep(0.05)
    assert runs == 1  # the first run, then waiting an hour

    wake.set()
    await asyncio.wait_for(second_run.wait(), timeout=5)
    stop.set()
    await asyncio.wait_for(scheduler, timeout=5)
    assert runs == 2


async def test_stop_ends_a_waiting_wakeable_task() -> None:
    stop = asyncio.Event()

    async def tick() -> None:
        stop.set()

    task = ScheduledTask("memory-embedding", timedelta(hours=1), tick, wake=asyncio.Event())
    await asyncio.wait_for(run_scheduler([task], stop), timeout=5)
