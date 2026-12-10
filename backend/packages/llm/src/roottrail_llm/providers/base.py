"""Client protocols the gateways call; implementations live next to this module."""

from collections.abc import Sequence
from typing import Protocol

from pydantic import BaseModel

from roottrail_llm.messages import EmbeddingReply, ModelReply, Prompt


class ChatClient(Protocol):
    """Structured-output chat completion against one profile (tool execution off)."""

    @property
    def profile_name(self) -> str: ...

    async def complete[T: BaseModel](
        self,
        prompt: Prompt,
        output_type: type[T],
        *,
        max_tokens: int | None,
        timeout_s: float,
    ) -> ModelReply[T]: ...


class EmbeddingClient(Protocol):
    """Embeddings against one embedding profile."""

    @property
    def profile_name(self) -> str: ...

    @property
    def dimensions(self) -> int: ...

    async def embed(self, texts: Sequence[str], *, timeout_s: float) -> EmbeddingReply: ...
