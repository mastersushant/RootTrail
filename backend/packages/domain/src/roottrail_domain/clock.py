"""Clock abstraction: all domain and application time comes from an injected `Clock`.

`SystemClock` for production, `OffsetClock` for `--clock-offset` (local/test profiles only, enforced
by the caller), `FixedClock` for tests and benchmark replay (research R17).
"""

from datetime import UTC, datetime, timedelta
from typing import Protocol, runtime_checkable


def _require_aware(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        msg = "naive datetimes are rejected; use a timezone-aware UTC datetime"
        raise ValueError(msg)
    return value.astimezone(UTC)


@runtime_checkable
class Clock(Protocol):
    """Source of the current time."""

    def now(self) -> datetime:
        """The current time as a timezone-aware UTC datetime."""
        ...


class SystemClock:
    """The real wall clock (UTC)."""

    def now(self) -> datetime:
        return datetime.now(UTC)


class OffsetClock:
    """Another clock shifted by a fixed offset (`roottrail-worker job ... --clock-offset`)."""

    def __init__(self, offset: timedelta, base: Clock | None = None) -> None:
        self._offset = offset
        self._base: Clock = base if base is not None else SystemClock()

    @property
    def offset(self) -> timedelta:
        return self._offset

    def now(self) -> datetime:
        return self._base.now() + self._offset


class FixedClock:
    """A manually driven clock for tests and replay."""

    def __init__(self, at: datetime) -> None:
        self._now = _require_aware(at)

    def now(self) -> datetime:
        return self._now

    def set(self, at: datetime) -> None:
        self._now = _require_aware(at)

    def advance(self, delta: timedelta) -> datetime:
        self._now += delta
        return self._now
