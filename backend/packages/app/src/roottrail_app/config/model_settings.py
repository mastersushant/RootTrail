"""`roottrail.models` per deployment profile: loopback model endpoints only for local runs (R7).

Model base URLs must resolve inside `allowed-cidrs` (private networks by default, checked at worker
start-up by `ModelGateway.from_settings`). A developer running a local OpenAI-compatible server
(e.g. Ollama on `http://localhost:11434/v1`) needs loopback addresses: with
`ROOTTRAIL_PROFILE=local` the loopback networks are added automatically; with `test` they may be
configured explicitly; with any other profile a configured loopback network refuses start-up.

"Loopback" here covers every network that reaches the local host: `127.0.0.0/8`, `::1`, the
unspecified `0.0.0.0/8` and `::`, and their IPv4-mapped forms (`::ffff:127.0.0.0/104`,
`::ffff:0.0.0.0/104`). Outside local/test any allowed range overlapping one of them is refused, and
the validator then refuses any resolved address in them (it grants loopback only to an allowed
network inside `127.0.0.0/8` or `::1/128`).
"""

import ipaddress
from typing import Final

from roottrail_app.config.settings import Profile
from roottrail_llm.profiles import ModelProfilesSettings
from roottrail_llm.profiles.allowed_cidr_validator import overlaps_loopback

__all__ = ["LOOPBACK_CIDRS", "LoopbackNotAllowedError", "models_for_profile"]

LOOPBACK_CIDRS: Final = ("127.0.0.0/8", "::1/128")


class LoopbackNotAllowedError(ValueError):
    """A loopback network is allowed for model endpoints outside the local/test profiles."""


def _is_loopback(cidr: str) -> bool:
    return overlaps_loopback(ipaddress.ip_network(cidr, strict=False))


def models_for_profile(models: ModelProfilesSettings, profile: Profile) -> ModelProfilesSettings:
    """The model settings in force: loopback added for `local`, refused outside local/test."""
    configured = tuple(models.allowed_cidrs)
    if not profile.allows_dev_overrides and any(_is_loopback(c) for c in configured):
        msg = (
            "roottrail.models.allowed-cidrs contains a loopback or unspecified network; loopback"
            " model endpoints are allowed only with ROOTTRAIL_PROFILE local or test"
        )
        raise LoopbackNotAllowedError(msg)
    if profile is not Profile.LOCAL:
        return models
    missing = tuple(c for c in LOOPBACK_CIDRS if c not in configured)
    return models.model_copy(update={"allowed_cidrs": configured + missing})
