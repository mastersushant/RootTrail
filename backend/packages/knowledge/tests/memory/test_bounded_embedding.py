"""`bounded_embed`: background embedding calls always end (worker shutdown, T141/T175b)."""

import asyncio
import time
from collections.abc import Sequence

import pytest

from roottrail_knowledge.memory.bounded_embedding import bounded_embed
from roottrail_llm.messages import EmbeddingReply, TokenUsage


class HangingEmbedder:
    """An endpoint that never answers and ignores `timeout_s` (like a stalled transport)."""

    def __init__(self) -> None:
        self.timeouts: list[float | None] = []

    async def embed(
        self, texts: Sequence[str], *, timeout_s: float | None = None
    ) -> EmbeddingReply:
        del texts
        self.timeouts.append(timeout_s)
        await asyncio.Event().wait()
        raise AssertionError  # pragma: no cover


class QuickEmbedder:
    async def embed(
        self, texts: Sequence[str], *, timeout_s: float | None = None
    ) -> EmbeddingReply:
        del timeout_s
        return EmbeddingReply(
            vectors=tuple((0.1, 0.2) for _ in texts),
            usage=TokenUsage(input_tokens=1),
            profile="embedder",
            model_name="bge-m3",
            latency_s=0.0,
        )


async def test_a_hanging_call_ends_with_a_timeout_error() -> None:
    embedder = HangingEmbedder()
    started = time.monotonic()
    with pytest.raises(TimeoutError):
        await bounded_embed(embedder, ["signature"], timeout_s=0.05)
    assert time.monotonic() - started < 3
    assert embedder.timeouts == [0.05]  # the gateway's own timeout is passed on


async def test_an_answer_within_the_bound_is_returned() -> None:
    reply = await bounded_embed(QuickEmbedder(), ["a", "b"], timeout_s=5)
    assert len(reply.vectors) == 2
