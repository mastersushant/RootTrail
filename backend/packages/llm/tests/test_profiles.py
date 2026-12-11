"""``roottrail.models`` settings validation and the CIDR validator."""

from typing import Any

import pytest
from pydantic import ValidationError

from roottrail_llm.profiles import (
    AllowedCidrValidator,
    DisallowedModelEndpointError,
    ModelProfilesSettings,
    TaskRole,
)
from roottrail_llm.providers import parse_retry_after


def base() -> dict[str, Any]:
    return {
        "profiles": {
            "chat": {"base-url": "http://10.0.0.5:8000/v1", "model": "m", "api-key": "k"},
            "embedder": {"base-url": "http://10.0.0.7:8000/v1", "model": "e", "dimensions": 8},
        },
        "routes": {
            "planner": "chat",
            "analyst": "chat",
            "verifier": "chat",
            "summarizer": "chat",
            "embedding": "embedder",
        },
    }


def test_valid_settings_accept_kebab_and_snake_case() -> None:
    kebab = ModelProfilesSettings.model_validate(base())
    data = base()
    data["profiles"]["chat"] = {"base_url": "http://10.0.0.5:8000/v1", "model": "m", "api_key": "k"}
    snake = ModelProfilesSettings.model_validate(data)
    assert kebab.profiles["chat"].base_url == snake.profiles["chat"].base_url
    assert kebab.profile_name_for(TaskRole.ANALYST) == "chat"


def test_missing_route_rejected() -> None:
    data = base()
    del data["routes"]["verifier"]
    with pytest.raises(ValidationError, match="verifier"):
        ModelProfilesSettings.model_validate(data)


def test_unknown_profile_rejected() -> None:
    data = base()
    data["per-service-overrides"] = {"checkout": {"verifier": "nope"}}
    with pytest.raises(ValidationError, match="unknown profile"):
        ModelProfilesSettings.model_validate(data)


def test_chat_role_cannot_use_embedding_profile_and_vice_versa() -> None:
    data = base()
    data["routes"]["analyst"] = "embedder"
    with pytest.raises(ValidationError, match="embedding profile"):
        ModelProfilesSettings.model_validate(data)
    data = base()
    data["routes"]["embedding"] = "chat"
    with pytest.raises(ValidationError, match="not an embedding profile"):
        ModelProfilesSettings.model_validate(data)


def test_unknown_keys_rejected() -> None:
    data = base()
    data["profiles"]["chat"]["tools"] = ["x"]
    with pytest.raises(ValidationError):
        ModelProfilesSettings.model_validate(data)


def test_routing_fingerprint_ignores_secrets_but_not_routes() -> None:
    first = ModelProfilesSettings.model_validate(base())
    data = base()
    data["profiles"]["chat"]["api-key"] = "rotated"
    data["role-api-keys"] = {"planner": "other"}
    rotated = ModelProfilesSettings.model_validate(data)
    assert first.routing_fingerprint() == rotated.routing_fingerprint()
    data["profiles"]["chat"]["model"] = "m2"
    assert ModelProfilesSettings.model_validate(data).routing_fingerprint() != (
        first.routing_fingerprint()
    )
    assert "k" not in repr(first.profiles["chat"].api_key)


def test_cost_units() -> None:
    data = base()
    data["profiles"]["chat"]["cost-units-per-1k-tokens"] = 2.0
    profile = ModelProfilesSettings.model_validate(data).profiles["chat"]
    assert profile.cost_units(1500) == pytest.approx(3.0)


def test_cidr_validator_rejects_empty_list() -> None:
    with pytest.raises(ValueError, match="no allowed CIDRs"):
        AllowedCidrValidator([])


def test_ipv6_unique_local_allowed() -> None:
    AllowedCidrValidator().validate("p", "http://[fd12::5]:8000/v1")


@pytest.mark.parametrize(
    ("cidr", "url"),
    [
        ("0.0.0.0/32", "http://0.0.0.0:11434/v1"),
        ("0.0.0.0/8", "http://0.1.2.3:11434/v1"),
        ("::ffff:127.0.0.0/104", "http://[::ffff:127.0.0.1]:11434/v1"),
        ("::/128", "http://[::]:11434/v1"),
    ],
)
def test_loopback_equivalents_need_a_loopback_allowance(cidr: str, url: str) -> None:
    """Unspecified and IPv4-mapped loopback addresses count as loopback (they reach the host)."""
    with pytest.raises(DisallowedModelEndpointError, match="loopback"):
        AllowedCidrValidator([cidr], resolver=lambda _h: []).validate("p", url)


@pytest.mark.parametrize(
    "resolved",
    ["0.0.0.0", "::", "::ffff:127.0.0.1", "127.0.0.1", "::1"],  # noqa: S104 - not a bind address
)
def test_resolved_loopback_equivalent_refused_without_loopback_allowance(resolved: str) -> None:
    validator = AllowedCidrValidator(["0.0.0.0/1", "::/1"], resolver=lambda _h: [resolved])
    with pytest.raises(DisallowedModelEndpointError, match="loopback"):
        validator.validate("p", "http://model.example:8000/v1")


@pytest.mark.parametrize(
    "url", ["http://0.0.0.0:11434/v1", "http://[::ffff:127.0.0.1]:1/v1", "http://[::]:1/v1"]
)
def test_loopback_equivalents_allowed_with_explicit_loopback(url: str) -> None:
    AllowedCidrValidator(["127.0.0.0/8", "::1/128"], resolver=lambda _h: []).validate("p", url)


def test_ipv4_mapped_address_checked_as_ipv4() -> None:
    validator = AllowedCidrValidator(["10.0.0.0/8"], resolver=lambda _h: [])
    validator.validate("p", "http://[::ffff:10.1.2.3]:8000/v1")
    with pytest.raises(DisallowedModelEndpointError):
        validator.validate("p", "http://[::ffff:8.8.8.8]:8000/v1")


def test_parse_retry_after() -> None:
    assert parse_retry_after(None) is None
    assert parse_retry_after("3") == 3.0
    assert parse_retry_after("-1") == 0.0
    assert parse_retry_after("garbage") is None
    assert parse_retry_after("Wed, 21 Oct 2015 07:28:00 GMT") == 0.0
