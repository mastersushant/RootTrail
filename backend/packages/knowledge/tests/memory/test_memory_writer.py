"""T141a: `MemoryWriter` writes incident memory as data-model.md `IncidentMemoryEntry` says.

- every ended investigation (completed, insufficient evidence, partial, halted, failed) gets one
  `INVESTIGATION_OUTCOME` entry: `PENDING`, no root cause, no postmortem, never retrievable;
- a first grade adds a `PENDING` `GRADED_INVESTIGATION` entry in the `OPEN` batch that supersedes
  the outcome entry; a grade change adds a superseding `PENDING` entry and leaves the `ACTIVE` one
  untouched; nothing is ever created `ACTIVE`;
- the grading path never calls a model (`MemoryWriter` has no embedder; the entry has no
  embedding until the worker's memory-embedding task adds it, covered against Postgres in
  `roottrail_app` tests/integration/memory).

The store is an in-memory fake; the SQL store is covered by the integration tests.
"""

import dataclasses
import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any, cast

import pytest
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from roottrail_domain.clock import FixedClock
from roottrail_domain.model import (
    GradeChannel,
    GradeVerdict,
    InvestigationEnded,
    InvestigationStatus,
    MemoryEntryStatus,
    Outcome,
    RootCauseCategory,
    Usefulness,
    VerificationStatus,
)
from roottrail_knowledge.grading.ports import GradedMemorySink, RedactedGrade
from roottrail_knowledge.memory import (
    GradedMemoryInput,
    MemoryEntryBuilder,
    MemoryProvenance,
    MemoryWriter,
    NewMemoryEntry,
    superseded_entry_id,
)
from roottrail_knowledge.memory.memory_entry import (
    AlertRow,
    EvidenceRow,
    HypothesisRow,
    InvestigationContext,
    PreviousEntry,
)
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

NOW = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)
BATCH = uuid.UUID("01938a00-0000-7000-8000-000000000001")
REDACTOR = PipelineRedactor(HmacPseudonymiser(b"k" * 32))


def _url(investigation_id: uuid.UUID) -> str:
    return f"https://roottrail.example/investigations/{investigation_id}"


def _context(investigation_id: uuid.UUID, service_id: uuid.UUID) -> InvestigationContext:
    return InvestigationContext(
        investigation_id=investigation_id,
        service_id=service_id,
        service_key="checkout",
        status=InvestigationStatus.COMPLETED,
        outcome=Outcome.RCA,
        verification_status=VerificationStatus.VERIFIED,
        occurred_at=NOW,
        alerts=[
            AlertRow(
                name="HighErrorRate",
                labels={"namespace": "shop", "severity": "critical", "pod": "checkout-7f9"},
                annotations={"summary": "5xx above 5% on checkout, contact ops@example.com"},
                primary=True,
            ),
            AlertRow(
                name="LatencyP99",
                labels={"namespace": "shop", "severity": "warning"},
                annotations={"summary": "p99 above 2s"},
            ),
        ],
        hypotheses=[
            HypothesisRow(
                rank=1,
                claim="Deploy 4f2a raised the DB pool timeout",
                category=RootCauseCategory.DEPLOY,
                score=Decimal("0.810"),
                verifier_verdict="SUPPORTED",
                cited_labels=("E2", "E10"),
            ),
            HypothesisRow(
                rank=2,
                claim="Database saturation",
                category=RootCauseCategory.CAPACITY,
                score=Decimal("0.400"),
                verifier_verdict="WEAKENED",
            ),
        ],
        evidence=[
            EvidenceRow(label="E10", source_kind="GIT", summary="commit 4f2a: pool timeout 30s"),
            EvidenceRow(label="E2", source_kind="METRICS", summary="error ratio 0.07 since 09:00"),
        ],
    )


class FakeStore:
    """In-memory `MemoryStore`: rows are dicts; only inserts exist, as in the database grants."""

    def __init__(self, ctx: InvestigationContext | None) -> None:
        self.ctx = ctx
        self.rows: list[dict[str, Any]] = []
        self.locks: list[uuid.UUID] = []
        self.fail_insert = False

    async def open_batch_id(self, db: object) -> uuid.UUID:
        return BATCH

    async def lock_investigation(self, db: object, investigation_id: uuid.UUID) -> None:
        self.locks.append(investigation_id)

    async def investigation_context(
        self, db: object, investigation_id: uuid.UUID
    ) -> InvestigationContext | None:
        if self.ctx is None or self.ctx.investigation_id != investigation_id:
            return None
        return self.ctx

    async def live_entries(
        self, db: object, investigation_id: uuid.UUID
    ) -> Sequence[PreviousEntry]:
        return [
            PreviousEntry(
                id=r["id"],
                provenance=r["provenance"],
                status=r["status"],
                postmortem_url=r["postmortem_url"],
                postmortem_text=r["postmortem_text"],
            )
            for r in reversed(self.rows)
            if r["investigation_id"] == investigation_id
            and r["status"] in {MemoryEntryStatus.PENDING, MemoryEntryStatus.ACTIVE}
        ]

    async def insert_entry(self, db: object, entry: NewMemoryEntry) -> None:
        if self.fail_insert:
            raise RuntimeError("database down")
        row = dataclasses.asdict(entry)
        row["embedding"] = None
        self.rows.append(row)

    def promote(self, entry_id: uuid.UUID) -> None:
        """What the promotion decision (T175b) does; used only to set up a test."""
        for row in self.rows:
            if row["id"] == entry_id:
                row["status"] = MemoryEntryStatus.ACTIVE


@asynccontextmanager
async def _no_transaction() -> AsyncIterator[AsyncConnection]:
    yield cast("AsyncConnection", object())


def _writer(store: FakeStore, *, max_chars: int = 8_000) -> MemoryWriter:
    return MemoryWriter(
        cast("AsyncEngine", object()),
        MemoryEntryBuilder(REDACTOR, _url, max_signature_chars=max_chars),
        FixedClock(NOW),
        store=store,
        transaction=_no_transaction,
    )


@pytest.fixture
def ids() -> tuple[uuid.UUID, uuid.UUID]:
    return uuid.uuid4(), uuid.uuid4()


def _ended(
    investigation_id: uuid.UUID,
    service_id: uuid.UUID,
    status: InvestigationStatus,
    outcome: Outcome,
    verification: VerificationStatus | None,
) -> InvestigationEnded:
    return InvestigationEnded(
        investigation_id=investigation_id,
        service_id=service_id,
        status=status,
        outcome=outcome,
        verification_status=verification,
        ended_at=NOW,
    )


@pytest.mark.parametrize(
    ("status", "outcome", "verification"),
    [
        (InvestigationStatus.COMPLETED, Outcome.RCA, VerificationStatus.VERIFIED),
        (InvestigationStatus.COMPLETED, Outcome.INSUFFICIENT_EVIDENCE, None),
        (
            InvestigationStatus.COMPLETED,
            Outcome.PARTIAL_BUDGET,
            VerificationStatus.UNVERIFIED_DEADLINE,
        ),
        (InvestigationStatus.HALTED, Outcome.PARTIAL_BUDGET, None),
        (InvestigationStatus.FAILED, Outcome.FAILED, None),
    ],
)
async def test_every_ended_investigation_gets_one_outcome_entry(
    ids: tuple[uuid.UUID, uuid.UUID],
    status: InvestigationStatus,
    outcome: Outcome,
    verification: VerificationStatus | None,
) -> None:
    investigation_id, service_id = ids
    store = FakeStore(_context(investigation_id, service_id))

    await _writer(store).investigation_ended(
        _ended(investigation_id, service_id, status, outcome, verification)
    )

    assert len(store.rows) == 1
    row = store.rows[0]
    assert row["provenance"] is MemoryProvenance.INVESTIGATION_OUTCOME
    assert row["status"] is MemoryEntryStatus.PENDING
    assert row["promotion_batch_id"] == BATCH
    assert row["investigation_status"] is status
    assert row["outcome"] is outcome
    assert row["verification_status"] == (verification or VerificationStatus.VERIFIED)
    assert row["root_cause"] is None
    assert row["root_cause_category"] is None
    assert row["postmortem_url"] is None
    assert row["postmortem_text"] is None
    assert row["embedding"] is None
    assert row["supersedes_entry_id"] is None
    assert row["source_ref"] == _url(investigation_id)
    assert row["alert_pattern"] == {
        "alert_names": ["HighErrorRate", "LatencyP99"],
        "labels": {"namespace": "shop", "severity": "critical"},
    }
    assert [h["rank"] for h in row["hypotheses"]] == [1, 2]
    assert row["hypotheses"][0]["citedLabels"] == ["E2", "E10"]
    assert row["evidence_summary"].splitlines()[0].startswith("E2 [METRICS]")
    assert store.locks == [investigation_id]


async def test_outcome_entry_texts_are_redacted(ids: tuple[uuid.UUID, uuid.UUID]) -> None:
    investigation_id, service_id = ids
    store = FakeStore(_context(investigation_id, service_id))

    await _writer(store).investigation_ended(
        _ended(investigation_id, service_id, InvestigationStatus.COMPLETED, Outcome.RCA, None)
    )

    row = store.rows[0]
    assert "ops@example.com" not in row["symptoms"]
    assert "ops@example.com" not in row["signature_text"]
    assert "5xx above 5% on checkout" in row["symptoms"]


async def test_outcome_write_failure_is_logged_not_raised(
    ids: tuple[uuid.UUID, uuid.UUID],
) -> None:
    investigation_id, service_id = ids
    store = FakeStore(_context(investigation_id, service_id))
    store.fail_insert = True

    await _writer(store).investigation_ended(
        _ended(investigation_id, service_id, InvestigationStatus.FAILED, Outcome.FAILED, None)
    )

    assert store.rows == []


async def test_unknown_investigation_writes_nothing(ids: tuple[uuid.UUID, uuid.UUID]) -> None:
    investigation_id, service_id = ids
    store = FakeStore(None)
    writer = _writer(store)

    await writer.investigation_ended(
        _ended(investigation_id, service_id, InvestigationStatus.FAILED, Outcome.FAILED, None)
    )
    graded = await writer.record_graded(
        cast("AsyncConnection", object()),
        GradedMemoryInput(
            investigation_id=investigation_id, grade_id=uuid.uuid4(), verdict=GradeVerdict.CORRECT
        ),
    )

    assert graded is None
    assert store.rows == []


async def test_first_grade_supersedes_the_outcome_entry(ids: tuple[uuid.UUID, uuid.UUID]) -> None:
    investigation_id, service_id = ids
    store = FakeStore(_context(investigation_id, service_id))
    writer = _writer(store)
    await writer.investigation_ended(
        _ended(investigation_id, service_id, InvestigationStatus.COMPLETED, Outcome.RCA, None)
    )
    outcome_id = store.rows[0]["id"]

    entry_id = await writer.record_graded(
        cast("AsyncConnection", object()),
        GradedMemoryInput(
            investigation_id=investigation_id,
            grade_id=uuid.uuid4(),
            verdict=GradeVerdict.WRONG,
            actual_root_cause="Expired TLS certificate on the payments gateway",
            actual_category=RootCauseCategory.CONFIG,
            postmortem_url="https://wiki.example/pm/42",
            postmortem_text="Certificate rotation job had been disabled since March.",
        ),
    )

    assert len(store.rows) == 2
    outcome, graded = store.rows
    assert graded["id"] == entry_id
    assert graded["provenance"] is MemoryProvenance.GRADED_INVESTIGATION
    assert graded["status"] is MemoryEntryStatus.PENDING
    assert graded["promotion_batch_id"] == BATCH
    assert graded["supersedes_entry_id"] == outcome_id
    assert graded["grade_verdict"] is GradeVerdict.WRONG
    assert graded["root_cause"] == "Expired TLS certificate on the payments gateway"
    assert graded["root_cause_category"] is RootCauseCategory.CONFIG
    assert graded["postmortem_url"] == "https://wiki.example/pm/42"
    assert graded["postmortem_text"] == "Certificate rotation job had been disabled since March."
    assert graded["embedding"] is None
    assert "root cause: Expired TLS certificate" in graded["signature_text"]
    assert "category: CONFIG" in graded["signature_text"]
    assert graded["signature_text"].endswith(
        "postmortem: Certificate rotation job had been disabled since March."
    )
    # The outcome entry is untouched.
    assert outcome["status"] is MemoryEntryStatus.PENDING
    assert outcome["root_cause"] is None


async def test_grade_change_leaves_the_active_entry_untouched(
    ids: tuple[uuid.UUID, uuid.UUID],
) -> None:
    investigation_id, service_id = ids
    store = FakeStore(_context(investigation_id, service_id))
    writer = _writer(store)
    db = cast("AsyncConnection", object())
    first = await writer.record_graded(
        db,
        GradedMemoryInput(
            investigation_id=investigation_id,
            grade_id=uuid.uuid4(),
            verdict=GradeVerdict.PARTIALLY_CORRECT,
            actual_root_cause="Pool timeout raised by deploy 4f2a",
            actual_category=RootCauseCategory.DEPLOY,
            postmortem_url="https://wiki.example/pm/7",
        ),
    )
    assert first is not None
    store.promote(first)
    active_before = dict(store.rows[0])

    second = await writer.record_graded(
        db,
        GradedMemoryInput(
            investigation_id=investigation_id,
            grade_id=uuid.uuid4(),
            verdict=GradeVerdict.WRONG,
            actual_root_cause="Noisy neighbour on the DB node",
            actual_category=RootCauseCategory.INFRASTRUCTURE,
        ),
    )

    assert store.rows[0] == active_before
    assert store.rows[0]["status"] is MemoryEntryStatus.ACTIVE
    new = store.rows[1]
    assert new["id"] == second
    assert new["status"] is MemoryEntryStatus.PENDING
    assert new["supersedes_entry_id"] == first
    # The latest grade with a postmortem is carried forward.
    assert new["postmortem_url"] == "https://wiki.example/pm/7"


async def test_correct_grade_takes_the_top_hypothesis_as_cause(
    ids: tuple[uuid.UUID, uuid.UUID],
) -> None:
    investigation_id, service_id = ids
    store = FakeStore(_context(investigation_id, service_id))

    await _writer(store).record_graded(
        cast("AsyncConnection", object()),
        GradedMemoryInput(
            investigation_id=investigation_id, grade_id=uuid.uuid4(), verdict=GradeVerdict.CORRECT
        ),
    )

    row = store.rows[0]
    assert row["root_cause"] == "Deploy 4f2a raised the DB pool timeout"
    assert row["root_cause_category"] is RootCauseCategory.DEPLOY
    assert row["supersedes_entry_id"] is None


async def test_signature_is_truncated_to_the_embedding_limit(
    ids: tuple[uuid.UUID, uuid.UUID],
) -> None:
    investigation_id, service_id = ids
    store = FakeStore(_context(investigation_id, service_id))

    await _writer(store, max_chars=300).record_graded(
        cast("AsyncConnection", object()),
        GradedMemoryInput(
            investigation_id=investigation_id,
            grade_id=uuid.uuid4(),
            verdict=GradeVerdict.WRONG,
            actual_root_cause="Expired certificate",
            postmortem_text="x " * 5_000,
        ),
    )

    row = store.rows[0]
    assert len(row["signature_text"]) <= 300
    assert row["signature_text"].startswith("service: checkout\n")
    assert "root cause: Expired certificate" in row["signature_text"]
    assert len(row["postmortem_text"]) == 10_000  # the entry keeps the full postmortem


def test_no_entry_is_ever_created_active(ids: tuple[uuid.UUID, uuid.UUID]) -> None:
    investigation_id, service_id = ids
    entry = MemoryEntryBuilder(REDACTOR, _url).outcome_entry(
        _context(investigation_id, service_id), batch_id=BATCH, created_at=NOW
    )
    for status in (MemoryEntryStatus.ACTIVE, MemoryEntryStatus.SUPERSEDED):
        with pytest.raises(ValueError, match="PENDING"):
            dataclasses.replace(entry, status=status)


def test_outcome_entry_cannot_carry_a_cause(ids: tuple[uuid.UUID, uuid.UUID]) -> None:
    investigation_id, service_id = ids
    entry = MemoryEntryBuilder(REDACTOR, _url).outcome_entry(
        _context(investigation_id, service_id), batch_id=BATCH, created_at=NOW
    )
    with pytest.raises(ValueError, match="no root cause"):
        dataclasses.replace(entry, root_cause="something")


def test_supersede_rule_prefers_the_active_entry() -> None:
    pending_new, active, pending_old = uuid.uuid4(), uuid.uuid4(), uuid.uuid4()
    live = [
        PreviousEntry(
            pending_new, MemoryProvenance.GRADED_INVESTIGATION, MemoryEntryStatus.PENDING
        ),
        PreviousEntry(active, MemoryProvenance.GRADED_INVESTIGATION, MemoryEntryStatus.ACTIVE),
        PreviousEntry(
            pending_old, MemoryProvenance.INVESTIGATION_OUTCOME, MemoryEntryStatus.PENDING
        ),
    ]
    assert superseded_entry_id(live) == active
    assert superseded_entry_id([live[0], live[2]]) == pending_new
    assert superseded_entry_id([]) is None


def test_the_writer_has_no_model_access() -> None:
    """The grading path runs in roottrail-api (plan P15): no embedder can be given to it."""
    import inspect

    from roottrail_knowledge.memory import memory_writer

    params = inspect.signature(MemoryWriter).parameters
    assert not any("embed" in name or "gateway" in name for name in params)
    assert "roottrail_llm" not in inspect.getsource(memory_writer)


def _redacted_grade(investigation_id: uuid.UUID, **values: Any) -> RedactedGrade:
    fields: dict[str, Any] = {
        "id": uuid.uuid4(),
        "investigation_id": investigation_id,
        "service_id": uuid.uuid4(),
        "verdict": GradeVerdict.WRONG,
        "actual_root_cause": "Expired certificate",
        "actual_category": RootCauseCategory.CONFIG,
        "usefulness": None,
        "grader": "alice",
        "channel": GradeChannel.WEB,
        "created_at": NOW,
        "supersedes_id": None,
        "postmortem_url": None,
        "postmortem_text": "Rotation job disabled.",
        **values,
    }
    return RedactedGrade(**fields)


async def test_writer_is_the_grading_sides_memory_sink(ids: tuple[uuid.UUID, uuid.UUID]) -> None:
    investigation_id, service_id = ids
    store = FakeStore(_context(investigation_id, service_id))
    sink: GradedMemorySink = _writer(store)
    session = cast("AsyncSession", object())

    await sink.grade_recorded(session, investigation_id, _redacted_grade(investigation_id))
    await sink.grade_recorded(
        session,
        investigation_id,
        _redacted_grade(
            investigation_id,
            verdict=None,
            actual_root_cause=None,
            actual_category=None,
            postmortem_text=None,
            usefulness=Usefulness.USEFUL,
        ),
    )

    assert len(store.rows) == 1  # the usefulness-only row writes nothing
    row = store.rows[0]
    assert row["provenance"] is MemoryProvenance.GRADED_INVESTIGATION
    assert row["root_cause"] == "Expired certificate"
    assert row["postmortem_text"] == "Rotation job disabled."
