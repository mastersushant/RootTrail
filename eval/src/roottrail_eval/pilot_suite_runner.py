"""The in-cluster pilot suite (T175; research R17, R22, R11; Principle IV).

`roottrail-eval run --suite pilot` reads the active `benchmark_case` rows, replays each case and
writes one `benchmark_run` with a `benchmark_result` per case and the data-model.md
`BenchmarkRun.metrics` keys. The same runner serves the memory promotion gate
(`MemoryPromotionSuiteRunner`): a paired baseline (`ACTIVE` memory) and candidate (`ACTIVE` plus
the batch) replay under one `model_routing_version`, with leave-one-out exclusion of the memory
entries derived from the replayed case.

- `REPLAYABLE` cases go through the `PilotCaseReplayer` (recorded evidence, guarded model path);
  `LABEL_ONLY` cases are scored on retrieval and category only, through the `LeadRetriever`.
- Kill switch (R11, FR-017): a watchdog polls the `KillSwitchGuard` every `halt_poll_s` (1 s) and
  cancels the replay in progress; the run ends `FAILED` (`KILL_SWITCH`) well within 10 s, since
  the guard itself fails closed after its 6 s staleness bound. The guarded model gateway also
  refuses every model call while the switch is active.
- A case that cannot be replayed is recorded as an `ERROR` result and counted in `errorCount`;
  it counts for no metric.
"""

import asyncio
import logging
from collections.abc import Coroutine, Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from typing import Any, Final, Protocol
from uuid import UUID

from roottrail_domain.clock import Clock
from roottrail_domain.model import (
    BenchmarkMemoryScope,
    BenchmarkRunStatus,
    BenchmarkSuite,
    Replayability,
    SimilarIncidentLead,
)
from roottrail_eval.models import CaseOutcome
from roottrail_eval.pilot_cases import (
    MemoryView,
    PilotCase,
    PilotScore,
    aggregate_pilot,
    score_label_only,
    score_replayed,
)
from roottrail_knowledge.benchmark.ports import BenchmarkRunRecord
from roottrail_safety.killswitch import KillSwitchEngaged

__all__ = [
    "KILL_SWITCH_REASON",
    "KillSwitchProbe",
    "LeadRetriever",
    "PilotCaseReplayer",
    "PilotSuiteRunner",
    "RunStore",
]

_log = logging.getLogger(__name__)

KILL_SWITCH_REASON: Final = "KILL_SWITCH"
LEAD_LIMIT: Final = 3


class PilotCaseReplayer(Protocol):
    name: str

    async def replay(self, case: PilotCase, view: MemoryView) -> CaseOutcome:
        """Replay a `REPLAYABLE` case with its recorded evidence and the memory of `view`.

        Raises only for a broken case (`ValueError`/`OSError`) or the kill switch.
        """
        ...


class LeadRetriever(Protocol):
    async def leads(
        self, case: PilotCase, view: MemoryView, limit: int
    ) -> Sequence[SimilarIncidentLead]:
        """Similar-incident leads for the case's alert fixture, best first."""
        ...


class RunStore(Protocol):
    """What the runner needs of `roottrail_eval.pilot_store.PilotStore`."""

    async def active_cases(self) -> list[PilotCase]: ...

    async def create_run(
        self,
        *,
        suite: BenchmarkSuite,
        release: str,
        routing_version: str,
        scope: BenchmarkMemoryScope,
        started_at: datetime,
        batch_id: UUID | None = None,
        baseline_run_id: UUID | None = None,
        prompt_set_sha: str | None = None,
    ) -> UUID: ...

    async def add_result(self, run_id: UUID, score: PilotScore, trace_ref: str | None) -> None: ...

    async def finish_run(
        self,
        run_id: UUID,
        *,
        status: BenchmarkRunStatus,
        finished_at: datetime,
        metrics: Mapping[str, float | None],
        case_count: int,
        failure_reason: str | None = None,
    ) -> None: ...

    async def run(self, run_id: UUID) -> BenchmarkRunRecord | None: ...

    async def matches(self, run_id: UUID) -> dict[UUID, tuple[bool | None, bool | None]]: ...


class KillSwitchProbe(Protocol):
    def is_blocked(self, service_id: UUID | None = None) -> bool: ...


class _Halted(Exception):  # noqa: N818 - internal signal
    pass


class PilotSuiteRunner:
    """Implements `roottrail_knowledge.benchmark.ports.MemoryPromotionSuiteRunner`."""

    def __init__(
        self,
        store: RunStore,
        replayer: PilotCaseReplayer,
        retriever: LeadRetriever,
        kill_switch: KillSwitchProbe,
        clock: Clock,
        *,
        release: str,
        routing_version: str,
        prompt_set_sha: str | None = None,
        halt_poll_s: float = 1.0,
    ) -> None:
        self._store = store
        self._replayer = replayer
        self._retriever = retriever
        self._kill_switch = kill_switch
        self._clock = clock
        self._release = release
        self._routing_version = routing_version
        self._prompt_set_sha = prompt_set_sha
        self._halt_poll_s = halt_poll_s

    @property
    def routing_version(self) -> str:
        return self._routing_version

    # -- suites ------------------------------------------------------------------------------

    async def run_pilot(self) -> BenchmarkRunRecord:
        """`--suite pilot`: every active case against the `ACTIVE` memory."""
        return await self._run(BenchmarkSuite.PILOT, BenchmarkMemoryScope.ACTIVE)

    async def run_memory_promotion(self, batch_id: UUID) -> BenchmarkRunRecord:
        """`MemoryPromotionSuiteRunner`: paired baseline and candidate replay (R22)."""
        baseline = await self._run(
            BenchmarkSuite.MEMORY_PROMOTION, BenchmarkMemoryScope.ACTIVE, batch_id=batch_id
        )
        if baseline.status is not BenchmarkRunStatus.COMPLETED:
            run_id = await self._create(
                BenchmarkSuite.MEMORY_PROMOTION,
                BenchmarkMemoryScope.ACTIVE_PLUS_BATCH,
                batch_id,
                baseline.id,
            )
            await self._store.finish_run(
                run_id,
                status=BenchmarkRunStatus.FAILED,
                finished_at=self._clock.now(),
                metrics={},
                case_count=0,
                failure_reason=f"BASELINE_FAILED: {baseline.failure_reason or 'unknown'}",
            )
            candidate = await self._require(run_id)
            return replace(candidate, baseline=baseline)
        candidate = await self._run(
            BenchmarkSuite.MEMORY_PROMOTION,
            BenchmarkMemoryScope.ACTIVE_PLUS_BATCH,
            batch_id=batch_id,
            baseline_run_id=baseline.id,
        )
        changed: tuple[UUID, ...] = ()
        if candidate.status is BenchmarkRunStatus.COMPLETED:
            before = await self._store.matches(baseline.id)
            after = await self._store.matches(candidate.id)
            changed = tuple(sorted((c for c in after if after[c] != before.get(c)), key=str))
        return replace(candidate, baseline=baseline, changed_case_ids=changed)

    # -- one run -----------------------------------------------------------------------------

    async def _create(
        self,
        suite: BenchmarkSuite,
        scope: BenchmarkMemoryScope,
        batch_id: UUID | None,
        baseline_run_id: UUID | None,
    ) -> UUID:
        return await self._store.create_run(
            suite=suite,
            release=self._release,
            routing_version=self._routing_version,
            scope=scope,
            started_at=self._clock.now(),
            batch_id=batch_id,
            baseline_run_id=baseline_run_id,
            prompt_set_sha=self._prompt_set_sha,
        )

    async def _require(self, run_id: UUID) -> BenchmarkRunRecord:
        record = await self._store.run(run_id)
        if record is None:  # pragma: no cover - the row was just written
            msg = f"benchmark run {run_id} vanished"
            raise RuntimeError(msg)
        return record

    async def _run(
        self,
        suite: BenchmarkSuite,
        scope: BenchmarkMemoryScope,
        *,
        batch_id: UUID | None = None,
        baseline_run_id: UUID | None = None,
    ) -> BenchmarkRunRecord:
        run_id = await self._create(suite, scope, batch_id, baseline_run_id)
        include = batch_id if scope is BenchmarkMemoryScope.ACTIVE_PLUS_BATCH else None
        scores: list[PilotScore] = []
        status = BenchmarkRunStatus.COMPLETED
        reason: str | None = None
        try:
            await self._watched(self._score_all(run_id, include, scores))
        except (_Halted, KillSwitchEngaged):
            status, reason = BenchmarkRunStatus.FAILED, KILL_SWITCH_REASON
        except Exception as exc:  # noqa: BLE001 - a failed run is recorded, never left RUNNING
            _log.exception("benchmark run failed", extra={"run_id": str(run_id)})
            status, reason = BenchmarkRunStatus.FAILED, f"{type(exc).__name__}: {str(exc)[:300]}"
        if status is BenchmarkRunStatus.COMPLETED and not scores:
            status, reason = BenchmarkRunStatus.FAILED, "NO_ACTIVE_CASES"
        await self._store.finish_run(
            run_id,
            status=status,
            finished_at=self._clock.now(),
            metrics=aggregate_pilot(scores) if status is BenchmarkRunStatus.COMPLETED else {},
            case_count=len(scores),
            failure_reason=reason,
        )
        return await self._require(run_id)

    async def _watched(self, work: Coroutine[Any, Any, None]) -> None:
        """Run `work`, cancelling it as soon as the kill switch blocks (polled every
        `halt_poll_s`)."""
        task = asyncio.ensure_future(work)
        try:
            while not task.done():
                if self._kill_switch.is_blocked():
                    raise _Halted
                await asyncio.wait({task}, timeout=self._halt_poll_s)
            task.result()
        finally:
            if not task.done():
                task.cancel()
                await asyncio.gather(task, return_exceptions=True)

    async def _score_all(
        self, run_id: UUID, include_batch_id: UUID | None, scores: list[PilotScore]
    ) -> None:
        for case in await self._store.active_cases():
            if self._kill_switch.is_blocked():
                raise _Halted
            score = await self._score(case, case.leave_one_out(include_batch_id))
            await self._store.add_result(run_id, score, trace_ref=None)
            scores.append(score)

    async def _score(self, case: PilotCase, view: MemoryView) -> PilotScore:
        try:
            if case.replayability is Replayability.LABEL_ONLY or not case.evidence_items:
                leads = await self._retriever.leads(case, view, LEAD_LIMIT)
                return score_label_only(
                    case,
                    [lead.root_cause_category for lead in leads],
                    [lead.memory_entry_id for lead in leads],
                )
            return score_replayed(case, await self._replayer.replay(case, view))
        except (asyncio.CancelledError, KillSwitchEngaged):
            raise
        except Exception as exc:  # noqa: BLE001 - a broken case is reported, the run goes on
            return PilotScore(
                case_id=case.id,
                label_only=case.replayability is Replayability.LABEL_ONLY,
                outcome="ERROR",
                top1=None,
                top3=None,
                error=f"{type(exc).__name__}: {str(exc)[:300]}",
            )
