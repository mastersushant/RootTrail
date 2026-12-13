"""Alert grouping with per-service correlation windows (R4; T077, T111, T111a, T159).

All grouping of a service runs inside one intake transaction holding
`pg_advisory_xact_lock(service_lock_key(service_id))`, so concurrent webhook deliveries cannot
create duplicate groups; the hourly cap (T111) and the correlation windows (T159) use that lock.

Where a new alert of an onboarded service goes (`GroupingBatch.place`):

1. a group this batch (one notification) already opened for the service: it joins (`CORRELATED`)
   with that group's disposition, so one notification's group never splits;
2. otherwise the service's current group (`AlertStore.current_group`, window =
   `Service.correlation_window_s`):
   - `QUEUED` or `RUNNING`, opened within the window: it joins (`CORRELATED`, `INVESTIGATED`);
   - `NOT_INVESTIGATED` opened within the window: it joins a `CAPPED` group (the cap still
     holds), or a `STOPPED` group when the kill switch was blocked at its arrival too;
   - `REPORTING`, or `COMPLETED` within the window: a late member (`LATE`), attached without
     re-running (the worker's `RcaAmender` replies in the RCA thread, T160), unless its severity
     is higher than the group's, which opens a new investigation with
     `Investigation.follow_up_of` = that group;
3. otherwise it opens a new group (`PRIMARY`).

The kill-switch snapshot taken on arrival (`stopped`, T106) wins: a stopped alert never joins an
investigated, reporting or completed group; it joins the open `STOPPED` group or opens one. A new
group is `STOPPED` (stopped), else `CAPPED` when the service already has
`Service.max_investigations_per_hour` investigations queued in the rolling hour
(`HOURLY_CAP_WINDOW`; T111), else `INVESTIGATED` (enqueued `QUEUED`). A `STOPPED` or `CAPPED`
group gets an investigation created in `RECEIVED` and moved straight to `NOT_INVESTIGATED` with that
`not_investigated_reason`; it is never queued and does not count toward the cap (T111a).

`Investigation.first_alert_at` is the earliest member `starts_at` and `severity_rank` the most
severe member's; both are updated when a `CORRELATED` member joins (a late member never changes a
finished investigation). Alerts of services that are not onboarded never reach the grouper
(`NOT_ONBOARDED`, no investigation).
"""

import hashlib
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Final, Literal, overload
from uuid import UUID

from roottrail_domain.model import (
    AlertMembership,
    IntakeDisposition,
    InvestigationStatus,
    NotInvestigatedReason,
    Severity,
    new_id,
)
from roottrail_investigation.correlation.alert_store import (
    AlertStore,
    CurrentGroup,
    NewInvestigation,
)

HOURLY_CAP_WINDOW: Final = timedelta(hours=1)
"""The rolling window of `Service.max_investigations_per_hour` (FR-041)."""

_LOCK_NAMESPACE: Final = b"roottrail:alert-group:"
_UNROUTED: Final = b"unrouted"
_REASONS: Final = {
    IntakeDisposition.STOPPED: NotInvestigatedReason.STOPPED,
    IntakeDisposition.CAPPED: NotInvestigatedReason.CAPPED,
}
_OPEN: Final = frozenset({InvestigationStatus.QUEUED, InvestigationStatus.RUNNING})
_FINISHING: Final = frozenset({InvestigationStatus.REPORTING, InvestigationStatus.COMPLETED})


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
    follow_up_of: UUID | None = None

    @property
    def queued(self) -> bool:
        """This alert opened a group that was enqueued (counts toward caps, wakes workers)."""
        return self.opened and self.disposition is IntakeDisposition.INVESTIGATED


def _joined_disposition(group: CurrentGroup, *, stopped: bool) -> IntakeDisposition | None:
    """The disposition of a `CORRELATED` member of `group`, or `None` if it may not join."""
    if group.status in _OPEN:
        return None if stopped else IntakeDisposition.INVESTIGATED
    if group.status is InvestigationStatus.NOT_INVESTIGATED:
        if group.not_investigated_reason is NotInvestigatedReason.STOPPED and stopped:
            return IntakeDisposition.STOPPED
        if group.not_investigated_reason is NotInvestigatedReason.CAPPED and not stopped:
            return IntakeDisposition.CAPPED
    return None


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

    @overload
    async def place(
        self,
        store: AlertStore,
        service_id: UUID,
        severity: Severity,
        starts_at: datetime,
        *,
        stopped: bool = False,
        may_open: Literal[True] = True,
    ) -> Placement: ...

    @overload
    async def place(
        self,
        store: AlertStore,
        service_id: UUID,
        severity: Severity,
        starts_at: datetime,
        *,
        stopped: bool = False,
        may_open: bool,
    ) -> Placement | None: ...

    async def place(
        self,
        store: AlertStore,
        service_id: UUID,
        severity: Severity,
        starts_at: datetime,
        *,
        stopped: bool = False,
        may_open: bool = True,
    ) -> Placement | None:
        """Join or open the service's group (see the module docstring). `stopped`: the kill
        switch of the service (or the global one) was active or unconfirmed at arrival (T106).
        `may_open=False` (the source's flood guard is exhausted): `None` instead of opening a new
        group; joining one is still allowed."""
        opened = self._open.get(service_id)
        if opened is not None:
            investigation_id, disposition = opened
            await store.join_investigation(
                investigation_id, severity_rank=severity.rank, starts_at=starts_at
            )
            return Placement(
                investigation_id, AlertMembership.CORRELATED, opened=False, disposition=disposition
            )
        follow_up_of: UUID | None = None
        group = await store.current_group(service_id, self.received_at)
        if group is not None:
            joined = _joined_disposition(group, stopped=stopped)
            if joined is not None:
                await store.join_investigation(
                    group.investigation_id, severity_rank=severity.rank, starts_at=starts_at
                )
                return Placement(
                    group.investigation_id,
                    AlertMembership.CORRELATED,
                    opened=False,
                    disposition=joined,
                )
            if group.status in _FINISHING and not stopped:
                if severity.rank >= group.severity_rank:
                    return Placement(group.investigation_id, AlertMembership.LATE, opened=False)
                follow_up_of = group.investigation_id  # higher severity: a new investigation
        if not may_open and not stopped:
            return None
        return await self._open_group(
            store, service_id, severity, starts_at, stopped=stopped, follow_up_of=follow_up_of
        )

    async def _open_group(
        self,
        store: AlertStore,
        service_id: UUID,
        severity: Severity,
        starts_at: datetime,
        *,
        stopped: bool,
        follow_up_of: UUID | None,
    ) -> Placement:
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
                follow_up_of=follow_up_of,
            )
        )
        self._open[service_id] = (investigation_id, disposition)
        return Placement(
            investigation_id,
            AlertMembership.PRIMARY,
            opened=True,
            disposition=disposition,
            follow_up_of=follow_up_of,
        )


class AlertGrouper:
    def new_batch(self, received_at: datetime) -> GroupingBatch:
        return GroupingBatch(received_at=received_at)
