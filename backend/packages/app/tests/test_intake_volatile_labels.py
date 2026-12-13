"""T157: `roottrail.intake.volatile-labels` configures the fallback fingerprint (research R4)."""

import pytest
from pydantic import ValidationError

from roottrail_app.config.intake_settings import IntakeSettings
from roottrail_investigation.correlation import DEFAULT_VOLATILE_LABELS


def test_default_volatile_labels() -> None:
    settings = IntakeSettings()
    assert settings.volatile_labels == DEFAULT_VOLATILE_LABELS
    assert settings.volatile().is_volatile("__name__")


def test_custom_volatile_labels() -> None:
    settings = IntakeSettings(volatile_labels=("pod", "zone_*"))
    assert settings.volatile().is_volatile("zone_a")
    assert not settings.volatile().is_volatile("instance")


def test_invalid_volatile_label_is_refused() -> None:
    with pytest.raises(ValidationError, match="volatile label"):
        IntakeSettings(volatile_labels=("a*b",))
