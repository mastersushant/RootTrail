"""Loopback model endpoints (a local Ollama) only with the local/test profiles (R7)."""

from typing import Any

import pytest

from roottrail_app.config import Profile
from roottrail_app.config.model_settings import (
    LOOPBACK_CIDRS,
    LoopbackNotAllowedError,
    models_for_profile,
)
from roottrail_llm.profiles import DEFAULT_ALLOWED_CIDRS, ModelProfilesSettings


def models(**overrides: Any) -> ModelProfilesSettings:
    data: dict[str, Any] = {
        "profiles": {
            "local": {"base-url": "http://localhost:11434/v1", "model": "qwen3.6"},
            "embedder": {"base-url": "http://localhost:11434/v1", "model": "e", "dimensions": 4},
        },
        "routes": {
            "planner": "local",
            "analyst": "local",
            "verifier": "local",
            "summarizer": "local",
            "embedding": "embedder",
        },
    }
    data.update(overrides)
    return ModelProfilesSettings.model_validate(data)


def test_local_profile_adds_loopback() -> None:
    result = models_for_profile(models(), Profile.LOCAL)
    assert set(LOOPBACK_CIDRS) <= set(result.allowed_cidrs)
    assert set(DEFAULT_ALLOWED_CIDRS) <= set(result.allowed_cidrs)


@pytest.mark.parametrize("profile", [Profile.TEST, Profile.PILOT])
def test_other_profiles_keep_the_configured_networks(profile: Profile) -> None:
    configured = models()
    assert models_for_profile(configured, profile).allowed_cidrs == configured.allowed_cidrs


def test_test_profile_may_configure_loopback() -> None:
    configured = models(**{"allowed-cidrs": ["127.0.0.1/32"]})
    assert models_for_profile(configured, Profile.TEST).allowed_cidrs == ("127.0.0.1/32",)


@pytest.mark.parametrize(
    "cidr",
    [
        "127.0.0.1/32",
        "::1/128",
        "0.0.0.0/0",
        "0.0.0.0/32",
        "0.0.0.0/8",
        "::/128",
        "::ffff:127.0.0.0/104",
        "::ffff:0.0.0.0/104",
        "::/0",
    ],
)
def test_pilot_refuses_loopback(cidr: str) -> None:
    with pytest.raises(LoopbackNotAllowedError):
        models_for_profile(models(**{"allowed-cidrs": [cidr]}), Profile.PILOT)
