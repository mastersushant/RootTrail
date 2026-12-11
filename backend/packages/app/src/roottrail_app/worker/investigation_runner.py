"""Runs the investigation queue in `roottrail-worker` (T079, R12, FR-018).

`build_investigation_worker` binds the Postgres queue, the pipeline callable (wired by
`roottrail_app.wiring.investigation_wiring`, T094), the kill-switch guard and this replica's lease
owner id. With a `NotificationListener` that listens on `INVESTIGATION_QUEUED_CHANNEL`, the intake
transaction's `NOTIFY` wakes the worker at once; otherwise it polls every
`QueueSettings.poll_interval`. Only this process claims and runs investigations; `roottrail-api`
only enqueues them.
"""

from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.workercall.listener import NotificationListener
from roottrail_investigation.queue import (
    INVESTIGATION_QUEUED_CHANNEL,
    InvestigationWorker,
    KillSwitchCheck,
    PostgresQueueRepository,
    QueueSettings,
    RunInvestigation,
)

__all__ = ["INVESTIGATION_QUEUED_CHANNEL", "build_investigation_worker"]


def build_investigation_worker(
    engine: AsyncEngine,
    run: RunInvestigation,
    *,
    owner: str,
    settings: QueueSettings | None = None,
    is_blocked: KillSwitchCheck | None = None,
    listener: NotificationListener | None = None,
) -> InvestigationWorker:
    """The worker loop; start it with `await worker.run(stop)` in the worker's task group."""
    queue = PostgresQueueRepository(engine)
    worker = (
        InvestigationWorker(queue, run, owner=owner, settings=settings, is_blocked=is_blocked)
        if is_blocked is not None
        else InvestigationWorker(queue, run, owner=owner, settings=settings)
    )
    if listener is not None:
        listener.add_handler(INVESTIGATION_QUEUED_CHANNEL, lambda _payload: worker.wake())
    return worker
