"""The SHADOW -> ASSIST accuracy gate of a service (FR-044) and its waiver port (FR-045).

The gate is met when the service's graded shadow-mode RCAs within the look-back number at least
`min_graded` and their top-1 accuracy is at least `min_top1_accuracy` (`ShadowAccuracySource`,
the published KPI definition: UNVERIFIED - partial and assist-mode RCAs do not count). The figures
are computed from stored grades at every call, never cached.

An `ACTIVE` assist-gate waiver (FR-045) also allows SHADOW -> ASSIST while the gate is not met.
Waivers are stored and approved by `assist_gate_waiver_service.py` (T150b); this module only reads
them through the `AssistGateWaiverLookup` port, whose default (`NoWaivers`) reports none.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime
from decimal import Decimal
from typing import Protocol

from roottrail_domain.clock import Clock
from roottrail_domain.model import AssistGateWaiverStatus
from roottrail_domain.ports import ShadowAccuracySource
from roottrail_investigation.catalog.assist_gate_settings import AssistGateThresholds
from roottrail_safety.trace import GateFigures

__all__ = [
    "AssistGate",
    "AssistGateStatus",
    "AssistGateWaiverLookup",
    "AssistGateWaiverView",
    "NoWaivers",
    "WaiverApprovalView",
]


@dataclass(frozen=True, slots=True)
class WaiverApprovalView:
    """One entry of data-model.md `AssistGateWaiver.approvals` (reason already redacted)."""

    subject: str
    group: str
    reason: str
    at: datetime


@dataclass(frozen=True, slots=True)
class AssistGateWaiverView:
    """The service's current waiver as the gate and `GET .../assist-gate` show it."""

    id: uuid.UUID
    status: AssistGateWaiverStatus
    approvals: tuple[WaiverApprovalView, ...]
    requested_at: datetime
    activated_at: datetime | None = None
    expires_at: datetime | None = None
    gate_figures: GateFigures | None = None
    """The gate figures stored when the waiver became `ACTIVE`; `None` while pending."""
    cancels_at: datetime | None = None
    """While `PENDING_APPROVAL`: `requested_at` + `pending-timeout-days`; `None` otherwise."""

    def active_at(self, at: datetime) -> bool:
        return (
            self.status is AssistGateWaiverStatus.ACTIVE
            and self.expires_at is not None
            and at < self.expires_at
        )


class AssistGateWaiverLookup(Protocol):
    """Port to the stored assist-gate waivers (implemented in T150b)."""

    async def current_waiver(self, service_id: uuid.UUID) -> AssistGateWaiverView | None:
        """The service's `ACTIVE` waiver, else its `PENDING_APPROVAL` waiver, else `None`
        (`EXPIRED`, `SUPERSEDED` and `CANCELLED` waivers are never returned)."""
        ...


class NoWaivers:
    """Default `AssistGateWaiverLookup`: no waiver for any service."""

    async def current_waiver(self, service_id: uuid.UUID) -> AssistGateWaiverView | None:
        del service_id
        return None


@dataclass(frozen=True, slots=True)
class AssistGateStatus:
    """contracts/openapi.yaml `AssistGateStatus` of one service at `computed_at`."""

    met: bool
    top1_accuracy: Decimal | None
    graded_count: int
    required_top1_accuracy: Decimal
    required_graded: int
    lookback_days: int
    computed_at: datetime
    waiver: AssistGateWaiverView | None = None

    @property
    def waiver_active(self) -> bool:
        return self.waiver is not None and self.waiver.active_at(self.computed_at)

    @property
    def allows_assist(self) -> bool:
        """SHADOW -> ASSIST may be applied: the gate is met or an `ACTIVE` waiver covers it."""
        return self.met or self.waiver_active

    def figures(self) -> GateFigures:
        """The audited gate figures (metadata only)."""
        return GateFigures(
            top1_accuracy=self.top1_accuracy,
            graded_count=self.graded_count,
            required_top1_accuracy=self.required_top1_accuracy,
            required_graded=self.required_graded,
            lookback_days=self.lookback_days,
        )


class AssistGate:
    def __init__(
        self,
        accuracy: ShadowAccuracySource,
        thresholds: AssistGateThresholds,
        clock: Clock,
        waivers: AssistGateWaiverLookup | None = None,
    ) -> None:
        self._accuracy = accuracy
        self._thresholds = thresholds
        self._clock = clock
        self._waivers: AssistGateWaiverLookup = waivers if waivers is not None else NoWaivers()

    @property
    def thresholds(self) -> AssistGateThresholds:
        return self._thresholds

    def use_waivers(self, waivers: AssistGateWaiverLookup) -> None:
        """Wire the stored waivers (T150b) after construction."""
        self._waivers = waivers

    async def status(self, service_id: uuid.UUID) -> AssistGateStatus:
        """The gate of `service_id` now, from stored grades, with its current waiver."""
        now = self._clock.now()
        t = self._thresholds
        accuracy = await self._accuracy.shadow_accuracy(service_id, t.lookback_days, now)
        met = (
            accuracy.graded_count >= t.min_graded
            and accuracy.top1_accuracy is not None
            and accuracy.top1_accuracy >= t.min_top1_accuracy
        )
        return AssistGateStatus(
            met=met,
            top1_accuracy=accuracy.top1_accuracy,
            graded_count=accuracy.graded_count,
            required_top1_accuracy=t.min_top1_accuracy,
            required_graded=t.min_graded,
            lookback_days=t.lookback_days,
            computed_at=now,
            waiver=await self._waivers.current_waiver(service_id),
        )
