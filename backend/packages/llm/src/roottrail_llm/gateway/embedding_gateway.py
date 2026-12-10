"""``EmbeddingGateway``: embeddings through the ``embedding`` role's profile (R7, R8)."""

from collections.abc import Sequence

import httpx2

from roottrail_llm.gateway.model_gateway import validate_endpoints
from roottrail_llm.messages import EmbeddingReply
from roottrail_llm.profiles import HostResolver, ModelProfilesSettings, TaskRole, system_resolver
from roottrail_llm.providers import EmbeddingClient, OpenAiEmbeddingClient


class EmbeddingGateway:
    """Embeds texts with the profile routed to :attr:`TaskRole.EMBEDDING`."""

    def __init__(self, settings: ModelProfilesSettings, client: EmbeddingClient) -> None:
        expected = settings.profile_name_for(TaskRole.EMBEDDING)
        if client.profile_name != expected:
            raise ValueError(
                f"embedding client serves {client.profile_name!r}, route expects {expected!r}"
            )
        self._settings = settings
        self._client = client

    @classmethod
    def from_settings(
        cls,
        settings: ModelProfilesSettings,
        *,
        resolver: HostResolver = system_resolver,
        http_client: httpx2.AsyncClient | None = None,
    ) -> "EmbeddingGateway":
        """Validate every base URL against the allowed CIDRs, then build the client."""
        validate_endpoints(settings, resolver)
        name = settings.profile_name_for(TaskRole.EMBEDDING)
        client = OpenAiEmbeddingClient(
            name,
            settings.profiles[name],
            settings.api_key_for(TaskRole.EMBEDDING, name),
            http_client,
        )
        return cls(settings, client)

    @property
    def profile_name(self) -> str:
        return self._client.profile_name

    @property
    def model_name(self) -> str:
        """Configured model name, stored with each vector (``embedding_model``, R8)."""
        return self._settings.profiles[self._client.profile_name].model

    @property
    def dimensions(self) -> int:
        return self._client.dimensions

    async def embed(
        self, texts: Sequence[str], *, timeout_s: float | None = None
    ) -> EmbeddingReply:
        """Embed ``texts`` (already redacted) in order."""
        if not texts:
            raise ValueError("nothing to embed")
        timeout = self._settings.profiles[self._client.profile_name].timeout_seconds
        if timeout_s is not None:
            timeout = min(timeout, timeout_s)
        return await self._client.embed(texts, timeout_s=timeout)
