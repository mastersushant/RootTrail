"""In-memory kill-switch state with fail-closed staleness (research R11, FR-017, FR-038).

``confirmed_at`` is the last time the replica read the ``kill_switch`` table (or got a ``NOTIFY`` on
a live, confirmed connection). If the age of that read exceeds ``roottrail.kill-switch.max-
staleness`` (default 6 s) or the last read failed, the state is ``UNCONFIRMED``, which every
enforcement point treats exactly like an active global kill switch. Only a successful read
recovers it.

The age is measured on a monotonic clock (injectable, default ``time.monotonic``), never on the
wall clock: a backwards wall-clock step (NTP, VM resume) must not keep an old read "confirmed".
A negative age (a broken or replaced monotonic source) is ``UNCONFIRMED`` too. ``confirmed_at``
(wall clock) is kept for display and audit only.
"""

import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Final, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from roottrail_domain.clock import Clock

__all__ = [
    "GLOBAL_SCOPE",
    "POLL_INTERVAL",
    "KillSwitchDecision",
    "KillSwitchReason",
    "KillSwitchSettings",
    "KillSwitchSnapshot",
    "KillSwitchState",
    "service_scope",
]

GLOBAL_SCOPE: Final = "GLOBAL"
POLL_INTERVAL: Final = timedelta(seconds=2)
_FR017_LIMIT: Final = timedelta(seconds=10)


def service_scope(service_id: uuid.UUID) -> str:
    return f"SERVICE:{service_id}"


class KillSwitchSettings(BaseModel):
    """``roottrail.kill-switch.*``; startup rejects a staleness at or above 10 s (FR-017)."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    max_staleness: Annotated[
        timedelta, Field(description="roottrail.kill-switch.max-staleness")
    ] = timedelta(seconds=6)
    poll_interval: timedelta = POLL_INTERVAL

    @model_validator(mode="after")
    def _bounds(self) -> Self:
        if self.poll_interval <= timedelta(0):
            msg = "the poll interval must be positive"
            raise ValueError(msg)
        if not self.poll_interval < self.max_staleness < _FR017_LIMIT:
            msg = "max-staleness must be above the poll interval and below 10 s (FR-017)"
            raise ValueError(msg)
        return self


class KillSwitchReason(StrEnum):
    ACTIVE_GLOBAL = "ACTIVE_GLOBAL"
    ACTIVE_SERVICE = "ACTIVE_SERVICE"
    UNCONFIRMED = "UNCONFIRMED"


@dataclass(frozen=True, slots=True)
class KillSwitchDecision:
    blocked: bool
    reason: KillSwitchReason | None = None


_ALLOWED: Final = KillSwitchDecision(blocked=False)


@dataclass(frozen=True, slots=True)
class KillSwitchSnapshot:
    """The state as it was at one instant (``KillSwitchState.snapshot``): decisions on it never
    change afterwards. The intake takes one when a notification arrives (check on arrival), so a
    later recovery of the database cannot turn an alert that arrived ``UNCONFIRMED`` into an
    investigation."""

    confirmed: bool
    active: frozenset[str]

    def decision(self, service_id: uuid.UUID | None = None) -> KillSwitchDecision:
        """Whether agent activity for ``service_id`` (``None`` = any/global) is blocked."""
        if not self.confirmed:
            return KillSwitchDecision(blocked=True, reason=KillSwitchReason.UNCONFIRMED)
        if GLOBAL_SCOPE in self.active:
            return KillSwitchDecision(blocked=True, reason=KillSwitchReason.ACTIVE_GLOBAL)
        if service_id is not None and service_scope(service_id) in self.active:
            return KillSwitchDecision(blocked=True, reason=KillSwitchReason.ACTIVE_SERVICE)
        return _ALLOWED

    def is_blocked(self, service_id: uuid.UUID | None = None) -> bool:
        return self.decision(service_id).blocked


class KillSwitchState:
    def __init__(
        self,
        clock: Clock,
        settings: KillSwitchSettings | None = None,
        *,
        monotonic: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._monotonic = monotonic
        self._settings = settings or KillSwitchSettings()
        self._active: frozenset[str] = frozenset()
        self._confirmed_at: datetime | None = None
        self._confirmed_mono: float | None = None
        self._read_failed = False

    @property
    def confirmed_at(self) -> datetime | None:
        """Wall-clock time of the last successful read (display only; staleness is monotonic)."""
        return self._confirmed_at

    @property
    def max_staleness(self) -> timedelta:
        return self._settings.max_staleness

    def apply_snapshot(self, rows: Mapping[str, bool]) -> None:
        """A successful full read of the ``kill_switch`` table: the only way to recover."""
        self._active = frozenset(scope for scope, active in rows.items() if active)
        self._confirmed_at = self._clock.now()
        self._confirmed_mono = self._monotonic()
        self._read_failed = False

    def mark_read_failed(self) -> None:
        self._read_failed = True

    @property
    def confirmed(self) -> bool:
        if self._read_failed or self._confirmed_mono is None:
            return False
        age = self._monotonic() - self._confirmed_mono
        if age < 0:  # a monotonic clock never goes back: fail closed
            return False
        return age <= self._settings.max_staleness.total_seconds()

    def snapshot(self) -> KillSwitchSnapshot:
        """The state now (staleness evaluated now, fail closed), frozen."""
        return KillSwitchSnapshot(confirmed=self.confirmed, active=self._active)

    def decision(self, service_id: uuid.UUID | None = None) -> KillSwitchDecision:
        """Whether agent activity for ``service_id`` (``None`` = any/global) is blocked."""
        return self.snapshot().decision(service_id)
