"""`MemoryWriter`: writes incident memory when an investigation ends or is graded (T141).

- `investigation_ended` (the pipeline's `InvestigationOutcomeSink`, roottrail-worker): one
  `INVESTIGATION_OUTCOME` entry for every ended investigation (completed, insufficient evidence,
  partial, halted or failed; FR-032), in its own transaction. It has no root cause and no
  embedding and is never retrievable. A failure is logged and swallowed: recording memory must not
  mask the investigation's end state.
- `grade_recorded` (the grading side's `GradedMemorySink`, in the grading transaction of
  roottrail-api; `record_graded` does the work): a
  `GRADED_INVESTIGATION` entry with the redacted actual cause and postmortem, superseding the
  previous entry of the investigation (FR-042, FR-043). It never touches an existing entry and
  never calls the model: the entry is written without an embedding, which the worker's
  memory-embedding task adds (plan P15).

Every entry is created `PENDING` in the `OPEN` promotion batch; only the promotion decision of the
batch (T175b) makes it `ACTIVE`.
"""

import asyncio
import logging
from collections.abc import Callable
from contextlib import AbstractAsyncContextManager
from dataclasses import replace
from typing import Final
from uuid import UUID

from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from roottrail_domain.clock import Clock
from roottrail_domain.model import InvestigationEnded
from roottrail_knowledge.grading.ports import RedactedGrade
from roottrail_knowledge.memory.entry_builder import MemoryEntryBuilder
from roottrail_knowledge.memory.memory_entry import GradedMemoryInput, InvestigationContext
from roottrail_knowledge.memory.memory_store import MemoryStore, SqlMemoryStore, SqlRunner

__all__ = ["MemoryWriter"]

_log: Final = logging.getLogger(__name__)

Transaction = Callable[[], AbstractAsyncContextManager[AsyncConnection]]
"""Opens a transaction (`engine.begin`)."""


class MemoryWriter:
    """Implements `InvestigationOutcomeSink` and the grading side's memory port."""

    def __init__(
        self,
        engine: AsyncEngine,
        builder: MemoryEntryBuilder,
        clock: Clock,
        *,
        store: MemoryStore | None = None,
        transaction: Transaction | None = None,
    ) -> None:
        self._builder = builder
        self._clock = clock
        self._store: MemoryStore = store or SqlMemoryStore()
        self._transaction: Transaction = transaction or engine.begin

    async def investigation_ended(self, ended: InvestigationEnded) -> None:
        """Write the `INVESTIGATION_OUTCOME` entry; never raises (except on cancellation)."""
        try:
            async with self._transaction() as db:
                await self._store.lock_investigation(db, ended.investigation_id)
                ctx = await self._store.investigation_context(db, ended.investigation_id)
                if ctx is None:
                    _log.warning(
                        "memory outcome skipped: unknown investigation",
                        extra={"investigation_id": str(ended.investigation_id)},
                    )
                    return
                # The pipeline's end state wins over a row read before its commit was visible.
                ctx = _with_end_state(ctx, ended)
                batch = await self._store.open_batch_id(db)
                entry = self._builder.outcome_entry(
                    ctx, batch_id=batch, created_at=self._clock.now()
                )
                await self._store.insert_entry(db, entry)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - memory must not mask the end state
            _log.error(
                "memory outcome entry not written",
                extra={
                    "investigation_id": str(ended.investigation_id),
                    "error": type(exc).__name__,
                },
            )

    async def grade_recorded(
        self, session: AsyncSession, investigation_id: UUID, grade: RedactedGrade
    ) -> None:
        """`GradedMemorySink`: the memory side of a verdict grade, on the grading `session`."""
        if grade.verdict is None:  # a usefulness-only row says nothing about the cause
            return
        await self.record_graded(
            session,
            GradedMemoryInput(
                investigation_id=investigation_id,
                grade_id=grade.id,
                verdict=grade.verdict,
                actual_root_cause=grade.actual_root_cause,
                actual_category=grade.actual_category,
                postmortem_url=grade.postmortem_url,
                postmortem_text=grade.postmortem_text,
            ),
        )

    async def record_graded(self, db: SqlRunner, grade: GradedMemoryInput) -> UUID | None:
        """Insert the `GRADED_INVESTIGATION` entry of a verdict grade in the caller's transaction.

        Returns the new entry's id, or `None` for an unknown investigation. Errors propagate so
        the grading transaction rolls back with the grade.
        """
        await self._store.lock_investigation(db, grade.investigation_id)
        ctx = await self._store.investigation_context(db, grade.investigation_id)
        if ctx is None:
            return None
        live = await self._store.live_entries(db, grade.investigation_id)
        batch = await self._store.open_batch_id(db)
        entry = self._builder.graded_entry(
            ctx, grade, live, batch_id=batch, created_at=self._clock.now()
        )
        await self._store.insert_entry(db, entry)
        return entry.id


def _with_end_state(ctx: InvestigationContext, ended: InvestigationEnded) -> InvestigationContext:
    return replace(
        ctx,
        status=ended.status,
        outcome=ended.outcome or ctx.outcome,
        verification_status=ended.verification_status or ctx.verification_status,
    )
