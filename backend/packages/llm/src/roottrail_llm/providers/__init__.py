"""Model clients: the only place ``pydantic_ai`` and ``openai`` are imported (R7, R21 rule 5)."""

from roottrail_llm.providers.base import ChatClient, EmbeddingClient
from roottrail_llm.providers.openai_client import parse_retry_after
from roottrail_llm.providers.openai_embedding_client import OpenAiEmbeddingClient
from roottrail_llm.providers.pydantic_ai_chat_client import PydanticAiChatClient

__all__ = [
    "ChatClient",
    "EmbeddingClient",
    "OpenAiEmbeddingClient",
    "PydanticAiChatClient",
    "parse_retry_after",
]
