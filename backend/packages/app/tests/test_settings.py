"""Settings come from `ROOTTRAIL_PROFILE` and `ROOTTRAIL__<GROUP>__<KEY>` environment variables."""

import pytest
from pydantic import ValidationError

from roottrail_app.config import Profile, Settings


def test_profile_is_required(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ROOTTRAIL_PROFILE", raising=False)
    with pytest.raises(ValidationError):
        Settings()


def test_nested_settings_from_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "pilot")
    monkeypatch.setenv("ROOTTRAIL__API__PORT", "9090")
    settings = Settings()
    assert settings.profile is Profile.PILOT
    assert settings.api.port == 9090
    assert settings.api.host == "127.0.0.1"


@pytest.mark.parametrize(
    ("profile", "allowed"), [(Profile.LOCAL, True), (Profile.TEST, True), (Profile.PILOT, False)]
)
def test_dev_overrides_only_in_local_and_test(profile: Profile, *, allowed: bool) -> None:
    assert profile.allows_dev_overrides is allowed


@pytest.mark.parametrize(
    ("base_url", "expected"),
    [
        ("https://roottrail.internal", "https://roottrail.internal/investigations/"),
        ("https://roottrail.internal/", "https://roottrail.internal/investigations/"),
        ("https://ops.example/roottrail/", "https://ops.example/roottrail/investigations/"),
    ],
)
def test_ui_base_url_builds_the_investigation_deep_link(
    monkeypatch: pytest.MonkeyPatch, base_url: str, expected: str
) -> None:
    """T129: `roottrail.ui.base-url` + `/investigations/{id}` is `RcaMessage.investigation_url`."""
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "pilot")
    monkeypatch.setenv("ROOTTRAIL__UI__BASE_URL", base_url)
    ui = Settings().ui
    investigation_id = "0193f0a0-0000-7000-8000-0000000000bb"
    assert ui.investigation_url(investigation_id) == expected + investigation_id
    assert ui.investigation_url_template.format(investigation_id=investigation_id) == (
        expected + investigation_id
    )
