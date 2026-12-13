"""T173: re-embedding after an `embedding_model` change runs only behind a passed release gate.

- no `PILOT` benchmark run of the release with `gate_status` `PASSED` or `WAIVED` -> nothing is
  embedded (`GateNotPassed`);
- with one, entries whose `embedding_model` differs are re-embedded in batches through the
  embedder; entries of a service under a kill switch are left alone, and a global switch stops
  the job; an entry whose signature still holds a finding is never sent.

The store is an in-memory fake; the SQL is covered by the integration test of the import.
"""

import uuid
from collections.abc import Sequence
from datetime import UTC, datetime

import pytest

from roottrail_domain.clock import FixedClock
from roottrail_knowledge.memory.reembed_job import (
    GateNotPassedError,
    ReembedCandidate,
    ReembedJob,
    ReembedStoppedError,
)
from roottrail_llm.messages import EmbeddingReply, TokenUsage
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

NOW = datetime(2026, 12, 13, 9, 0, tzinfo=UTC)
SVC_A = uuid.uuid4()
SVC_B = uuid.uuid4()


class FakeStore:
    def __init__(self, *, gate: bool, candidates: list[ReembedCandidate]) -> None:
        self.gate = gate
        self.candidates = candidates
        self.updated: dict[uuid.UUID, str] = {}

    async def release_gate_passed(self, release: str) -> bool:
        return self.gate and release == "1.2.0"

    async def candidates_for(
        self, model: str, after: uuid.UUID | None, limit: int
    ) -> Sequence[ReembedCandidate]:
        rest = [
            c
            for c in sorted(self.candidates, key=lambda c: c.id)
            if (after is None or c.id > after) and self.updated.get(c.id) != model
        ]
        return rest[:limit]

    async def set_embedding(
        self, entry_id: uuid.UUID, vector: Sequence[float], model: str, now: datetime
    ) -> bool:
        self.updated[entry_id] = model
        return True


class FakeEmbedder:
    def __init__(self) -> None:
        self.calls: list[list[str]] = []

    async def embed(
        self, texts: Sequence[str], *, timeout_s: float | None = None
    ) -> EmbeddingReply:
        self.calls.append(list(texts))
        return EmbeddingReply(
            vectors=tuple((0.1,) * 4 for _ in texts),
            usage=TokenUsage(input_tokens=1),
            profile="embedder",
            model_name="bge-m3-v2",
            latency_s=0.0,
        )


class Switch:
    def __init__(self, blocked: set[uuid.UUID | None]) -> None:
        self.blocked = blocked

    def is_blocked(self, service_id: uuid.UUID | None = None) -> bool:
        return None in self.blocked or service_id in self.blocked


def candidate(
    service: uuid.UUID, text: str = "service: demo\nroot cause: bad deploy"
) -> ReembedCandidate:
    return ReembedCandidate(id=uuid.uuid4(), service_id=service, signature_text=text)


def job(store: FakeStore, embedder: FakeEmbedder, switch: Switch) -> ReembedJob:
    return ReembedJob(
        store,
        embedder,
        FixedClock(NOW),
        model_name="bge-m3-v2",
        kill_switch=switch,
        scanner=PipelineRedactor(HmacPseudonymiser(b"k" * 32)),
        batch_size=2,
    )


async def test_refuses_without_a_passed_or_waived_gate() -> None:
    store = FakeStore(gate=False, candidates=[candidate(SVC_A)])
    embedder = FakeEmbedder()
    with pytest.raises(GateNotPassedError):
        await job(store, embedder, Switch(set())).run("1.2.0")
    assert embedder.calls == []
    with pytest.raises(GateNotPassedError):
        await job(FakeStore(gate=True, candidates=[]), embedder, Switch(set())).run("9.9.9")


async def test_reembeds_in_batches_and_skips_blocked_services_and_findings() -> None:
    leaky = candidate(SVC_A, "root cause: key AKIA" + "IOSFODNN7" + "CANARYQ")
    entries = [candidate(SVC_A), candidate(SVC_A), candidate(SVC_A), candidate(SVC_B), leaky]
    store = FakeStore(gate=True, candidates=entries)
    embedder = FakeEmbedder()
    result = await job(store, embedder, Switch({SVC_B})).run("1.2.0")
    assert result.reembedded == 3
    assert result.skipped == 2
    assert set(store.updated) == {e.id for e in entries[:3]}
    assert all(len(call) <= 2 for call in embedder.calls)
    assert all("AKIA" not in text for call in embedder.calls for text in call)


async def test_a_global_kill_switch_stops_the_job() -> None:
    store = FakeStore(gate=True, candidates=[candidate(SVC_A)])
    embedder = FakeEmbedder()
    with pytest.raises(ReembedStoppedError):
        await job(store, embedder, Switch({None})).run("1.2.0")
    assert embedder.calls == []
