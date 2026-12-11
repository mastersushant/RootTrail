"""``roottrail.models`` configuration: model profiles, per-role routes, per-service overrides.

Shape (R7; kebab-case keys as in the Helm values, snake_case names also accepted)::

    roottrail.models:
      allowed-cidrs: [10.0.0.0/8, ...]
      profiles:
        large-reasoner: { base-url: http://vllm-large:8000/v1, model: <m>, temperature: 0.1,
                          max-tokens: 4096, api-key: <secret>, reasoning: off }
        embedder:       { base-url: http://vllm-embed:8000/v1, model: <m>, dimensions: 1024 }
      routes: { planner: small-fast, analyst: large-reasoner, verifier: large-reasoner,
                summarizer: small-fast, embedding: embedder }
      per-service-overrides: { checkout: { verifier: other-family } }
      role-api-keys: { verifier: <secret> }   # optional per-role key, overrides the profile key

A profile with ``dimensions`` is an embedding profile; every other profile is a chat profile.

``reasoning`` (chat profiles) controls a reasoning model's "thinking" before the structured reply:
``off`` sends ``reasoning_effort: "none"``, ``on`` sends ``reasoning_effort: "medium"``, ``default``
(the default) sends nothing and leaves it to the server. ``reasoning_effort`` is what vLLM and
Ollama's OpenAI-compatible API honour (Ollama ignores ``think: false`` and
``chat_template_kwargs`` there; measured with qwen3.6 on Ollama 0.40, T098). Thinking tokens count
against ``max-tokens`` and can exhaust it before any JSON is produced.
"""

import hashlib
import json
from enum import StrEnum
from typing import Annotated, Self

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    NonNegativeFloat,
    PositiveFloat,
    PositiveInt,
    SecretStr,
    model_validator,
)

from roottrail_llm.profiles.allowed_cidr_validator import DEFAULT_ALLOWED_CIDRS
from roottrail_llm.profiles.task_role import TaskRole


def _kebab(name: str) -> str:
    return name.replace("_", "-")


class _ConfigModel(BaseModel):
    model_config = ConfigDict(
        extra="forbid",
        frozen=True,
        alias_generator=_kebab,
        validate_by_name=True,
        validate_by_alias=True,
    )


class Reasoning(StrEnum):
    """Reasoning ("thinking") of a chat profile; see the module docstring."""

    DEFAULT = "default"
    OFF = "off"
    ON = "on"


class ModelProfile(_ConfigModel):
    """One OpenAI-compatible endpoint + model on the platform vLLM service (plan P2)."""

    base_url: Annotated[str, Field(min_length=1)]
    model: Annotated[str, Field(min_length=1)]
    api_key: SecretStr | None = None
    temperature: Annotated[float, Field(ge=0, le=2)] | None = None
    max_tokens: PositiveInt | None = None
    reasoning: Reasoning = Reasoning.DEFAULT
    dimensions: PositiveInt | None = None
    timeout_seconds: PositiveFloat = 120.0
    cost_units_per_1k_tokens: NonNegativeFloat = 0.0

    @property
    def is_embedding(self) -> bool:
        return self.dimensions is not None

    def cost_units(self, tokens: int) -> float:
        """Estimated cost of ``tokens`` (prompt + completion) in configured cost units (R5)."""
        return tokens * self.cost_units_per_1k_tokens / 1000.0


class ModelProfilesSettings(_ConfigModel):
    """Validated ``roottrail.models`` block."""

    profiles: dict[str, ModelProfile]
    routes: dict[TaskRole, str]
    per_service_overrides: dict[str, dict[TaskRole, str]] = Field(
        default_factory=dict[str, dict[TaskRole, str]]
    )
    role_api_keys: dict[TaskRole, SecretStr] = Field(default_factory=dict[TaskRole, SecretStr])
    allowed_cidrs: tuple[str, ...] = DEFAULT_ALLOWED_CIDRS

    @model_validator(mode="after")
    def _check_routes(self) -> Self:
        missing = [role.value for role in TaskRole if role not in self.routes]
        if missing:
            raise ValueError(f"routes missing for roles: {', '.join(missing)}")
        self._check_route_map("routes", self.routes)
        for service, overrides in self.per_service_overrides.items():
            self._check_route_map(f"per-service-overrides.{service}", overrides)
        return self

    def _check_route_map(self, where: str, routes: dict[TaskRole, str]) -> None:
        for role, profile_name in routes.items():
            profile = self.profiles.get(profile_name)
            if profile is None:
                raise ValueError(f"{where}.{role.value}: unknown profile {profile_name!r}")
            if role.is_chat and profile.is_embedding:
                raise ValueError(
                    f"{where}.{role.value}: profile {profile_name!r} is an embedding profile"
                )
            if not role.is_chat and not profile.is_embedding:
                raise ValueError(
                    f"{where}.{role.value}: profile {profile_name!r} has no dimensions "
                    "(not an embedding profile)"
                )

    def profile_name_for(self, role: TaskRole, service_key: str | None = None) -> str:
        """The profile name serving ``role``, honouring a per-service override."""
        if service_key is not None:
            override = self.per_service_overrides.get(service_key, {}).get(role)
            if override is not None:
                return override
        return self.routes[role]

    def api_key_for(self, role: TaskRole, profile_name: str) -> SecretStr | None:
        """The per-role API key if configured, otherwise the profile's key."""
        return self.role_api_keys.get(role) or self.profiles[profile_name].api_key

    def route_pairs(self) -> set[tuple[TaskRole, str]]:
        """Every (role, profile name) pair reachable through routes or overrides."""
        pairs = set(self.routes.items())
        for overrides in self.per_service_overrides.values():
            pairs.update(overrides.items())
        return pairs

    def routing_fingerprint(self) -> str:
        """Hash of profiles and routes without secrets (part of ``model_routing_version``)."""
        data = self.model_dump(mode="json", exclude={"role_api_keys"})
        for profile in data["profiles"].values():
            profile.pop("api_key", None)
        canonical = json.dumps(data, sort_keys=True, separators=(",", ":"))
        return hashlib.sha256(canonical.encode()).hexdigest()
