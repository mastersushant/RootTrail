"""Asynchronous processing of historical-import runs in `roottrail-worker` (T172; FR-033, R6).

`POST /api/v1/admin/imports` stores the bundle and queues an `ImportRun` (`VALIDATING`, unclaimed).
The scheduler ticks `ImportRunner.tick` every `IMPORT_RUNNER_INTERVAL`: while no kill switch is
active it claims one queued run with `FOR UPDATE SKIP LOCKED` (a claim older than
`STALE_CLAIM_AFTER`, left by a replica that died, is claimed again: the import is idempotent) and
runs the `HistoricalImporter`, which checks the kill switch before every record and every
embedding call and fails the run when a switch is active. No Kubernetes Job: the worker already
holds the app DB, embedding API key and pseudonymisation key Secrets the import needs.
"""

import asyncio
import logging
from datetime import timedelta
from typing import Final

from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from roottrail_app.config import Settings
from roottrail_app.config.model_settings import models_for_profile
from roottrail_domain.clock import Clock
from roottrail_knowledge.importer.import_store import ImportStore
from roottrail_knowledge.importer.importer import Embedder, HistoricalImporter, KillSwitchView
from roottrail_llm.gateway import EmbeddingGateway
from roottrail_safety.redaction import PipelineRedactor
from roottrail_safety.trace import AuditEventStore

__all__ = [
    "IMPORT_RUNNER_INTERVAL",
    "IMPORT_RUNNER_TASK_NAME",
    "STALE_CLAIM_AFTER",
    "ImportRunner",
    "build_import_runner",
    "import_embedder",
]

IMPORT_RUNNER_TASK_NAME: Final = "historical-import"
IMPORT_RUNNER_INTERVAL: Final = timedelta(seconds=10)
STALE_CLAIM_AFTER: Final = timedelta(hours=1)
MAX_RUNS_PER_TICK: Final = 4

_log: Final = logging.getLogger(__name__)


class ImportRunner:
    def __init__(
        self,
        engine: AsyncEngine,
        importer: HistoricalImporter,
        clock: Clock,
        *,
        kill_switch: KillSwitchView,
        owner: str,
        store: ImportStore | None = None,
    ) -> None:
        self._sessions = async_sessionmaker(engine, expire_on_commit=False)
        self._importer = importer
        self._clock = clock
        self._kill_switch = kill_switch
        self._owner = owner
        self._store = store or ImportStore()

    async def tick(self) -> None:
        """Scheduler entry point; never raises (except cancellation)."""
        try:
            await self.run_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the next tick tries again
            _log.warning("import runner tick failed", extra={"error": type(exc).__name__})

    async def run_once(self) -> int:
        """Claim and process queued runs; returns how many were processed."""
        done = 0
        for _ in range(MAX_RUNS_PER_TICK):
            if self._kill_switch.is_blocked():  # global switch: claim nothing
                break
            now = self._clock.now()
            async with self._sessions.begin() as db:
                run = await self._store.claim(
                    db, owner=self._owner, now=now, stale_before=now - STALE_CLAIM_AFTER
                )
            if run is None:
                break
            outcome = await self._importer.process(run, owner=self._owner)
            _log.info(
                "import run finished",
                extra={"import_run_id": str(run.id), "status": outcome.status.value},
            )
            done += 1
        return done


def import_embedder(settings: Settings) -> Embedder | None:
    """The `embedding` role's `EmbeddingGateway`, or `None` (entries are then embedded by the
    promotion run, T175b) without `roottrail.models` or when no embedding endpoint is usable."""
    if settings.models is None:
        return None
    try:
        # loopback endpoints (a local Ollama) only with the local profile, as for the investigations
        return EmbeddingGateway.from_settings(models_for_profile(settings.models, settings.profile))
    except (ValueError, OSError, KeyError) as exc:
        _log.warning("import embedding disabled", extra={"error": type(exc).__name__})
        return None


def build_import_runner(
    engine: AsyncEngine,
    clock: Clock,
    *,
    redactor: PipelineRedactor,
    embedder: Embedder | None,
    kill_switch: KillSwitchView,
    owner: str,
) -> ImportRunner:
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    importer = HistoricalImporter(
        sessions,
        redactor,
        clock,
        embedder=embedder,
        kill_switch=kill_switch,
        audit=AuditEventStore(redactor),
    )
    return ImportRunner(engine, importer, clock, kill_switch=kill_switch, owner=owner)
