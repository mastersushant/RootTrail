"""``ModelGateway``: per-role structured-output chat against the platform vLLM (R7).

Callers name a :class:`TaskRole`, never a model. The gateway resolves the role (and an optional
per-service override) to a profile, clamps ``max_tokens`` to the profile's and the caller's limit,
and calls the profile's :class:`ChatClient`. Budget, kill switch, redaction assertion and trace are
added by ``GuardedModelGateway`` around it.
"""

from collections.abc import Mapping

import httpx2
from pydantic import BaseModel

from roottrail_llm.messages import ModelReply, Prompt
from roottrail_llm.profiles import (
    AllowedCidrValidator,
    HostResolver,
    ModelProfile,
    ModelProfilesSettings,
    TaskRole,
    system_resolver,
)
from roottrail_llm.providers import ChatClient, PydanticAiChatClient

type ChatClientKey = tuple[TaskRole, str]
"""(role, profile name): one client per pair so per-role API keys stay separate."""


def validate_endpoints(settings: ModelProfilesSettings, resolver: HostResolver) -> None:
    """Startup check: every profile's base URL is inside ``settings.allowed_cidrs``."""
    validator = AllowedCidrValidator(settings.allowed_cidrs, resolver)
    for name, profile in settings.profiles.items():
        validator.validate(name, profile.base_url)


def clamp_max_tokens(profile_limit: int | None, caller_limit: int | None) -> int | None:
    """The smaller of the profile's and the caller's ``max_tokens`` (``None`` = no limit)."""
    limits = [limit for limit in (profile_limit, caller_limit) if limit is not None]
    if not limits:
        return None
    return max(1, min(limits))


class ModelGateway:
    """Routes chat requests by role to the configured profile's client."""

    def __init__(
        self,
        settings: ModelProfilesSettings,
        chat_clients: Mapping[ChatClientKey, ChatClient],
    ) -> None:
        missing = [
            f"{role.value}->{name}"
            for role, name in settings.route_pairs()
            if role.is_chat and (role, name) not in chat_clients
        ]
        if missing:
            raise ValueError(f"no chat client for routes: {', '.join(sorted(missing))}")
        self._settings = settings
        self._clients = dict(chat_clients)

    @classmethod
    def from_settings(
        cls,
        settings: ModelProfilesSettings,
        *,
        resolver: HostResolver = system_resolver,
        http_client: httpx2.AsyncClient | None = None,
    ) -> "ModelGateway":
        """Validate every base URL against the allowed CIDRs, then build the clients."""
        validate_endpoints(settings, resolver)
        clients: dict[ChatClientKey, ChatClient] = {}
        for role, name in settings.route_pairs():
            if role.is_chat:
                clients[(role, name)] = PydanticAiChatClient(
                    name, settings.profiles[name], settings.api_key_for(role, name), http_client
                )
        return cls(settings, clients)

    @property
    def settings(self) -> ModelProfilesSettings:
        return self._settings

    def profile_for(
        self, role: TaskRole, service_key: str | None = None
    ) -> tuple[str, ModelProfile]:
        """(profile name, profile) serving ``role`` for ``service_key``."""
        if not role.is_chat:
            raise ValueError(f"role {role.value!r} is not a chat role")
        name = self._settings.profile_name_for(role, service_key)
        return name, self._settings.profiles[name]

    def effective_max_tokens(
        self, role: TaskRole, service_key: str | None = None, max_tokens: int | None = None
    ) -> int | None:
        _, profile = self.profile_for(role, service_key)
        return clamp_max_tokens(profile.max_tokens, max_tokens)

    async def chat[T: BaseModel](
        self,
        role: TaskRole,
        prompt: Prompt,
        output_type: type[T],
        *,
        service_key: str | None = None,
        max_tokens: int | None = None,
        timeout_s: float | None = None,
    ) -> ModelReply[T]:
        """One structured-output call; ``output_type`` is the Pydantic model of the reply."""
        name, profile = self.profile_for(role, service_key)
        timeout = profile.timeout_seconds
        if timeout_s is not None:
            timeout = min(timeout, timeout_s)
        client = self._clients[(role, name)]
        return await client.complete(
            prompt,
            output_type,
            max_tokens=clamp_max_tokens(profile.max_tokens, max_tokens),
            timeout_s=timeout,
        )
