"""Pydantic AI chat client for one OpenAI-compatible profile on the platform vLLM (R7).

The agent has no tools and no toolsets, so tool execution is off; the output model's JSON Schema is
sent as ``response_format: {type: json_schema}`` (vLLM guided decoding) via ``NativeOutput`` and
the reply is validated by the same Pydantic model. Pydantic AI's own output retries are disabled:
the single retry with the validation error appended belongs to the caller, so it is budgeted and
traced like any other call (contracts/agent-structured-outputs.md).

The profile's ``reasoning`` setting is sent as ``reasoning_effort`` (``off`` → ``"none"``, ``on`` →
``"medium"``, ``default`` → not sent). The completion limit is sent as ``max_tokens``, which vLLM
and Ollama both honour; Ollama ignores ``max_completion_tokens`` (Pydantic AI's default field), so
the limit was not enforced there (T098: a 4096-token planner call produced 5288 tokens).
"""

import time
from collections.abc import Sequence
from typing import Literal

import httpx2
import pydantic_ai
from pydantic import BaseModel, SecretStr
from pydantic_ai import Agent, NativeOutput, capture_run_messages
from pydantic_ai.exceptions import ModelAPIError, ModelHTTPError, UnexpectedModelBehavior
from pydantic_ai.messages import ModelMessage, ModelResponse
from pydantic_ai.models.openai import OpenAIChatModel, OpenAIChatModelSettings
from pydantic_ai.profiles.openai import OpenAIModelProfile
from pydantic_ai.providers.openai import OpenAIProvider

from roottrail_llm.errors import ModelCallFailed, ModelOutputInvalid, ModelUnavailable
from roottrail_llm.messages import ModelReply, Prompt, TokenUsage
from roottrail_llm.profiles import ModelProfile, Reasoning
from roottrail_llm.providers.openai_client import (
    RETRYABLE_STATUS_CODES,
    build_async_openai,
    map_openai_error,
)

# A server process must not print Pydantic AI's interactive banner.
pydantic_ai.BANNER_ENABLED = False

_REASONING_EFFORT: dict[Reasoning, Literal["none", "medium"]] = {
    Reasoning.OFF: "none",
    Reasoning.ON: "medium",
}


class PydanticAiChatClient:
    """Structured-output chat completions for one (profile, API key) pair."""

    def __init__(
        self,
        profile_name: str,
        profile: ModelProfile,
        api_key: SecretStr | None,
        http_client: httpx2.AsyncClient | None = None,
    ) -> None:
        if profile.is_embedding:
            raise ValueError(f"profile {profile_name!r} is an embedding profile")
        self._profile_name = profile_name
        self._profile = profile
        provider = OpenAIProvider(openai_client=build_async_openai(profile, api_key, http_client))
        self._agent: Agent[None, str] = Agent(
            OpenAIChatModel(
                profile.model,
                provider=provider,
                profile=OpenAIModelProfile(openai_chat_supports_max_completion_tokens=False),
            ),
            name=f"roottrail-{profile_name}",
            tools=(),
            toolsets=(),
            retries=0,
        )

    @property
    def profile_name(self) -> str:
        return self._profile_name

    async def complete[T: BaseModel](
        self,
        prompt: Prompt,
        output_type: type[T],
        *,
        max_tokens: int | None,
        timeout_s: float,
    ) -> ModelReply[T]:
        settings: OpenAIChatModelSettings = {"timeout": timeout_s}
        if max_tokens is not None:
            settings["max_tokens"] = max_tokens
        if self._profile.temperature is not None:
            settings["temperature"] = self._profile.temperature
        effort = _REASONING_EFFORT.get(self._profile.reasoning)
        if effort is not None:
            settings["openai_reasoning_effort"] = effort
        started = time.monotonic()
        with capture_run_messages() as messages:
            try:
                result = await self._agent.run(
                    prompt.user,
                    output_type=NativeOutput(output_type, strict=False),
                    instructions=prompt.system,
                    model_settings=settings,
                )
            except UnexpectedModelBehavior as exc:
                cause = exc.__cause__ if exc.__cause__ is not None else exc
                raise ModelOutputInvalid(
                    f"model profile {self._profile_name!r}: reply failed output validation",
                    profile=self._profile_name,
                    validation_error=str(cause),
                    usage=_usage_of(messages),
                ) from exc
            except ModelAPIError as exc:
                raise self._map_api_error(exc) from exc
        usage = result.usage
        return ModelReply(
            output=result.output,
            usage=TokenUsage(usage.input_tokens, usage.output_tokens),
            profile=self._profile_name,
            model_name=_model_name_of(messages) or self._profile.model,
            max_tokens=max_tokens,
            latency_s=time.monotonic() - started,
        )

    def _map_api_error(self, exc: ModelAPIError) -> ModelUnavailable | ModelCallFailed:
        if exc.__cause__ is not None:
            mapped = map_openai_error(exc.__cause__, self._profile_name)
            if isinstance(mapped, ModelUnavailable | ModelCallFailed):
                return mapped
        if isinstance(exc, ModelHTTPError):
            if exc.status_code in RETRYABLE_STATUS_CODES:
                return ModelUnavailable(
                    f"model profile {self._profile_name!r}: server busy (HTTP {exc.status_code})",
                    profile=self._profile_name,
                    status_code=exc.status_code,
                )
            return ModelCallFailed(
                f"model profile {self._profile_name!r}: request failed (HTTP {exc.status_code})",
                profile=self._profile_name,
                status_code=exc.status_code,
            )
        return ModelUnavailable(
            f"model profile {self._profile_name!r}: server unreachable or timed out",
            profile=self._profile_name,
        )


def _responses(messages: Sequence[ModelMessage]) -> list[ModelResponse]:
    return [m for m in messages if isinstance(m, ModelResponse)]


def _usage_of(messages: Sequence[ModelMessage]) -> TokenUsage:
    total = TokenUsage()
    for response in _responses(messages):
        total += TokenUsage(response.usage.input_tokens, response.usage.output_tokens)
    return total


def _model_name_of(messages: Sequence[ModelMessage]) -> str | None:
    responses = _responses(messages)
    return responses[-1].model_name if responses else None
