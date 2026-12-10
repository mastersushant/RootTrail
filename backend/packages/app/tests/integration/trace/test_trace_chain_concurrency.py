"""T034a: concurrent appends to one investigation's trace (and to the global audit chain) from
separate connections stay gap-free, duplicate-free and hash-chained; a rolled-back append leaves no
gap (R10, R16) (needs Docker)."""

import asyncio
import uuid
from datetime import UTC, datetime

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker, create_async_engine

from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_domain.model import TracePhase, TraceStepType
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import (
    AuditEvents,
    AuditEventStore,
    ChainVerifier,
    ExternalCallAudit,
    SessionTraceWriter,
    TraceStepDraft,
    TraceStepStore,
)

pytestmark = pytest.mark.integration

WRITERS = 16
STEPS_PER_WRITER = 5


class _RollbackError(Exception):
    pass


def _seed(postgres: RoottrailPostgres) -> uuid.UUID:
    service_id = uuid.uuid4()
    investigation_id = uuid.uuid4()
    now = datetime.now(UTC)
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
            "budget_max_tokens, budget_max_tool_calls) VALUES (%s, %s, 'Trace', 'chan', 30000, 40)",
            (service_id, f"trace-{service_id.hex[:8]}"),
        )
        conn.execute(
            "INSERT INTO roottrail.investigation (id, service_id, status, severity_rank, "
            "group_opened_at, first_alert_at) VALUES (%s, %s, 'QUEUED', 1, %s, %s)",
            (investigation_id, service_id, now, now),
        )
    return investigation_id


def _draft(investigation_id: uuid.UUID, writer: int, n: int) -> TraceStepDraft:
    return TraceStepDraft(
        investigation_id=investigation_id,
        phase=TracePhase.GATHER,
        type=TraceStepType.NOTE,
        actor=f"writer-{writer}",
        content={"writer": writer, "n": n, "note": "contact ops@example.com"},
    )


async def test_concurrent_appends_stay_gap_free_and_chained(postgres: RoottrailPostgres) -> None:
    investigation_id = _seed(postgres)
    scrubber = PipelineRedactor(HmacPseudonymiser(b"t" * 32))
    steps = TraceStepStore(scrubber)
    audits = AuditEventStore(scrubber)
    engine = create_async_engine(postgres.url(DbRole.APP), pool_size=WRITERS, max_overflow=0)
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    writer = SessionTraceWriter(sessions, steps, audits)
    try:
        async with sessions() as session:
            since = (await session.execute(text("SELECT clock_timestamp()"))).scalar_one()
            anchor_row = (
                await session.execute(
                    text(
                        "SELECT hash FROM roottrail.audit_event "
                        "ORDER BY occurred_at DESC, id DESC LIMIT 1"
                    )
                )
            ).first()
        anchor = str(anchor_row[0]) if anchor_row is not None else None
        start = asyncio.Event()

        async def run(index: int) -> None:
            await start.wait()
            for n in range(STEPS_PER_WRITER):
                await writer.step(_draft(investigation_id, index, n))
                await writer.audit(
                    AuditEvents.external_call(
                        ExternalCallAudit(connector="fixture", operation=f"q{index}.{n}"),
                        investigation_id=investigation_id,
                    )
                )

        tasks = [asyncio.create_task(run(i)) for i in range(WRITERS)]
        start.set()
        await asyncio.gather(*tasks)

        # A rolled-back append leaves no gap: the next append takes the next seq.
        async def append_then_roll_back() -> None:
            async with sessions() as session, session.begin():
                await steps.append(session, _draft(investigation_id, 99, 0))
                raise _RollbackError

        with pytest.raises(_RollbackError):
            await append_then_roll_back()
        last = await writer.step(_draft(investigation_id, 100, 0))
        total = WRITERS * STEPS_PER_WRITER + 1
        assert last.seq == total

        async with sessions() as session:
            chain = await TraceStepStore.load_chain(session, investigation_id)
            assert [s.seq for s in chain] == list(range(1, total + 1))
            assert len({s.hash for s in chain}) == total
            assert all("ops@example.com" not in str(s.content) for s in chain)
            report = await ChainVerifier().verify_investigation(session, investigation_id)
            assert report.ok, report.problems

            events = await AuditEventStore.load_chain(session, since)
            mine = [e for e in events if e.investigation_id == investigation_id]
            assert len(mine) == WRITERS * STEPS_PER_WRITER
            assert len({e.id for e in events}) == len(events)
            audit_report = await ChainVerifier().verify_audit_since(session, since, anchor=anchor)
            assert audit_report.ok, audit_report.problems
    finally:
        await engine.dispose()


async def test_tampering_is_detected(postgres: RoottrailPostgres) -> None:
    """The verifier flags an altered row (the append-only trigger forbids altering it in place,
    so a modified copy of the loaded chain stands in for a tampered table)."""
    investigation_id = _seed(postgres)
    scrubber = PipelineRedactor(HmacPseudonymiser(b"t" * 32))
    engine = create_async_engine(postgres.url(DbRole.APP))
    sessions: async_sessionmaker[AsyncSession] = async_sessionmaker(engine)
    writer = SessionTraceWriter(sessions, TraceStepStore(scrubber), AuditEventStore(scrubber))
    try:
        for n in range(3):
            await writer.step(_draft(investigation_id, 0, n))
        async with sessions() as session:
            chain = await TraceStepStore.load_chain(session, investigation_id)
        assert ChainVerifier.verify_steps(chain).ok
        altered = [*chain]
        altered[1] = chain[1].model_copy(update={"actor": "someone-else"})
        assert not ChainVerifier.verify_steps(altered).ok
    finally:
        await engine.dispose()
