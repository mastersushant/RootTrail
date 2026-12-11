"""Recomputes the trace and audit hash chains to detect tampering, gaps and reordering (R10)."""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime

from sqlalchemy.ext.asyncio import AsyncSession

from roottrail_safety.trace.audit_event_store import AuditEventStore
from roottrail_safety.trace.hash_chain import chain_hash
from roottrail_safety.trace.models import AuditEvent, TraceStep
from roottrail_safety.trace.trace_step_store import TraceStepStore

__all__ = ["ChainProblem", "ChainReport", "ChainVerifier"]


@dataclass(frozen=True, slots=True)
class ChainProblem:
    position: int
    reason: str


@dataclass(frozen=True, slots=True)
class ChainReport:
    checked: int
    problems: tuple[ChainProblem, ...] = field(default=())

    @property
    def ok(self) -> bool:
        return not self.problems


class ChainVerifier:
    @staticmethod
    def verify_steps(steps: Sequence[TraceStep]) -> ChainReport:
        """Steps of one investigation in ``seq`` order: gap-free from 1, linked, untampered."""
        problems: list[ChainProblem] = []
        prev: str | None = None
        investigation: uuid.UUID | None = steps[0].investigation_id if steps else None
        for index, step in enumerate(steps):
            if step.investigation_id != investigation:
                problems.append(ChainProblem(index, "step of another investigation"))
            if step.seq != index + 1:
                problems.append(ChainProblem(index, f"seq {step.seq} where {index + 1} expected"))
            if step.prev_hash != prev:
                problems.append(ChainProblem(index, "prev_hash does not link to the previous step"))
            if chain_hash(step.prev_hash, step.hashed_row()) != step.hash:
                problems.append(ChainProblem(index, "hash mismatch (content altered)"))
            prev = step.hash
        return ChainReport(len(steps), tuple(problems))

    @staticmethod
    def verify_page(
        steps: Sequence[TraceStep], *, after_seq: int, anchor: TraceStep | None
    ) -> ChainReport:
        """One page of an investigation's steps (``seq > after_seq``, in ``seq`` order).

        ``anchor`` is the stored step ``after_seq`` (``None`` when ``after_seq`` is 0 or the step
        is missing). The page verifies only if it continues the chain from the anchor: the anchor
        exists and is untampered, the first step links to its hash, and ``seq`` continues gap-free
        from ``after_seq + 1``; with ``after_seq`` 0 the page must start the chain. So a page never
        verifies on its own while the chain is broken at its start boundary. Problem position -1
        is the anchor.
        """
        problems: list[ChainProblem] = []
        prev: str | None = None
        if after_seq > 0:
            if anchor is None or anchor.seq != after_seq:
                problems.append(ChainProblem(-1, f"step {after_seq} before the page is missing"))
            else:
                if chain_hash(anchor.prev_hash, anchor.hashed_row()) != anchor.hash:
                    problems.append(ChainProblem(-1, "hash mismatch (anchor altered)"))
                prev = anchor.hash
        investigation = anchor.investigation_id if anchor is not None else None
        if investigation is None and steps:
            investigation = steps[0].investigation_id
        for index, step in enumerate(steps):
            if step.investigation_id != investigation:
                problems.append(ChainProblem(index, "step of another investigation"))
            expected = after_seq + index + 1
            if step.seq != expected:
                problems.append(ChainProblem(index, f"seq {step.seq} where {expected} expected"))
            if step.prev_hash != prev:
                problems.append(ChainProblem(index, "prev_hash does not link to the previous step"))
            if chain_hash(step.prev_hash, step.hashed_row()) != step.hash:
                problems.append(ChainProblem(index, "hash mismatch (content altered)"))
            prev = step.hash
        return ChainReport(len(steps), tuple(problems))

    @staticmethod
    def verify_audit(events: Sequence[AuditEvent], *, anchor: str | None = None) -> ChainReport:
        """Events in ``(occurred_at, id)`` order. ``anchor`` is the hash of the last event before
        ``events`` (the ``RETENTION_PURGE`` anchor after old partitions were dropped); ``None``
        means ``events`` starts the chain."""
        problems: list[ChainProblem] = []
        prev = anchor
        last_key: tuple[datetime, uuid.UUID] | None = None
        for index, event in enumerate(events):
            key = (event.occurred_at, event.id)
            if last_key is not None and key <= last_key:
                problems.append(ChainProblem(index, "events out of order"))
            if event.prev_hash != prev:
                problems.append(
                    ChainProblem(index, "prev_hash does not link to the previous event")
                )
            if chain_hash(event.prev_hash, event.hashed_row()) != event.hash:
                problems.append(ChainProblem(index, "hash mismatch (event altered)"))
            prev = event.hash
            last_key = key
        return ChainReport(len(events), tuple(problems))

    async def verify_investigation(
        self, session: AsyncSession, investigation_id: uuid.UUID
    ) -> ChainReport:
        return self.verify_steps(await TraceStepStore.load_chain(session, investigation_id))

    async def verify_audit_since(
        self, session: AsyncSession, since: datetime, *, anchor: str | None = None
    ) -> ChainReport:
        return self.verify_audit(await AuditEventStore.load_chain(session, since), anchor=anchor)
