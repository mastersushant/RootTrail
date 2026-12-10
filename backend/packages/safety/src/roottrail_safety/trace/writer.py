"""``TraceWriter``: what decorators and guards use to record steps and audit events.

``SessionTraceWriter`` runs each append in its own transaction (for connector decorators and
guards that are not part of a larger unit of work); ``InMemoryTraceWriter`` keeps chained records in
memory (unit tests, eval dry runs) using the same chain construction as the Postgres stores.
"""

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Protocol

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from roottrail_connectors.spi import Capability
from roottrail_domain.model import TraceStepType
from roottrail_safety.trace.audit_event_store import AuditEventStore
from roottrail_safety.trace.chain_building import (
    build_audit_event,
    build_trace_step,
    next_occurred_at,
)
from roottrail_safety.trace.context import current_phase
from roottrail_safety.trace.models import (
    AuditEvent,
    AuditEventDraft,
    ContentScrubber,
    TraceStep,
    TraceStepDraft,
)
from roottrail_safety.trace.trace_step_store import TraceStepStore

__all__ = [
    "InMemoryTraceWriter",
    "SessionTraceWriter",
    "TraceRedactionFailureSink",
    "TraceWriter",
]


class TraceWriter(Protocol):
    async def step(self, draft: TraceStepDraft) -> TraceStep: ...

    async def audit(self, draft: AuditEventDraft) -> AuditEvent: ...


class SessionTraceWriter:
    """One transaction per append on a session from ``sessions`` (role ``roottrail_app``)."""

    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        steps: TraceStepStore,
        audits: AuditEventStore,
    ) -> None:
        self._sessions = sessions
        self._steps = steps
        self._audits = audits

    async def step(self, draft: TraceStepDraft) -> TraceStep:
        async with self._sessions() as session, session.begin():
            return await self._steps.append(session, draft)

    async def audit(self, draft: AuditEventDraft) -> AuditEvent:
        async with self._sessions() as session, session.begin():
            return await self._audits.append(session, draft)


def _utc_now() -> datetime:
    return datetime.now(UTC)


class InMemoryTraceWriter:
    """Chained, append-only records in memory; same construction rules as the stores."""

    def __init__(
        self, scrubber: ContentScrubber, *, now: Callable[[], datetime] = _utc_now
    ) -> None:
        self._scrubber = scrubber
        self._now = now
        self._lock = asyncio.Lock()
        self._steps: dict[uuid.UUID, list[TraceStep]] = {}
        self._audit: list[AuditEvent] = []

    async def step(self, draft: TraceStepDraft) -> TraceStep:
        async with self._lock:
            chain = self._steps.setdefault(draft.investigation_id, [])
            last = chain[-1] if chain else None
            step = build_trace_step(
                draft,
                last_seq=last.seq if last else 0,
                last_hash=last.hash if last else None,
                created_at=self._now(),
                scrubber=self._scrubber,
            )
            chain.append(step)
            return step

    async def audit(self, draft: AuditEventDraft) -> AuditEvent:
        async with self._lock:
            last = self._audit[-1] if self._audit else None
            event = build_audit_event(
                draft,
                last_hash=last.hash if last else None,
                occurred_at=next_occurred_at(self._now(), last.occurred_at if last else None),
                scrubber=self._scrubber,
            )
            self._audit.append(event)
            return event

    def steps(self, investigation_id: uuid.UUID) -> list[TraceStep]:
        return list(self._steps.get(investigation_id, ()))

    @property
    def audit_events(self) -> list[AuditEvent]:
        return list(self._audit)


class TraceRedactionFailureSink:
    """Implements ``roottrail_safety.redaction.RedactionFailureSink``: an ``ERROR`` step that
    names the capability and the failure reason only (no content)."""

    def __init__(self, writer: TraceWriter, *, actor: str = "redaction") -> None:
        self._writer = writer
        self._actor = actor

    async def redaction_failed(
        self, investigation_id: uuid.UUID, capability: Capability, reason: str
    ) -> None:
        await self._writer.step(
            TraceStepDraft(
                investigation_id=investigation_id,
                phase=current_phase(),
                type=TraceStepType.ERROR,
                actor=self._actor,
                content={
                    "event": "REDACTION_FAILED",
                    "capability": capability.value,
                    "reason": reason[:100],
                    "detail": "redaction failed; content withheld",
                },
            )
        )
