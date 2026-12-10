"""Per-role model routing configuration (R7)."""

from roottrail_llm.profiles.allowed_cidr_validator import (
    DEFAULT_ALLOWED_CIDRS,
    AllowedCidrValidator,
    DisallowedModelEndpointError,
    HostResolver,
    system_resolver,
)
from roottrail_llm.profiles.model_profiles_settings import ModelProfile, ModelProfilesSettings
from roottrail_llm.profiles.task_role import CHAT_ROLES, TaskRole

__all__ = [
    "CHAT_ROLES",
    "DEFAULT_ALLOWED_CIDRS",
    "AllowedCidrValidator",
    "DisallowedModelEndpointError",
    "HostResolver",
    "ModelProfile",
    "ModelProfilesSettings",
    "TaskRole",
    "system_resolver",
]
