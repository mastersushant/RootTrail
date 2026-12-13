"""A time-bounded embedding call for the background embedders (T141, T175b, T172, re-embed).

`EmbeddingGateway.embed` applies the profile's `timeout_seconds` to the HTTP request, but a
transport that never answers (a stalled connection, a mock in tests) can still hold the awaiting
task. The memory-embedding task, the import runner and the re-embed job therefore pass
`timeout_s` and also bound the await itself, so a scheduled tick always ends and the worker can
shut down. A timeout raises `TimeoutError`; the caller leaves the entries unembedded for later.
"""

import asyncio
from collections.abc import Sequence
from typing import Final, Protocol

from roottrail_llm.messages import EmbeddingReply

__all__ = ["EMBED_TIMEOUT_S", "TimedEmbedder", "bounded_embed"]

EMBED_TIMEOUT_S: Final = 20.0
"""Upper bound of one background embedding call (a batch of at most a few dozen short texts)."""
_GRACE_S: Final = 1.0


class TimedEmbedder(Protocol):
    async def embed(
        self, texts: Sequence[str], *, timeout_s: float | None = None
    ) -> EmbeddingReply: ...


async def bounded_embed(
    embedder: TimedEmbedder, texts: Sequence[str], timeout_s: float = EMBED_TIMEOUT_S
) -> EmbeddingReply:
    """`embedder.embed(texts)` within `timeout_s` (plus a short grace); `TimeoutError` after."""
    async with asyncio.timeout(timeout_s + _GRACE_S):
        return await embedder.embed(texts, timeout_s=timeout_s)
