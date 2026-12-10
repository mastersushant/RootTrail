"""Engine-neutral request and reply values of the model gateway (no Pydantic AI or openai types)."""

from dataclasses import dataclass

from pydantic import BaseModel


@dataclass(frozen=True, slots=True)
class Prompt:
    """One model request.

    ``system`` holds only versioned template text identified by ``template_id`` (``name@sha``);
    untrusted, already redacted data travels only in ``user`` inside the evidence envelope
    (contracts/agent-structured-outputs.md, R2).
    """

    template_id: str
    system: str
    user: str


@dataclass(frozen=True, slots=True)
class TokenUsage:
    """Tokens reported by the model server for one call."""

    input_tokens: int = 0
    output_tokens: int = 0

    @property
    def total_tokens(self) -> int:
        return self.input_tokens + self.output_tokens

    def __add__(self, other: "TokenUsage") -> "TokenUsage":
        return TokenUsage(
            self.input_tokens + other.input_tokens, self.output_tokens + other.output_tokens
        )


@dataclass(frozen=True, slots=True)
class ModelReply[T: BaseModel]:
    """A validated structured output plus what the trace and budget need about the call."""

    output: T
    usage: TokenUsage
    profile: str
    model_name: str
    max_tokens: int | None
    latency_s: float


@dataclass(frozen=True, slots=True)
class EmbeddingReply:
    """Embedding vectors in input order."""

    vectors: tuple[tuple[float, ...], ...]
    usage: TokenUsage
    profile: str
    model_name: str
    latency_s: float
