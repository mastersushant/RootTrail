"""The memory promotion gate (T175b, T175c; FR-042, research R22, Principles IV and V).

New incident memory reaches similar-incident retrieval only through a batch promotion decided on
the replay benchmark:

1. `run_scheduled` (the `roottrail-eval run --suite memory-promotion` CronJob) closes the single
   `OPEN` batch (`EVALUATING`, `closed_at`, `entry_count`) and opens a new one in the same
   transaction. It does nothing (`BUSY`) while another batch is still `EVALUATING` within
   `roottrail.memory.promotion.evaluation-timeout`; a stale one is settled first.
2. Entries still without an embedding are embedded (the worker's `MemoryEmbeddingTask.run_once`,
   passed in as `embedder`); graded or imported entries still without one are deferred: they move,
   `PENDING`, to the open batch and are counted in the decision's audit event (never promoted
   without an embedding). A batch left empty is `PROMOTED` without a run.
3. The suite runner (`MemoryPromotionSuiteRunner`, implemented in `roottrail_eval`) replays the
   pilot cases; `compare_metrics` (shared with the release gate) compares the candidate with its
   paired baseline on `GATED_METRICS` against `roottrail.memory.promotion.tolerance`.
4. No regression: the batch is `PROMOTED`, its newest entry per investigation (or historical
   incident) becomes `ACTIVE` with `promoted_at`, and every older live entry of that
   investigation becomes `SUPERSEDED` (not only the one `supersedes_entry_id` names). Should a
   newer `ACTIVE` entry already exist (a batch promoted late by a waiver), the batch's entries are
   `SUPERSEDED` instead. Regression: batch and entries `REJECTED`, the report keeps the per-metric
   baseline, candidate and delta. The run's `regression` and `gate_status` (`PASSED`/`FAILED`) are
   written too.
5. A failed run (kill switch, model unavailable, crashed runner, or a stale batch found by the
   worker's `reconcile`) promotes nothing: its entries move to the open batch and the batch is
   closed as `REJECTED` without a regression flag (`regression` null), so it cannot be waived.

Waivers (T175c): a `REJECTED` batch with a regression is promoted only with one approval from each
`roottrail.benchmark.waiver.approver-groups` group by two different users
(`roottrail_domain.dual_approval`, as the assist-gate waiver); the run becomes `WAIVED` with the
waiver. Every decision, and every waiver approval (approver, group, redacted reason; a first
approval keeps the batch `REJECTED`), writes one `MEMORY_PROMOTION_DECIDED` audit event (metadata
only; no new audit action, so no migration).
"""

import asyncio
import json
import logging
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from decimal import Decimal
from enum import StrEnum, unique
from typing import Any, Final, Protocol
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_domain.clock import Clock
from roottrail_domain.dual_approval import Approval, ApproverGroups, NotAnApproverError
from roottrail_domain.errors import NotFoundError, ValidationFailedError
from roottrail_domain.model import (
    BenchmarkMemoryScope,
    BenchmarkRunStatus,
    BenchmarkSuite,
    Caller,
    PromotionBatchStatus,
    Role,
    new_id,
)
from roottrail_knowledge.benchmark.ports import BenchmarkRunRecord, MemoryPromotionSuiteRunner
from roottrail_knowledge.benchmark.regression import RegressionReport, compare_metrics
from roottrail_safety.redaction import RedactionError, Redactor
from roottrail_safety.trace import (
    SYSTEM_ACTOR,
    AuditEvents,
    AuditEventStore,
    ContentScrubber,
    MemoryPromotionAudit,
    MemoryWaiverApprovalAudit,
)

__all__ = [
    "DEFAULT_EVALUATION_TIMEOUT",
    "BatchEmbedder",
    "BatchNotWaivableError",
    "BatchPage",
    "BatchView",
    "ClosedBatch",
    "MemoryPromotionService",
    "PromotionDecision",
    "PromotionOutcome",
]

DEFAULT_EVALUATION_TIMEOUT: Final = timedelta(hours=6)
PAGE_SIZE: Final = 50
MAX_RECONCILED_PER_TICK: Final = 10
"""At most this many `EVALUATING` batches are looked at per bookkeeping tick (normally one)."""
TICK_TIMEOUT: Final = timedelta(seconds=10)
"""A bookkeeping tick gives up after this; the next tick continues (prompt worker shutdown)."""
MAX_EMBEDDING_ROUNDS: Final = 1000
_MAX_STORED_REASON: Final = 2000

_log: Final = logging.getLogger(__name__)

_BATCH_COLUMNS: Final = (
    "b.id, b.status, b.opened_at, b.closed_at, b.benchmark_run_id, b.baseline_run_id, "
    "b.regression, b.report, b.waiver, b.decided_at, b.decided_by, "
    "coalesce(b.entry_count, (SELECT count(*) FROM roottrail.incident_memory_entry e "
    "WHERE e.promotion_batch_id = b.id AND e.status = 'PENDING')) AS entry_count"
)
_LOCK_LIVE: Final = text(
    "SELECT id, status, closed_at FROM roottrail.memory_promotion_batch "
    "WHERE status IN ('OPEN', 'EVALUATING') ORDER BY opened_at FOR UPDATE"
)
_LOCK_BATCH: Final = text(
    "SELECT id, status, regression, report, waiver, benchmark_run_id "
    "FROM roottrail.memory_promotion_batch WHERE id = :id FOR UPDATE"
)
_LOCK_BATCH_SKIP: Final = text(
    "SELECT id, status, regression, report, waiver, benchmark_run_id "
    "FROM roottrail.memory_promotion_batch WHERE id = :id FOR UPDATE SKIP LOCKED"
)
"""Decisions never wait for a batch another transaction holds (a waiver approval, a concurrent
cycle): they report it as not decidable now and the next tick or cycle retries."""
_LOCK_TIMEOUT: Final = text("SET LOCAL lock_timeout = '5s'")
_EVALUATING: Final = text(
    "SELECT id, closed_at FROM roottrail.memory_promotion_batch WHERE status = 'EVALUATING' "
    "ORDER BY closed_at, id LIMIT :limit"
)
_OPEN_ID: Final = text("SELECT id FROM roottrail.memory_promotion_batch WHERE status = 'OPEN'")
_PENDING_COUNT: Final = text(
    "SELECT count(*) FROM roottrail.incident_memory_entry "
    "WHERE promotion_batch_id = :id AND status = 'PENDING'"
)
_CLOSE: Final = text(
    "UPDATE roottrail.memory_promotion_batch SET status = 'EVALUATING', closed_at = :now, "
    "entry_count = :count WHERE id = :id AND status = 'OPEN'"
)
_OPEN_NEW: Final = text(
    "INSERT INTO roottrail.memory_promotion_batch (id, status, opened_at) "
    "VALUES (:id, 'OPEN', :now)"
)
_SET_COUNT: Final = text(
    "UPDATE roottrail.memory_promotion_batch SET entry_count = :count WHERE id = :id"
)
_DEFER_UNEMBEDDED: Final = text(
    "UPDATE roottrail.incident_memory_entry SET promotion_batch_id = :open, updated_at = :now "
    "WHERE promotion_batch_id = :id AND status = 'PENDING' "
    "AND provenance <> 'INVESTIGATION_OUTCOME' AND embedding IS NULL RETURNING id"
)
_MOVE_PENDING: Final = text(
    "UPDATE roottrail.incident_memory_entry SET promotion_batch_id = :open, updated_at = :now "
    "WHERE promotion_batch_id = :id AND status = 'PENDING' RETURNING id"
)
_REJECT_ENTRIES: Final = text(
    "UPDATE roottrail.incident_memory_entry SET status = 'REJECTED', updated_at = :now "
    "WHERE promotion_batch_id = :id AND status = 'PENDING'"
)
# The newest entry per source (investigation or historical incident) among the batch's entries
# and the live ACTIVE ones becomes or stays ACTIVE; every other one becomes SUPERSEDED.
_PROMOTE_ENTRIES: Final = text(
    """
    WITH keys AS (
        SELECT DISTINCT coalesce(investigation_id, historical_incident_id) AS k
        FROM roottrail.incident_memory_entry
        WHERE promotion_batch_id = :id AND status IN ('PENDING', 'REJECTED')
    ), ranked AS (
        SELECT e.id, e.status, e.promotion_batch_id = :id AS in_batch,
            row_number() OVER (
                PARTITION BY coalesce(e.investigation_id, e.historical_incident_id)
                ORDER BY e.created_at DESC, (e.provenance = 'GRADED_INVESTIGATION') DESC,
                    e.id DESC
            ) AS rn
        FROM roottrail.incident_memory_entry e
        JOIN keys ON keys.k = coalesce(e.investigation_id, e.historical_incident_id)
        WHERE (e.promotion_batch_id = :id AND e.status IN ('PENDING', 'REJECTED'))
            OR e.status = 'ACTIVE'
    )
    UPDATE roottrail.incident_memory_entry t SET
        status = CASE WHEN r.rn = 1 THEN 'ACTIVE' ELSE 'SUPERSEDED' END,
        promoted_at = CASE WHEN r.rn = 1 AND r.in_batch THEN :now ELSE t.promoted_at END,
        updated_at = :now
    FROM ranked r
    WHERE t.id = r.id AND NOT (r.rn = 1 AND r.status = 'ACTIVE')
    """
)
_DECIDE: Final = text(
    "UPDATE roottrail.memory_promotion_batch SET status = :status, regression = :regression, "
    "report = CAST(:report AS jsonb), benchmark_run_id = :run_id, baseline_run_id = :baseline_id, "
    "decided_at = :now, decided_by = :decided_by WHERE id = :id"
)
_WAIVER_PENDING: Final = text(
    "UPDATE roottrail.memory_promotion_batch SET waiver = CAST(:waiver AS jsonb) WHERE id = :id"
)
_WAIVE: Final = text(
    "UPDATE roottrail.memory_promotion_batch SET status = 'PROMOTED', "
    "waiver = CAST(:waiver AS jsonb), decided_at = :now, decided_by = :decided_by WHERE id = :id"
)
_RUN_GATE: Final = text(
    "UPDATE roottrail.benchmark_run SET regression = :regression, gate_status = :gate "
    "WHERE id = :id AND status = 'COMPLETED' AND gate_status = 'PENDING'"
)
_RUN_WAIVED: Final = text(
    "UPDATE roottrail.benchmark_run SET waiver = CAST(:waiver AS jsonb), gate_status = 'WAIVED' "
    "WHERE id = :id AND status = 'COMPLETED' AND gate_status = 'FAILED'"
)
_CANDIDATE_RUN: Final = text(
    "SELECT id, status, metrics, baseline_run_id, failure_reason FROM roottrail.benchmark_run "
    "WHERE memory_promotion_batch_id = :id AND memory_scope = 'ACTIVE_PLUS_BATCH' "
    "ORDER BY started_at DESC, id DESC LIMIT 1"
)
_RUN_METRICS: Final = text("SELECT metrics FROM roottrail.benchmark_run WHERE id = :id")

_APPROVALS: Final = TypeAdapter(tuple[Approval, ...])


class BatchEmbedder(Protocol):
    """`MemoryEmbeddingTask.run_once`: embeds pending graded entries, returns how many."""

    async def run_once(self) -> int: ...


@unique
class PromotionDecision(StrEnum):
    PROMOTED = "PROMOTED"
    REJECTED = "REJECTED"
    FAILED = "FAILED"
    """The run did not complete: nothing promoted, entries moved to the open batch."""
    EMPTY = "EMPTY"
    """Nothing to evaluate: the closed batch was promoted without a run."""
    BUSY = "BUSY"
    """Another batch is still being evaluated (within the evaluation timeout): nothing done."""


@dataclass(frozen=True, slots=True)
class PromotionOutcome:
    batch_id: UUID | None
    decision: PromotionDecision
    regression: bool | None = None
    benchmark_run_id: UUID | None = None
    report: Mapping[str, Any] | None = None
    deferred_entries: int = 0


@dataclass(frozen=True, slots=True)
class ClosedBatch:
    id: UUID
    entry_count: int
    closed_at: datetime
    open_batch_id: UUID


@dataclass(frozen=True, slots=True)
class BatchView:
    """`MemoryPromotionBatch` as the API shows it (metadata only, no memory content)."""

    id: UUID
    status: PromotionBatchStatus
    opened_at: datetime
    closed_at: datetime | None
    entry_count: int
    benchmark_run_id: UUID | None
    baseline_run_id: UUID | None
    regression: bool | None
    report: Mapping[str, Any] | None
    waiver: Mapping[str, Any] | None
    decided_at: datetime | None
    decided_by: str | None


@dataclass(frozen=True, slots=True)
class BatchPage:
    items: Sequence[BatchView] = field(default_factory=list[BatchView])
    next_after: tuple[datetime, UUID] | None = None
    """Keyset position of the next page (`opened_at`, `id` of the last item)."""


@dataclass(frozen=True, slots=True)
class _Deferred:
    moved: int
    remaining: int


class BatchNotWaivableError(ValidationFailedError):
    def __init__(self) -> None:
        super().__init__("only a REJECTED batch with a regression can be waived")


def _view(row: Any) -> BatchView:
    return BatchView(
        id=row.id,
        status=PromotionBatchStatus(row.status),
        opened_at=row.opened_at,
        closed_at=row.closed_at,
        entry_count=int(row.entry_count or 0),
        benchmark_run_id=row.benchmark_run_id,
        baseline_run_id=row.baseline_run_id,
        regression=row.regression,
        report=row.report,
        waiver=row.waiver,
        decided_at=row.decided_at,
        decided_by=row.decided_by,
    )


def _metrics(value: object) -> dict[str, float | None]:
    if not isinstance(value, Mapping):
        return {}
    data: Mapping[str, Any] = value  # pyright: ignore[reportUnknownVariableType]
    return {
        str(k): (float(v) if isinstance(v, int | float) and not isinstance(v, bool) else None)
        for k, v in data.items()
    }


def _deltas(report: RegressionReport | None) -> dict[str, Decimal]:
    if report is None:
        return {}
    return {
        name: Decimal(str(d.delta)) for name, d in report.metrics.items() if d.delta is not None
    }


def _report_deltas(report: object) -> dict[str, Decimal]:
    """Deltas of a stored `MemoryPromotionBatch.report`."""
    if not isinstance(report, Mapping):
        return {}
    data: Mapping[str, Any] = report  # pyright: ignore[reportUnknownVariableType]
    out: dict[str, Decimal] = {}
    for name, value in data.items():
        if isinstance(value, Mapping):
            delta = value.get("delta")  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
            if isinstance(delta, int | float) and not isinstance(delta, bool):
                out[str(name)] = Decimal(str(delta))
    return out


def _approvals_of(waiver: object) -> tuple[Approval, ...]:
    if not isinstance(waiver, Mapping):
        return ()
    data: Mapping[str, Any] = waiver  # pyright: ignore[reportUnknownVariableType]
    return _APPROVALS.validate_python(data.get("approvals", []))


def _waiver_json(approvals: Sequence[Approval]) -> str:
    """data-model.md `MemoryPromotionBatch.waiver`: `{reason, approvals: [{subject, group, at}]}`
    (each approval also keeps its own redacted reason; `reason` is the first one)."""
    return json.dumps(
        {
            "reason": approvals[0].reason,
            "approvals": [
                {"subject": a.subject, "group": a.group, "reason": a.reason, "at": a.at.isoformat()}
                for a in approvals
            ],
        }
    )


class MemoryPromotionService:
    """Closes, evaluates and decides memory promotion batches; records waiver approvals."""

    def __init__(
        self,
        engine: AsyncEngine,
        clock: Clock,
        scrubber: ContentScrubber,
        *,
        tolerance: Decimal = Decimal(0),
        evaluation_timeout: timedelta = DEFAULT_EVALUATION_TIMEOUT,
        approvers: ApproverGroups | None = None,
        redactor: Redactor | None = None,
    ) -> None:
        if not Decimal(0) <= tolerance <= Decimal("0.05"):
            msg = "roottrail.memory.promotion.tolerance must be 0.0-0.05"
            raise ValueError(msg)
        self._sessions = async_sessionmaker[AsyncSession](engine, expire_on_commit=False)
        self._clock = clock
        self._audit = AuditEventStore(scrubber)
        self._tolerance = tolerance
        self._timeout = evaluation_timeout
        self._approvers = approvers
        self._redactor = redactor

    # --- the scheduled cycle (roottrail-eval CronJob) ------------------------------------------

    async def run_scheduled(
        self, runner: MemoryPromotionSuiteRunner, embedder: BatchEmbedder | None = None
    ) -> PromotionOutcome:
        """One promotion cycle: settle stale batches, close, embed, replay, decide."""
        busy = [o for o in await self.reconcile() if o.decision is PromotionDecision.BUSY]
        if busy:
            return busy[0]
        closed = await self.close_open_batch()
        if closed is None:
            return PromotionOutcome(None, PromotionDecision.BUSY)
        if closed.entry_count == 0:
            return await self._decide_empty(closed.id, deferred=0)
        if embedder is not None:
            await self._embed(embedder)
        deferred = await self._defer_unembedded(closed.id)
        if deferred.remaining == 0:
            return await self._decide_empty(closed.id, deferred=deferred.moved)
        try:
            run = await runner.run_memory_promotion(closed.id)
        except asyncio.CancelledError:
            raise  # the batch stays EVALUATING; `reconcile` settles it after the timeout
        except Exception as exc:  # noqa: BLE001 - a crashed replay promotes nothing
            _log.warning(
                "memory promotion run failed",
                extra={"batch_id": str(closed.id), "error": type(exc).__name__},
            )
            outcome = await self.fail(closed.id, type(exc).__name__, deferred=deferred.moved)
            return outcome or PromotionOutcome(closed.id, PromotionDecision.FAILED)
        return await self.decide(closed.id, run, deferred=deferred.moved)

    async def close_open_batch(self) -> ClosedBatch | None:
        """`OPEN` → `EVALUATING` and a new `OPEN` batch; `None` while one is `EVALUATING`."""
        now = self._clock.now()
        async with self._sessions() as session, session.begin():
            live = list(await session.execute(_LOCK_LIVE))
            if any(row.status == PromotionBatchStatus.EVALUATING for row in live):
                return None
            (current,) = [row for row in live if row.status == PromotionBatchStatus.OPEN]
            count = int((await session.execute(_PENDING_COUNT, {"id": current.id})).scalar_one())
            await session.execute(_CLOSE, {"id": current.id, "now": now, "count": count})
            new_open = new_id(now)
            await session.execute(_OPEN_NEW, {"id": new_open, "now": now})
        return ClosedBatch(id=current.id, entry_count=count, closed_at=now, open_batch_id=new_open)

    async def decide(
        self, batch_id: UUID, run: BenchmarkRunRecord, *, deferred: int = 0
    ) -> PromotionOutcome:
        """Apply the run's result to an `EVALUATING` batch (no-op if it was decided meanwhile)."""
        if run.status is not BenchmarkRunStatus.COMPLETED:
            outcome = await self.fail(
                batch_id, run.failure_reason or run.status.value, run_id=run.id, deferred=deferred
            )
            return outcome or PromotionOutcome(batch_id, PromotionDecision.FAILED)
        baseline = run.baseline.metrics if run.baseline is not None else None
        if baseline is None and run.baseline_run_id is not None:
            async with self._sessions() as session:
                stored = await session.execute(_RUN_METRICS, {"id": run.baseline_run_id})
                baseline = _metrics(stored.scalar_one_or_none())
        if baseline is None:
            outcome = await self.fail(batch_id, "NO_BASELINE", run_id=run.id, deferred=deferred)
            return outcome or PromotionOutcome(batch_id, PromotionDecision.FAILED)
        report = compare_metrics(baseline, run.metrics, float(self._tolerance))
        baseline_id = run.baseline_run_id or (run.baseline.id if run.baseline else None)
        now = self._clock.now()
        async with self._sessions() as session, session.begin():
            await session.execute(_LOCK_TIMEOUT)
            locked = (await session.execute(_LOCK_BATCH_SKIP, {"id": batch_id})).first()
            if locked is None or locked.status != PromotionBatchStatus.EVALUATING:
                return PromotionOutcome(batch_id, PromotionDecision.BUSY)
            await session.execute(
                _RUN_GATE,
                {
                    "id": run.id,
                    "regression": report.regression,
                    "gate": "FAILED" if report.regression else "PASSED",
                },
            )
            if report.regression:
                await session.execute(_REJECT_ENTRIES, {"id": batch_id, "now": now})
                status = PromotionBatchStatus.REJECTED
            else:
                await session.execute(_PROMOTE_ENTRIES, {"id": batch_id, "now": now})
                status = PromotionBatchStatus.PROMOTED
            await session.execute(
                _DECIDE,
                {
                    "id": batch_id,
                    "status": status.value,
                    "regression": report.regression,
                    "report": json.dumps(report.as_json()),
                    "run_id": run.id,
                    "baseline_id": baseline_id,
                    "now": now,
                    "decided_by": SYSTEM_ACTOR,
                },
            )
            await self._audit_decision(
                session,
                MemoryPromotionAudit(
                    batch_id=batch_id,
                    decision=status.value,
                    regression=report.regression,
                    metric_deltas=_deltas(report),
                    deferred_entries=deferred,
                ),
            )
        return PromotionOutcome(
            batch_id,
            PromotionDecision.REJECTED if report.regression else PromotionDecision.PROMOTED,
            regression=report.regression,
            benchmark_run_id=run.id,
            report=report.as_json(),
            deferred_entries=deferred,
        )

    async def fail(
        self, batch_id: UUID, reason: str, *, run_id: UUID | None = None, deferred: int = 0
    ) -> PromotionOutcome | None:
        """A run that did not complete: nothing is promoted, the batch's entries move to the open
        batch and the batch is closed `REJECTED` without a regression flag. `None` unless the
        batch is `EVALUATING`."""
        now = self._clock.now()
        async with self._sessions() as session, session.begin():
            await session.execute(_LOCK_TIMEOUT)
            locked = (await session.execute(_LOCK_BATCH_SKIP, {"id": batch_id})).first()
            if locked is None or locked.status != PromotionBatchStatus.EVALUATING:
                return None
            open_id = (await session.execute(_OPEN_ID)).scalar_one()
            moved = list(
                await session.execute(_MOVE_PENDING, {"id": batch_id, "open": open_id, "now": now})
            )
            await session.execute(
                _DECIDE,
                {
                    "id": batch_id,
                    "status": PromotionBatchStatus.REJECTED.value,
                    "regression": None,
                    "report": None,
                    "run_id": run_id,
                    "baseline_id": None,
                    "now": now,
                    "decided_by": SYSTEM_ACTOR,
                },
            )
            await self._audit_decision(
                session,
                MemoryPromotionAudit(
                    batch_id=batch_id,
                    decision=PromotionBatchStatus.REJECTED.value,
                    regression=False,
                    run_failed=True,
                    deferred_entries=deferred + len(moved),
                ),
            )
        _log.warning(
            "memory promotion run did not complete; entries moved to the open batch",
            extra={"batch_id": str(batch_id), "reason": reason[:200], "moved": len(moved)},
        )
        return PromotionOutcome(
            batch_id,
            PromotionDecision.FAILED,
            benchmark_run_id=run_id,
            deferred_entries=deferred + len(moved),
        )

    async def reconcile(self) -> list[PromotionOutcome]:
        """The worker's bookkeeping: settle `EVALUATING` batches from their stored run.

        A finished candidate run is applied (`decide`/`fail`); a batch without a finished run
        after the evaluation timeout is failed; any other batch is reported `BUSY`."""
        now = self._clock.now()
        async with self._sessions() as session:
            evaluating = list(
                await session.execute(_EVALUATING, {"limit": MAX_RECONCILED_PER_TICK})
            )
        outcomes: list[PromotionOutcome] = []
        for row in evaluating:
            async with self._sessions() as session:
                run = (await session.execute(_CANDIDATE_RUN, {"id": row.id})).first()
            if run is not None and run.status != BenchmarkRunStatus.RUNNING:
                outcomes.append(await self.decide(row.id, self._stored_record(row.id, run)))
            elif row.closed_at + self._timeout <= now:
                outcome = await self.fail(
                    row.id, "EVALUATION_TIMEOUT", run_id=run.id if run is not None else None
                )
                if outcome is not None:
                    outcomes.append(outcome)
            else:
                outcomes.append(PromotionOutcome(row.id, PromotionDecision.BUSY))
        return outcomes

    async def tick(self) -> None:
        """Scheduler entry point of `reconcile`; never raises (except cancellation)."""
        try:
            async with asyncio.timeout(TICK_TIMEOUT.total_seconds()):
                await self.reconcile()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the next tick tries again
            _log.warning("memory promotion bookkeeping failed", extra={"error": type(exc).__name__})

    # --- waiver approvals (T175c) -------------------------------------------------------------

    def is_approver(self, caller: Caller) -> bool:
        return self._approvers is not None and self._approvers.is_approver(caller)

    async def approve_waiver(
        self, batch_id: UUID, caller: Caller, reason: str, *, role: Role | None = None
    ) -> BatchView:
        """Record the caller's approval; the second group's approval promotes the batch.

        Raises `NotAnApproverError` (403), `NotFoundError` (404), `BatchNotWaivableError` and
        `ValidationFailedError` (422) and `DuplicateApprovalError` (same user or group, 409)."""
        approvers = self._approvers
        if approvers is None or not approvers.is_approver(caller):
            raise NotAnApproverError
        stored_reason = self._redact(ApproverGroups.require_reason(reason), batch_id)
        now = self._clock.now()
        async with self._sessions() as session, session.begin():
            locked = (await session.execute(_LOCK_BATCH, {"id": batch_id})).first()
            if locked is None:
                raise NotFoundError(str(batch_id))
            if locked.status != PromotionBatchStatus.REJECTED or locked.regression is not True:
                raise BatchNotWaivableError
            existing = _approvals_of(locked.waiver)
            group = approvers.group_for(caller, existing)
            approvals = (
                *existing,
                Approval(subject=caller.subject, group=group, reason=stored_reason, at=now),
            )
            waiver = _waiver_json(approvals)
            audited = MemoryWaiverApprovalAudit(
                approver=caller.subject, group=group, reason=stored_reason
            )
            if not approvers.is_complete(approvals):
                await session.execute(_WAIVER_PENDING, {"id": batch_id, "waiver": waiver})
                # A recorded first approval is audited too; the batch stays REJECTED.
                await self._audit_decision(
                    session,
                    MemoryPromotionAudit(
                        batch_id=batch_id,
                        decision=PromotionBatchStatus.REJECTED.value,
                        regression=True,
                        metric_deltas=_report_deltas(locked.report),
                        approvers=tuple(a.subject for a in approvals),
                        approval=audited,
                    ),
                    actor=caller.subject,
                    role=role,
                )
            else:
                subjects = tuple(a.subject for a in approvals)
                await session.execute(_PROMOTE_ENTRIES, {"id": batch_id, "now": now})
                await session.execute(
                    _WAIVE,
                    {
                        "id": batch_id,
                        "waiver": waiver,
                        "now": now,
                        "decided_by": ",".join(subjects),
                    },
                )
                if locked.benchmark_run_id is not None:
                    await session.execute(
                        _RUN_WAIVED, {"id": locked.benchmark_run_id, "waiver": waiver}
                    )
                await self._audit_decision(
                    session,
                    MemoryPromotionAudit(
                        batch_id=batch_id,
                        decision=PromotionBatchStatus.PROMOTED.value,
                        regression=True,
                        metric_deltas=_report_deltas(locked.report),
                        approvers=subjects,
                        waived=True,
                        approval=audited,
                    ),
                    actor=caller.subject,
                    role=role,
                )
            view = await self._get(session, batch_id)
        if view is None:  # pragma: no cover - locked above
            raise NotFoundError(str(batch_id))
        return view

    # --- queries ------------------------------------------------------------------------------

    async def get(self, batch_id: UUID) -> BatchView | None:
        async with self._sessions() as session:
            return await self._get(session, batch_id)

    async def list_batches(
        self,
        *,
        status: PromotionBatchStatus | None = None,
        after: tuple[datetime, UUID] | None = None,
        limit: int = PAGE_SIZE,
    ) -> BatchPage:
        """Newest first (`opened_at`, `id`), keyset-paginated."""
        clauses: list[str] = []
        params: dict[str, Any] = {"limit": limit + 1}
        if status is not None:
            clauses.append("b.status = :status")
            params["status"] = status.value
        if after is not None:
            clauses.append("(b.opened_at, b.id) < (:after_at, :after_id)")
            params["after_at"], params["after_id"] = after
        where = " WHERE " + " AND ".join(clauses) if clauses else ""
        sql = text(
            f"SELECT {_BATCH_COLUMNS} FROM roottrail.memory_promotion_batch b{where} "  # noqa: S608 - constant clauses
            "ORDER BY b.opened_at DESC, b.id DESC LIMIT :limit"
        )
        async with self._sessions() as session:
            rows = [_view(r) for r in await session.execute(sql, params)]
        page = rows[:limit]
        next_after = (page[-1].opened_at, page[-1].id) if len(rows) > limit and page else None
        return BatchPage(items=page, next_after=next_after)

    # --- internals ----------------------------------------------------------------------------

    async def _get(self, session: AsyncSession, batch_id: UUID) -> BatchView | None:
        sql = text(
            f"SELECT {_BATCH_COLUMNS} FROM roottrail.memory_promotion_batch b "  # noqa: S608 - constant
            "WHERE b.id = :id"
        )
        row = (await session.execute(sql, {"id": batch_id})).first()
        return _view(row) if row is not None else None

    async def _embed(self, embedder: BatchEmbedder) -> None:
        for _ in range(MAX_EMBEDDING_ROUNDS):
            try:
                if await embedder.run_once() == 0:
                    return
            except asyncio.CancelledError:
                raise
            except Exception as exc:  # noqa: BLE001 - unembedded entries are deferred instead
                _log.warning(
                    "memory promotion: embedding failed", extra={"error": type(exc).__name__}
                )
                return

    async def _defer_unembedded(self, batch_id: UUID) -> _Deferred:
        """Graded or imported entries still without an embedding wait in the open batch."""
        now = self._clock.now()
        async with self._sessions() as session, session.begin():
            open_id = (await session.execute(_OPEN_ID)).scalar_one()
            moved = list(
                await session.execute(
                    _DEFER_UNEMBEDDED, {"id": batch_id, "open": open_id, "now": now}
                )
            )
            remaining = int((await session.execute(_PENDING_COUNT, {"id": batch_id})).scalar_one())
            if moved:
                await session.execute(_SET_COUNT, {"id": batch_id, "count": remaining})
        return _Deferred(moved=len(moved), remaining=remaining)

    async def _decide_empty(self, batch_id: UUID, *, deferred: int) -> PromotionOutcome:
        now = self._clock.now()
        async with self._sessions() as session, session.begin():
            await session.execute(_LOCK_TIMEOUT)
            locked = (await session.execute(_LOCK_BATCH_SKIP, {"id": batch_id})).first()
            if locked is None or locked.status != PromotionBatchStatus.EVALUATING:
                return PromotionOutcome(batch_id, PromotionDecision.BUSY)
            await session.execute(
                _DECIDE,
                {
                    "id": batch_id,
                    "status": PromotionBatchStatus.PROMOTED.value,
                    "regression": None,
                    "report": None,
                    "run_id": None,
                    "baseline_id": None,
                    "now": now,
                    "decided_by": SYSTEM_ACTOR,
                },
            )
            await self._audit_decision(
                session,
                MemoryPromotionAudit(
                    batch_id=batch_id,
                    decision=PromotionBatchStatus.PROMOTED.value,
                    regression=False,
                    deferred_entries=deferred,
                ),
            )
        return PromotionOutcome(batch_id, PromotionDecision.EMPTY, deferred_entries=deferred)

    async def _audit_decision(
        self,
        session: AsyncSession,
        decision: MemoryPromotionAudit,
        *,
        actor: str = SYSTEM_ACTOR,
        role: Role | None = None,
    ) -> None:
        await self._audit.append(
            session, AuditEvents.memory_promotion_decided(actor, role, decision)
        )

    @staticmethod
    def _stored_record(batch_id: UUID, row: Any) -> BenchmarkRunRecord:
        """The candidate run as stored (the bookkeeping has no runner result)."""
        return BenchmarkRunRecord(
            id=row.id,
            suite=BenchmarkSuite.MEMORY_PROMOTION,
            status=BenchmarkRunStatus(row.status),
            release_version="",
            model_routing_version="",
            memory_scope=BenchmarkMemoryScope.ACTIVE_PLUS_BATCH,
            memory_promotion_batch_id=batch_id,
            metrics=_metrics(row.metrics),
            baseline_run_id=row.baseline_run_id,
            failure_reason=row.failure_reason,
        )

    def _redact(self, reason: str, batch_id: UUID) -> str:
        if self._redactor is None:
            msg = "waiver approvals need a redactor"
            raise ValidationFailedError(msg)
        try:
            redacted = self._redactor.redact_text(reason, str(batch_id)).value
        except RedactionError:
            msg = "the reason could not be redacted"
            raise ValidationFailedError(msg) from None
        if len(redacted) > _MAX_STORED_REASON:
            msg = "the reason is too long after redaction"
            raise ValidationFailedError(msg)
        return redacted
