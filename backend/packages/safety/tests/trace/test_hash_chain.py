"""Hash chain (R10): links, gap-free seq, tamper detection, canonical JSON stability."""

import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from itertools import pairwise

import pytest

from roottrail_domain.model import TracePhase, TraceStepType
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import (
    GENESIS_HASH,
    AuditEvents,
    ChainVerifier,
    ExternalCallAudit,
    InMemoryTraceWriter,
    LoginAudit,
    TraceStep,
    TraceStepDraft,
    canonical_json,
    chain_hash,
)
from roottrail_safety.trace.chain_building import build_trace_step

INV = uuid.UUID("0193f0a0-0000-7000-8000-0000000000bb")
SCRUBBER = PipelineRedactor(HmacPseudonymiser(b"t" * 32))


def _clock() -> Callable[[], datetime]:
    start = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
    moments = iter(start + timedelta(seconds=i) for i in range(10_000))
    return lambda: next(moments)


def _draft(n: int) -> TraceStepDraft:
    return TraceStepDraft(
        investigation_id=INV,
        phase=TracePhase.GATHER,
        type=TraceStepType.NOTE,
        actor="system",
        content={"n": n, "ratio": 0.25, "nested": {"b": [1, 2], "a": "x"}},
        cost_units=Decimal("0.5"),
    )


async def _chain(count: int) -> InMemoryTraceWriter:
    writer = InMemoryTraceWriter(SCRUBBER, now=_clock())
    for n in range(count):
        await writer.step(_draft(n))
    return writer


async def test_steps_are_gap_free_and_linked() -> None:
    steps = (await _chain(5)).steps(INV)
    assert [s.seq for s in steps] == [1, 2, 3, 4, 5]
    assert steps[0].prev_hash is None
    assert all(b.prev_hash == a.hash for a, b in pairwise(steps))
    assert ChainVerifier.verify_steps(steps).ok


async def test_first_hash_uses_genesis() -> None:
    first = (await _chain(1)).steps(INV)[0]
    assert first.hash == chain_hash(None, first.hashed_row())
    assert first.hash == chain_hash(GENESIS_HASH, first.hashed_row())


@pytest.mark.parametrize(
    "tamper",
    list[Callable[[TraceStep], TraceStep]](
        [
            lambda s: s.model_copy(update={"content": {**s.content, "n": 99}}),
            lambda s: s.model_copy(update={"actor": "attacker"}),
            lambda s: s.model_copy(update={"tokens_in": 1}),
            lambda s: s.model_copy(update={"created_at": s.created_at + timedelta(seconds=1)}),
        ]
    ),
    ids=["content", "actor", "tokens", "timestamp"],
)
async def test_tampering_is_detected(tamper: Callable[[TraceStep], TraceStep]) -> None:
    steps = (await _chain(4)).steps(INV)
    steps[2] = tamper(steps[2])
    report = ChainVerifier.verify_steps(steps)
    assert not report.ok
    assert report.problems[0].position == 2


async def test_deletion_and_reordering_are_detected() -> None:
    steps = (await _chain(4)).steps(INV)
    assert not ChainVerifier.verify_steps([*steps[:1], *steps[2:]]).ok
    assert not ChainVerifier.verify_steps([steps[1], steps[0], *steps[2:]]).ok


async def test_pages_verify_against_their_anchor() -> None:
    steps = (await _chain(6)).steps(INV)
    assert ChainVerifier.verify_page(steps[:3], after_seq=0, anchor=None).ok
    assert ChainVerifier.verify_page(steps[3:], after_seq=3, anchor=steps[2]).ok
    assert ChainVerifier.verify_page([], after_seq=6, anchor=steps[5]).ok
    # The anchor is gone: the page cannot verify on its own.
    assert not ChainVerifier.verify_page(steps[3:], after_seq=3, anchor=None).ok
    # The anchor was altered (its hash no longer matches its content).
    altered = steps[2].model_copy(update={"actor": "attacker"})
    assert not ChainVerifier.verify_page(steps[3:], after_seq=3, anchor=altered).ok
    # The first page no longer starts the chain; a later page skips a step.
    assert not ChainVerifier.verify_page(steps[1:3], after_seq=0, anchor=None).ok
    assert not ChainVerifier.verify_page(steps[4:], after_seq=3, anchor=steps[2]).ok


async def test_audit_chain_is_linked_ordered_and_tamper_evident() -> None:
    writer = InMemoryTraceWriter(SCRUBBER, now=lambda: datetime(2026, 12, 10, tzinfo=UTC))
    for _ in range(3):
        await writer.audit(
            AuditEvents.external_call(ExternalCallAudit(connector="prometheus", operation="q"))
        )
    await writer.audit(AuditEvents.login("alice", None, LoginAudit()))
    events = writer.audit_events
    # The same wall-clock value still yields strictly increasing timestamps.
    assert all(a.occurred_at < b.occurred_at for a, b in pairwise(events))
    assert ChainVerifier.verify_audit(events).ok
    altered = [*events]
    altered[1] = altered[1].model_copy(update={"actor": "someone-else"})
    assert not ChainVerifier.verify_audit(altered).ok
    # After a retention purge the anchor (hash of the last dropped event) starts the check.
    assert ChainVerifier.verify_audit(events[2:], anchor=events[1].hash).ok
    assert not ChainVerifier.verify_audit(events[2:]).ok


def test_canonical_json_is_stable_and_jsonb_safe() -> None:
    a = canonical_json({"b": 1, "a": [Decimal("1.500"), 0.1, "x\x00y"], "c": None})
    b = canonical_json({"c": None, "a": [Decimal("1.5"), 0.1, "x�y"], "b": 1})
    assert a == b
    assert a == '{"a":["1.5","0.1","x�y"],"b":1,"c":null}'
    with pytest.raises(ValueError, match="non-finite"):
        canonical_json({"x": float("nan")})
    with pytest.raises(ValueError, match="naive"):
        canonical_json({"x": datetime(2026, 1, 1)})  # noqa: DTZ001


def test_large_content_is_truncated_with_full_hash() -> None:
    draft = TraceStepDraft(
        investigation_id=INV,
        phase=TracePhase.GATHER,
        type=TraceStepType.NOTE,
        actor="system",
        content={"blob": "x" * 5000},
    )
    step = build_trace_step(
        draft,
        last_seq=0,
        last_hash=None,
        created_at=datetime(2026, 12, 10, tzinfo=UTC),
        scrubber=SCRUBBER,
        max_content_bytes=1000,
    )
    assert step.content_truncated
    assert step.content_sha256 is not None
    assert len(canonical_json(step.content)) < 5000
    assert ChainVerifier.verify_steps([step]).ok


async def test_step_content_is_redacted_before_hashing() -> None:
    writer = InMemoryTraceWriter(SCRUBBER, now=_clock())
    step = await writer.step(
        TraceStepDraft(
            investigation_id=INV,
            phase=TracePhase.PLAN,
            type=TraceStepType.NOTE,
            actor="system",
            content={"note": "user bob@example.com password=Sw0rdfishSw0rd"},
        )
    )
    assert "bob@example.com" not in canonical_json(step.content)
    assert "Sw0rdfish" not in canonical_json(step.content)
