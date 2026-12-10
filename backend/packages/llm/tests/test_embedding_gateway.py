"""EmbeddingGateway against a fake platform vLLM ``/v1/embeddings`` (httpx2 mock transport)."""

import json
from typing import Any

import httpx2
import pytest

from roottrail_llm.errors import EmbeddingDimensionMismatch, ModelUnavailable
from roottrail_llm.gateway import EmbeddingGateway
from roottrail_llm.profiles import DisallowedModelEndpointError, ModelProfilesSettings

SETTINGS: dict[str, Any] = {
    "profiles": {
        "chat": {"base-url": "http://10.0.0.5:8000/v1", "model": "open-chat"},
        "embedder": {
            "base-url": "http://10.0.0.7:8000/v1",
            "model": "open-embed",
            "dimensions": 3,
            "api-key": "embed-key",
        },
    },
    "routes": {
        "planner": "chat",
        "analyst": "chat",
        "verifier": "chat",
        "summarizer": "chat",
        "embedding": "embedder",
    },
}


def gateway_with(handler: Any) -> EmbeddingGateway:
    settings = ModelProfilesSettings.model_validate(SETTINGS)
    client = httpx2.AsyncClient(transport=httpx2.MockTransport(handler))
    return EmbeddingGateway.from_settings(settings, resolver=lambda _h: [], http_client=client)


async def test_embed_returns_vectors_in_input_order() -> None:
    seen: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        seen.append(json.loads(request.content))
        assert request.headers["authorization"] == "Bearer embed-key"
        return httpx2.Response(
            200,
            json={
                "object": "list",
                "model": "open-embed",
                "data": [
                    {"object": "embedding", "index": 1, "embedding": [0.4, 0.5, 0.6]},
                    {"object": "embedding", "index": 0, "embedding": [0.1, 0.2, 0.3]},
                ],
                "usage": {"prompt_tokens": 9, "total_tokens": 9},
            },
        )

    gateway = gateway_with(handler)
    reply = await gateway.embed(["first", "second"])
    assert reply.vectors == ((0.1, 0.2, 0.3), (0.4, 0.5, 0.6))
    assert reply.usage.input_tokens == 9
    assert gateway.dimensions == 3
    assert gateway.model_name == "open-embed"
    assert seen[0]["model"] == "open-embed"
    assert seen[0]["input"] == ["first", "second"]


async def test_wrong_dimension_rejected() -> None:
    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            json={
                "object": "list",
                "model": "open-embed",
                "data": [{"object": "embedding", "index": 0, "embedding": [0.1, 0.2]}],
                "usage": {"prompt_tokens": 1, "total_tokens": 1},
            },
        )

    with pytest.raises(EmbeddingDimensionMismatch):
        await gateway_with(handler).embed(["x"])


async def test_busy_embedding_server_is_retryable() -> None:
    def handler(_request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(503, json={"error": {"message": "busy"}})

    with pytest.raises(ModelUnavailable):
        await gateway_with(handler).embed(["x"])


def test_embedding_base_url_outside_cidrs_rejected() -> None:
    data = json.loads(json.dumps(SETTINGS))
    data["profiles"]["embedder"]["base-url"] = "https://embeddings.example.com/v1"
    settings = ModelProfilesSettings.model_validate(data)
    with pytest.raises(DisallowedModelEndpointError):
        EmbeddingGateway.from_settings(settings, resolver=lambda _h: ["93.184.216.34"])
