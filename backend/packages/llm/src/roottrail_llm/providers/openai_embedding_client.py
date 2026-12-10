"""``openai`` client for the platform vLLM ``/v1/embeddings`` endpoint (R7, R8)."""

import time
from collections.abc import Sequence

import httpx2
import openai
from pydantic import SecretStr

from roottrail_llm.errors import EmbeddingDimensionMismatch
from roottrail_llm.messages import EmbeddingReply, TokenUsage
from roottrail_llm.profiles import ModelProfile
from roottrail_llm.providers.openai_client import build_async_openai, map_openai_error


class OpenAiEmbeddingClient:
    """Embeddings for one embedding profile; vectors are checked against ``dimensions``."""

    def __init__(
        self,
        profile_name: str,
        profile: ModelProfile,
        api_key: SecretStr | None,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        if profile.dimensions is None:
            raise ValueError(f"profile {profile_name!r} is not an embedding profile")
        self._profile_name = profile_name
        self._profile = profile
        self._dimensions = profile.dimensions
        self._client = build_async_openai(profile, api_key, http_client)

    @property
    def profile_name(self) -> str:
        return self._profile_name

    @property
    def dimensions(self) -> int:
        return self._dimensions

    async def embed(self, texts: Sequence[str], *, timeout_s: float) -> EmbeddingReply:
        started = time.monotonic()
        try:
            response = await self._client.embeddings.create(
                model=self._profile.model,
                input=list(texts),
                encoding_format="float",
                timeout=timeout_s,
            )
        except openai.OpenAIError as exc:
            mapped = map_openai_error(exc, self._profile_name)
            if mapped is None:
                raise
            raise mapped from exc
        ordered = sorted(response.data, key=lambda item: item.index)
        if len(ordered) != len(texts):
            raise EmbeddingDimensionMismatch(
                f"model profile {self._profile_name!r}: {len(ordered)} vectors for "
                f"{len(texts)} inputs"
            )
        vectors: list[tuple[float, ...]] = []
        for item in ordered:
            if len(item.embedding) != self._dimensions:
                raise EmbeddingDimensionMismatch(
                    f"model profile {self._profile_name!r}: vector dimension "
                    f"{len(item.embedding)}, expected {self._dimensions}"
                )
            vectors.append(tuple(float(x) for x in item.embedding))
        prompt_tokens = response.usage.prompt_tokens
        return EmbeddingReply(
            vectors=tuple(vectors),
            usage=TokenUsage(input_tokens=prompt_tokens),
            profile=self._profile_name,
            model_name=response.model or self._profile.model,
            latency_s=time.monotonic() - started,
        )
