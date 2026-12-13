"""Memory-embedding task of `roottrail-worker` (T141, FR-042, plan P15).

Graded entries are written by the grading transaction in `roottrail-api`, which has no model
access, so they arrive without an embedding. This task embeds `PENDING` `GRADED_INVESTIGATION`
entries whose embedding is null through the `EmbeddingGateway` (the `embedding` role's profile,
endpoints checked against the allowed CIDRs) and stores the vector with `embedding_model`.

It is scheduled every `MEMORY_EMBEDDING_INTERVAL` (30 s) and woken at once by
`NOTIFY roottrail_memory_entry` (sent by each insert). Guards before any text leaves the process:
the kill switch (an entry of a blocked service is left for later) and a redaction re-scan of the
signature text (an entry with a finding is never sent and is logged). A tick never raises: the
scheduler stops the worker on an exception, and the next tick tries again. The promotion run
(T175b) embeds anything of its batch still left without an embedding.
"""

import asyncio
import logging
import uuid
from collections.abc import Sequence
from datetime import timedelta
from typing import Final, Protocol

from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_domain.clock import Clock
from roottrail_knowledge.memory.bounded_embedding import bounded_embed
from roottrail_knowledge.memory.memory_entry import PendingEmbedding
from roottrail_knowledge.memory.memory_store import SqlMemoryStore
from roottrail_llm.messages import EmbeddingReply

__all__ = ["MEMORY_EMBEDDING_INTERVAL", "MemoryEmbeddingTask"]

MEMORY_EMBEDDING_INTERVAL: Final = timedelta(seconds=30)
DEFAULT_BATCH_SIZE: Final = 16
DEFAULT_MAX_BATCHES_PER_TICK: Final = 8

_log: Final = logging.getLogger(__name__)


class Embedder(Protocol):
    """The `EmbeddingGateway` surface the task uses."""

    async def embed(
        self, texts: Sequence[str], *, timeout_s: float | None = None
    ) -> EmbeddingReply: ...


class KillSwitchView(Protocol):
    def is_blocked(self, service_id: uuid.UUID | None = None) -> bool: ...


class RedactionScanner(Protocol):
    def find(self, text: str) -> Sequence[object]: ...


class MemoryEmbeddingTask:
    """Embeds graded memory entries that still lack an embedding."""

    def __init__(
        self,
        engine: AsyncEngine,
        embedder: Embedder,
        clock: Clock,
        *,
        kill_switch: KillSwitchView,
        scanner: RedactionScanner,
        store: SqlMemoryStore | None = None,
        batch_size: int = DEFAULT_BATCH_SIZE,
        max_batches_per_tick: int = DEFAULT_MAX_BATCHES_PER_TICK,
    ) -> None:
        self._engine = engine
        self._embedder = embedder
        self._clock = clock
        self._kill_switch = kill_switch
        self._scanner = scanner
        self._store = store or SqlMemoryStore()
        self._batch_size = batch_size
        self._max_batches = max_batches_per_tick
        self.wake = asyncio.Event()
        """Set by the `roottrail_memory_entry` notification handler; the scheduler waits on it."""

    async def tick(self) -> None:
        """Scheduler entry point: embed what is pending; never raises (except cancellation)."""
        try:
            await self.run_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the next tick tries again
            _log.warning("memory embedding tick failed", extra={"error": type(exc).__name__})

    async def run_once(self) -> int:
        """Embed up to `max_batches_per_tick` batches; returns the number of entries embedded."""
        embedded = 0
        skipped: set[uuid.UUID] = set()
        for _ in range(self._max_batches):
            # Skipped entries stay unembedded and come back first: fetch past them.
            limit = self._batch_size + len(skipped)
            async with self._engine.connect() as db:
                pending = await self._store.unembedded(db, limit)
            todo = [e for e in pending if e.id not in skipped]
            if not todo:
                break
            sendable = self._guarded(todo, skipped)
            if sendable:
                try:
                    embedded += await self._embed(sendable)
                except TimeoutError:
                    # The entries stay unembedded; the next tick (or the promotion run) retries.
                    _log.warning("memory embedding timed out", extra={"entries": len(sendable)})
                    break
            if len(pending) < limit:
                break
        return embedded

    def _guarded(
        self, entries: Sequence[PendingEmbedding], skipped: set[uuid.UUID]
    ) -> list[PendingEmbedding]:
        sendable: list[PendingEmbedding] = []
        for entry in entries:
            if self._kill_switch.is_blocked(entry.service_id):
                skipped.add(entry.id)
            elif self._scanner.find(entry.signature_text):
                _log.error(
                    "memory entry not embedded: unredacted content in its signature",
                    extra={"memory_entry_id": str(entry.id)},
                )
                skipped.add(entry.id)
            else:
                sendable.append(entry)
        return sendable

    async def _embed(self, entries: Sequence[PendingEmbedding]) -> int:
        reply = await bounded_embed(self._embedder, [e.signature_text for e in entries])
        if len(reply.vectors) != len(entries):
            msg = f"{len(reply.vectors)} vectors for {len(entries)} texts"
            raise ValueError(msg)
        now = self._clock.now()
        stored = 0
        async with self._engine.begin() as db:
            for entry, vector in zip(entries, reply.vectors, strict=True):
                if await self._store.set_embedding(db, entry.id, vector, reply.model_name, now):
                    stored += 1
        return stored
