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
