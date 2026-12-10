"""T018: clock abstraction."""

from datetime import UTC, datetime, timedelta, timezone

import pytest

from roottrail_domain.clock import Clock, FixedClock, OffsetClock, SystemClock

AT = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)


def test_system_clock_is_aware_utc() -> None:
    now = SystemClock().now()
    assert now.tzinfo is UTC
    assert isinstance(SystemClock(), Clock)


def test_fixed_clock() -> None:
    clock = FixedClock(AT.astimezone(timezone(timedelta(hours=2))))
    assert clock.now() == AT
    assert clock.now().tzinfo is UTC
    assert clock.advance(timedelta(days=1)) == AT + timedelta(days=1)
    clock.set(AT)
    assert clock.now() == AT
    with pytest.raises(ValueError, match="naive"):
        FixedClock(datetime(2026, 1, 1))  # noqa: DTZ001 - the point of the test


def test_offset_clock() -> None:
    clock = OffsetClock(timedelta(days=366), FixedClock(AT))
    assert clock.now() == AT + timedelta(days=366)
    assert clock.offset == timedelta(days=366)
