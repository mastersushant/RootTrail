"""Initial alert grouping (R4; correlation windows and late members are added in US5 by T159).

All grouping of a service runs inside one intake transaction holding
`pg_advisory_xact_lock(service_lock_key(service_id))`, so concurrent webhook deliveries cannot
create duplicate groups; the hourly cap (T111) and the correlation windows (T159) reuse that lock.

For now a group is the set of *new* alerts of one service in one notification: the first opens an
investigation (`PRIMARY`), the others join it (`CORRELATED`) with the same disposition. The
investigation's `first_alert_at` is the earliest member `starts_at` and its `severity_rank` the
most severe member's, both updated when a member joins.

What the opening alert's group becomes (FR-017, FR-038, FR-041, data-model.md state machine):

- `STOPPED`: the caller found the kill switch active or unconfirmed (`stopped=True`, T106);
- `CAPPED`: otherwise, the service already has `Service.max_investigations_per_hour` investigations
  queued in the rolling hour (`HOURLY_CAP_WINDOW`; T111);
- `INVESTIGATED`: otherwise; the investigation is enqueued (`QUEUED`).

A `STOPPED` or `CAPPED` group gets an investigation created in `RECEIVED` and moved straight to
`NOT_INVESTIGATED` with that `not_investigated_reason`; it is never queued, does not count toward
the cap, and its alerts are still recorded and correlated with that disposition (T111a). Alerts of
services that are not onboarded never reach the grouper (`NOT_ONBOARDED`, no investigation).
"""

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final
from uuid import UUID

from roottrail_domain.model import (
    AlertMembership,
    IntakeDisposition,
    NotInvestigatedReason,
    Severity,
    new_id,
)
from roottrail_investigation.correlation.alert_store import AlertStore, NewInvestigation

HOURLY_CAP_WINDOW: Final = timedelta(hours=1)
"""The rolling window of `Service.max_investigations_per_hour` (FR-041)."""

_LOCK_NAMESPACE: Final = b"roottrail:alert-group:"
_UNROUTED: Final = b"unrouted"
_REASONS: Final = {
    IntakeDisposition.STOPPED: NotInvestigatedReason.STOPPED,
    IntakeDisposition.CAPPED: NotInvestigatedReason.CAPPED,
}


def service_lock_key(service_id: UUID | None) -> int:
    """The signed 64-bit advisory-lock key of a service's alert grouping (`None`: unrouted)."""
    suffix = service_id.bytes if service_id is not None else _UNROUTED
    digest = hashlib.sha256(_LOCK_NAMESPACE + suffix).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


@dataclass(frozen=True, slots=True)
class Placement:
    """Where a new alert of an onboarded service goes, and its `Alert.intake_disposition`."""

    investigation_id: UUID
    membership: AlertMembership
    opened: bool
    disposition: IntakeDisposition = IntakeDisposition.INVESTIGATED
    """`INVESTIGATED` (a `QUEUED` group), `STOPPED` or `CAPPED` (a `NOT_INVESTIGATED` group)."""

    @property
    def queued(self) -> bool:
        """This alert opened a group that was enqueued (counts toward caps, wakes workers)."""
        return self.opened and self.disposition is IntakeDisposition.INVESTIGATED


@dataclass(slots=True)
class GroupingBatch:
    """The groups opened in one intake transaction."""

    received_at: datetime
    _open: dict[UUID, tuple[UUID, IntakeDisposition]] = field(
        default_factory=dict[UUID, tuple[UUID, IntakeDisposition]]
    )

    @property
    def opened_any(self) -> bool:
        return bool(self._open)

    @property
    def queued_any(self) -> bool:
        """Whether any group of this batch was enqueued (then `notify_queued`)."""
        return any(d is IntakeDisposition.INVESTIGATED for _, d in self._open.values())

    async def place(
        self,
        store: AlertStore,
        service_id: UUID,
        severity: Severity,
        starts_at: datetime,
        *,
        stopped: bool = False,
    ) -> Placement:
        """Open the service's group for this batch, or join it. `stopped`: the kill switch of the
        service (or the global one) is active or unconfirmed (T106)."""
        opened = self._open.get(service_id)
        if opened is not None:
            investigation_id, disposition = opened
            await store.join_investigation(
                investigation_id, severity_rank=severity.rank, starts_at=starts_at
            )
            return Placement(
                investigation_id, AlertMembership.CORRELATED, opened=False, disposition=disposition
            )
        if stopped:
            disposition = IntakeDisposition.STOPPED
        else:
            cap = await store.hourly_cap(service_id, self.received_at - HOURLY_CAP_WINDOW)
            disposition = (
                IntakeDisposition.CAPPED if cap.reached else IntakeDisposition.INVESTIGATED
            )
        reason = _REASONS.get(disposition)
        investigation_id = new_id(self.received_at)
        await store.insert_investigation(
            NewInvestigation(
                id=investigation_id,
                service_id=service_id,
                severity_rank=severity.rank,
                group_opened_at=self.received_at,
                first_alert_at=starts_at,
                queued_at=self.received_at if reason is None else None,
                not_investigated_reason=reason,
            )
        )
        self._open[service_id] = (investigation_id, disposition)
        return Placement(
            investigation_id, AlertMembership.PRIMARY, opened=True, disposition=disposition
        )


class AlertGrouper:
    def new_batch(self, received_at: datetime) -> GroupingBatch:
        return GroupingBatch(received_at=received_at)
