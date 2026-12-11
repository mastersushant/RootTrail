"""Security review M3 and L9: the callback identity and key-rotation settings."""

from datetime import UTC, datetime
from typing import Any

import pytest

from roottrail_app.config.mattermost_settings import MattermostSettings
from roottrail_app.config.security_settings import SecuritySettings
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.wiring.callback_wiring import SessionIdentityResolver
from roottrail_delivery.mattermost.callback_client import MattermostUser
from roottrail_domain.clock import SystemClock

SSO_USER = MattermostUser(
    id="u" * 26,
    username="alice",
    email="alice@example.org",
    auth_service="openid",
    auth_data="sso-subject-alice",
)


def resolver(**kwargs: Any) -> SessionIdentityResolver:
    engine: Any = None  # `candidates` does not touch the database
    return SessionIdentityResolver(
        engine, RoleMapper.from_settings(SecuritySettings()), SystemClock(), **kwargs
    )


def test_auth_data_counts_only_for_the_configured_auth_service() -> None:
    assert resolver().candidates(SSO_USER) == ["sso-subject-alice"]
    for service in (None, "", "gitlab", "saml"):
        other = MattermostUser(
            id=SSO_USER.id, username="alice", auth_service=service, auth_data="sso-subject-alice"
        )
        assert resolver().candidates(other) == [], service
    assert resolver(auth_service="saml").candidates(SSO_USER) == []


def test_username_and_email_only_with_the_opt_in_fallback() -> None:
    local = MattermostUser(id=SSO_USER.id, username="alice", email="alice@example.org")
    assert resolver().candidates(local) == []
    assert resolver(allow_fallback=True).candidates(local) == ["alice", "alice@example.org"]
    assert resolver(allow_fallback=True).candidates(SSO_USER) == [
        "sso-subject-alice",
        "alice",
        "alice@example.org",
    ]


def test_identity_and_rotation_settings() -> None:
    defaults = MattermostSettings()
    assert defaults.identity.auth_service == "openid"
    assert defaults.identity.allow_username_email_fallback is False
    assert defaults.callback_hmac_previous_key_not_after is None
    configured = MattermostSettings.model_validate(
        {
            "identity": {"auth_service": "saml", "allow_username_email_fallback": True},
            "callback_hmac_previous_key_not_after": "2027-01-10T00:00:00Z",
        }
    )
    assert configured.identity.auth_service == "saml"
    assert configured.callback_hmac_previous_key_not_after == datetime(2027, 1, 10, tzinfo=UTC)
    with pytest.raises(ValueError, match="timezone"):
        MattermostSettings.model_validate(
            {"callback_hmac_previous_key_not_after": "2027-01-10T00:00:00"}
        )
