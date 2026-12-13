"""`roottrail.memory.promotion.*` (T175b): defaults and ranges (data-model.md defaults, FR-042)."""

from datetime import timedelta
from decimal import Decimal

import pytest
from pydantic import ValidationError

from roottrail_knowledge.memory.memory_promotion_settings import (
    MemoryPromotionSettings,
    MemorySettings,
)


def test_defaults() -> None:
    settings = MemorySettings().promotion
    assert settings.schedule == "0 2 * * *"
    assert settings.tolerance == Decimal("0.0")
    assert settings.evaluation_timeout == timedelta(hours=6)


@pytest.mark.parametrize("schedule", ["15 * * * *", "0 2 * * 1-5", "30 */6 * * *"])
def test_at_most_hourly_schedules_are_accepted(schedule: str) -> None:
    assert MemoryPromotionSettings(schedule=schedule).schedule == schedule


@pytest.mark.parametrize(
    "schedule", ["* * * * *", "*/5 * * * *", "0,30 * * * *", "0 2 * *", "60 2 * * *", ""]
)
def test_more_than_hourly_or_malformed_schedules_are_refused(schedule: str) -> None:
    with pytest.raises(ValidationError):
        MemoryPromotionSettings(schedule=schedule)


@pytest.mark.parametrize("tolerance", ["-0.01", "0.051", "1"])
def test_tolerance_range(tolerance: str) -> None:
    with pytest.raises(ValidationError):
        MemoryPromotionSettings(tolerance=Decimal(tolerance))
    assert MemoryPromotionSettings(tolerance=Decimal("0.05")).tolerance == Decimal("0.05")


@pytest.mark.parametrize("hours", [0, 25])
def test_evaluation_timeout_range(hours: int) -> None:
    with pytest.raises(ValidationError):
        MemoryPromotionSettings(evaluation_timeout=timedelta(hours=hours))
