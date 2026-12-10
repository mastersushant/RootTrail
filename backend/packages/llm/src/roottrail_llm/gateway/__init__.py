"""Model and embedding gateways: the only model path of RootTrail (R7)."""

from roottrail_llm.gateway.embedding_gateway import EmbeddingGateway
from roottrail_llm.gateway.guarded_model_gateway import (
    GLOBAL_ONLY,
    GuardedModelGateway,
    KillSwitchScope,
    ModelCallContext,
    PromptScanner,
    UnredactedPromptError,
    estimate_prompt_tokens,
)
from roottrail_llm.gateway.model_gateway import (
    ModelGateway,
    clamp_max_tokens,
    validate_endpoints,
)

__all__ = [
    "GLOBAL_ONLY",
    "EmbeddingGateway",
    "GuardedModelGateway",
    "KillSwitchScope",
    "ModelCallContext",
    "ModelGateway",
    "PromptScanner",
    "UnredactedPromptError",
    "clamp_max_tokens",
    "estimate_prompt_tokens",
    "validate_endpoints",
]
