"""Re-embedding of incident memory after an `embedding_model` change (T173; R8, Principle IV).

A new embedding model is a model-routing change: it is gated by the per-release benchmark, not by
a memory batch (data-model.md `IncidentMemoryEntry`). The job runs only for a release whose
`PILOT` benchmark run has `gate_status` `PASSED` or `WAIVED` (T175d); otherwise it raises
`GateNotPassedError` and embeds nothing.

It re-embeds the `PENDING` and `ACTIVE` entries with a known cause (`GRADED_INVESTIGATION`,
`IMPORTED`) whose `embedding_model` differs from the configured one and that already carry an
embedding (entries still without one belong to the memory-embedding task and the promotion run),
in batches through the guarded `EmbeddingGateway`, and updates `embedding`, `embedding_model`
and `updated_at` in place. Guards before any text leaves the process, as in the memory-embedding
task: a global kill switch stops the job (`ReembedStoppedError`), an entry of a service under a
switch is skipped, and an entry whose signature still holds a redaction finding is never sent.
"""

import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final, Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_domain.clock import Clock
from roottrail_knowledge.memory.bounded_embedding import bounded_embed
from roottrail_llm.messages import EmbeddingReply

__all__ = [
    "GateNotPassedError",
    "ReembedCandidate",
    "ReembedJob",
    "ReembedResult",
    "ReembedStoppedError",
    "SqlReembedStore",
]

DEFAULT_BATCH_SIZE: Final = 16
_log: Final = logging.getLogger(__name__)


class GateNotPassedError(Exception):
    """The release has no `PASSED` or `WAIVED` pilot-suite gate (T175d)."""


class ReembedStoppedError(Exception):
    """A global kill switch stopped the job."""


@dataclass(frozen=True, slots=True)
class ReembedCandidate:
    id: uuid.UUID
    service_id: uuid.UUID
    signature_text: str


@dataclass(frozen=True, slots=True)
class ReembedResult:
    reembedded: int
    skipped: int


class ReembedStore(Protocol):
    async def release_gate_passed(self, release: str) -> bool: ...

    async def candidates_for(
        self, model: str, after: uuid.UUID | None, limit: int
    ) -> Sequence[ReembedCandidate]:
        """Entries to re-embed for `model`, ordered by id, after `after` (keyset paging)."""
        ...

    async def set_embedding(
        self, entry_id: uuid.UUID, vector: Sequence[float], model: str, now: datetime
    ) -> bool: ...


class Embedder(Protocol):
    async def embed(
        self, texts: Sequence[str], *, timeout_s: float | None = None
    ) -> EmbeddingReply: ...


class KillSwitchView(Protocol):
    def is_blocked(self, service_id: uuid.UUID | None = None) -> bool: ...


class RedactionScanner(Protocol):
    def find(self, text: str) -> Sequence[object]: ...


_GATE: Final = text(
    "SELECT EXISTS (SELECT 1 FROM roottrail.benchmark_run WHERE suite = 'PILOT' "
    "AND release_version = :release AND gate_status IN ('PASSED', 'WAIVED'))"
)
_CANDIDATES: Final = text(
    "SELECT id, service_id, signature_text FROM roottrail.incident_memory_entry "
    "WHERE status IN ('PENDING', 'ACTIVE') "
    "AND provenance IN ('GRADED_INVESTIGATION', 'IMPORTED') "
    "AND embedding IS NOT NULL AND embedding_model IS DISTINCT FROM :model "
    "AND signature_text IS NOT NULL AND (CAST(:after AS uuid) IS NULL OR id > :after) "
    "ORDER BY id LIMIT :limit"
)
_SET: Final = text(
    "UPDATE roottrail.incident_memory_entry SET embedding = CAST(:embedding AS vector), "
    "embedding_model = :model, updated_at = :now "
    "WHERE id = :id AND status IN ('PENDING', 'ACTIVE') "
    "AND embedding_model IS DISTINCT FROM :model"
)


class SqlReembedStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def release_gate_passed(self, release: str) -> bool:
        async with self._engine.connect() as db:
            return bool((await db.execute(_GATE, {"release": release})).scalar_one())

    async def candidates_for(
        self, model: str, after: uuid.UUID | None, limit: int
    ) -> Sequence[ReembedCandidate]:
        async with self._engine.connect() as db:
            rows = await db.execute(_CANDIDATES, {"model": model, "after": after, "limit": limit})
            return [ReembedCandidate(r.id, r.service_id, str(r.signature_text)) for r in rows]

    async def set_embedding(
        self, entry_id: uuid.UUID, vector: Sequence[float], model: str, now: datetime
    ) -> bool:
        literal = "[" + ",".join(repr(float(x)) for x in vector) + "]"
        async with self._engine.begin() as db:
            result = await db.execute(
                _SET, {"id": entry_id, "embedding": literal, "model": model, "now": now}
            )
        return bool(getattr(result, "rowcount", 0))


class ReembedJob:
    def __init__(
        self,
        store: ReembedStore,
        embedder: Embedder,
        clock: Clock,
        *,
        model_name: str,
        kill_switch: KillSwitchView,
        scanner: RedactionScanner,
        batch_size: int = DEFAULT_BATCH_SIZE,
    ) -> None:
        self._store = store
        self._embedder = embedder
        self._clock = clock
        self._model = model_name
        self._kill_switch = kill_switch
        self._scanner = scanner
        self._batch_size = batch_size

    async def run(self, release: str) -> ReembedResult:
        if not await self._store.release_gate_passed(release):
            raise GateNotPassedError(release)
        done = skipped = 0
        after: uuid.UUID | None = None
        while True:
            if self._kill_switch.is_blocked():
                raise ReembedStoppedError
            batch = await self._store.candidates_for(self._model, after, self._batch_size)
            if not batch:
                break
            after = batch[-1].id
            sendable: list[ReembedCandidate] = []
            for entry in batch:
                if self._kill_switch.is_blocked(entry.service_id):
                    skipped += 1
                elif self._scanner.find(entry.signature_text):
                    _log.error(
                        "memory entry not re-embedded: unredacted content in its signature",
                        extra={"memory_entry_id": str(entry.id)},
                    )
                    skipped += 1
                else:
                    sendable.append(entry)
            if sendable:
                done += await self._embed(sendable)
        return ReembedResult(reembedded=done, skipped=skipped)

    async def _embed(self, entries: Sequence[ReembedCandidate]) -> int:
        reply = await bounded_embed(self._embedder, [e.signature_text for e in entries])
        if len(reply.vectors) != len(entries):
            msg = f"{len(reply.vectors)} vectors for {len(entries)} texts"
            raise ValueError(msg)
        now = self._clock.now()
        stored = 0
        for entry, vector in zip(entries, reply.vectors, strict=True):
            if await self._store.set_embedding(entry.id, vector, reply.model_name, now):
                stored += 1
        return stored
