"""Bounds the audit events written for rejected, unauthenticated requests (FR-035; security
review H1, M2).

A rejection of an unauthenticated caller (a wrong webhook token, a forged Mattermost callback) is
audited, but a flood of them must neither grow the audit table nor hold the global audit-chain
lock (``AuditEventStore.append``) long enough to delay a kill-switch change (FR-017). Per replica
and per fixed one-minute window, ``AuditFloodLimiter.admit``:

1. writes the first rejection of each ``key`` (e.g. caller network and reason) - ``WRITE``;
2. drops a repeated ``key`` in the same window - ``DUPLICATE``;
3. once ``cap`` events were written in the window, drops every further rejection - ``CAPPED`` -
   and counts it, so the first admitted call of a later window also returns a ``FloodSummary``
   (how many were dropped by the cap) for one summary audit event.

Dropped rejections are counted in the ``roottrail.audit.rejections_suppressed`` metric
(attributes ``stream`` and ``verdict``). The state is O(cap): the keys of one window only, reset
when the window rolls over, so it cannot be grown by many distinct callers.
"""

from collections.abc import Hashable
from dataclasses import dataclass
from datetime import datetime, timedelta
from enum import StrEnum
from typing import Final

from opentelemetry import metrics
from opentelemetry.metrics import Meter

from roottrail_domain.clock import Clock, SystemClock

__all__ = [
    "DEFAULT_REJECTION_AUDIT_CAP",
    "REJECTION_AUDIT_WINDOW",
    "AuditFloodLimiter",
    "FloodDecision",
    "FloodSummary",
    "FloodVerdict",
]

REJECTION_AUDIT_WINDOW: Final = timedelta(minutes=1)
DEFAULT_REJECTION_AUDIT_CAP: Final = 60
"""Rejection audit events per replica, stream and minute (one per second on average)."""


class FloodVerdict(StrEnum):
    WRITE = "WRITE"
    DUPLICATE = "DUPLICATE"
    CAPPED = "CAPPED"


@dataclass(frozen=True, slots=True)
class FloodSummary:
    """Rejections dropped by the cap in the window starting at ``window_start``."""

    window_start: datetime
    suppressed: int


@dataclass(frozen=True, slots=True)
class FloodDecision:
    verdict: FloodVerdict
    summary: FloodSummary | None = None
    """Set once, on the first rejection after a window in which the cap dropped some."""

    @property
    def write(self) -> bool:
        return self.verdict is FloodVerdict.WRITE


class AuditFloodLimiter:
    def __init__(
        self,
        stream: str,
        *,
        cap: int = DEFAULT_REJECTION_AUDIT_CAP,
        window: timedelta = REJECTION_AUDIT_WINDOW,
        clock: Clock | None = None,
        meter: Meter | None = None,
    ) -> None:
        if cap < 1 or window <= timedelta(0):
            msg = "the cap must be at least 1 and the window positive"
            raise ValueError(msg)
        self._stream = stream
        self._cap = cap
        self._window = window
        self._clock = clock or SystemClock()
        self._window_start: datetime | None = None
        self._keys: set[Hashable] = set()
        self._capped = 0
        self._suppressed = (meter or metrics.get_meter("roottrail_safety")).create_counter(
            "roottrail.audit.rejections_suppressed",
            unit="{rejection}",
            description="Rejected requests not audited individually (duplicate or over the cap)",
        )

    @property
    def tracked_keys(self) -> int:
        """Keys remembered for the current window (at most ``cap``)."""
        return len(self._keys)

    def admit(self, key: Hashable) -> FloodDecision:
        """Whether the rejection identified by ``key`` is audited; never awaits."""
        now = self._clock.now()
        summary: FloodSummary | None = None
        if self._window_start is None or now - self._window_start >= self._window:
            if self._window_start is not None and self._capped:
                summary = FloodSummary(self._window_start, self._capped)
            self._window_start = now
            self._keys.clear()
            self._capped = 0
        if key in self._keys:
            self._count(FloodVerdict.DUPLICATE)
            return FloodDecision(FloodVerdict.DUPLICATE, summary)
        if len(self._keys) >= self._cap:
            self._capped += 1
            self._count(FloodVerdict.CAPPED)
            return FloodDecision(FloodVerdict.CAPPED, summary)
        self._keys.add(key)
        return FloodDecision(FloodVerdict.WRITE, summary)

    def forget(self, key: Hashable) -> None:
        """Undo a ``WRITE`` whose audit append failed, so the next rejection writes again."""
        self._keys.discard(key)

    def _count(self, verdict: FloodVerdict) -> None:
        self._suppressed.add(1, {"stream": self._stream, "verdict": verdict.value})
