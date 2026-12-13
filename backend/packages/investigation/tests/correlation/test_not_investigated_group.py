"""T111 / T111a: stopped and capped alert groups become `NOT_INVESTIGATED` investigations.

Inside the advisory-locked intake transaction, the first new alert of an onboarded service opens
its group: with the kill switch active or unconfirmed (`stopped`, T106) the group is `STOPPED`;
with `Service.max_investigations_per_hour` investigations already queued in the rolling hour it is
`CAPPED` (FR-041); otherwise it is queued. A stopped or capped group gets an investigation created
in `RECEIVED` and moved straight to `NOT_INVESTIGATED` with its reason, never queued; later alerts
of the group join it with the same disposition (FR-017, FR-038, FR-041, US7-2, US7-7). The SQL
store is exercised against Postgres by the app's webhook-hardening test.
"""

from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Final
from uuid import UUID

import pytest

from roottrail_domain.model import (
    AlertMembership,
    AlertStatus,
    IntakeDisposition,
    NotInvestigatedReason,
    Severity,
)
from roottrail_investigation.correlation import (
    HOURLY_CAP_WINDOW,
    AlertGrouper,
    CurrentGroup,
    HourlyCap,
    NewAlert,
    NewInvestigation,
    OpenAlert,
)

T0: Final = datetime(2026, 12, 10, 9, 0, tzinfo=UTC)
PODINFO: Final = UUID("00000000-0000-7000-8000-0000000000aa")
CHECKOUT: Final = UUID("00000000-0000-7000-8000-0000000000bb")


@dataclass
class GroupingStore:
    """The grouping half of `AlertStore`: investigations and the hourly cap."""

    max_per_hour: int = 20
    investigations: dict[UUID, NewInvestigation] = field(
        default_factory=dict[UUID, NewInvestigation]
    )
    joined: list[UUID] = field(default_factory=list[UUID])
    cap_queries: int = 0

    async def hourly_cap(self, service_id: UUID, since: datetime) -> HourlyCap:
        self.cap_queries += 1
        started = sum(
            1
            for i in self.investigations.values()
            if i.service_id == service_id and i.queued_at is not None and i.queued_at > since
        )
        return HourlyCap(self.max_per_hour, started)

    async def insert_investigation(self, investigation: NewInvestigation) -> None:
        self.investigations[investigation.id] = investigation

    async def join_investigation(
        self, investigation_id: UUID, *, severity_rank: int, starts_at: datetime
    ) -> None:
        del severity_rank, starts_at
        self.joined.append(investigation_id)

    async def current_group(self, service_id: UUID, now: datetime) -> CurrentGroup | None:
        """No earlier group is open: each batch here opens its own (windows: test_deduplicator)."""
        del service_id, now
        return None

    async def mark_auto_resolved(self, investigation_id: UUID) -> bool:
        del investigation_id
        return False

    # Dedup half, unused by the grouper.
    async def lock_service(self, service_id: UUID | None) -> None: ...

    async def close_expired(self, alert_key: str, now: datetime) -> None: ...

    async def find_open_alert(self, alert_key: str) -> OpenAlert | None:
        return None

    async def find_closed_alert(self, alert_key: str) -> OpenAlert | None:
        return None

    async def record_repeat(
        self,
        alert_id: UUID,
        *,
        status: AlertStatus,
        ends_at: datetime | None,
        seen_at: datetime | None,
        count: bool,
        close: bool = False,
    ) -> None: ...

    async def insert_alert(self, alert: NewAlert) -> None: ...

    async def notify_queued(self) -> None: ...

    def queued(self, service_id: UUID, at: datetime) -> None:
        """An investigation queued earlier (outside the batch under test)."""
        investigation_id = UUID(int=len(self.investigations) + 1)
        self.investigations[investigation_id] = NewInvestigation(
            id=investigation_id,
            service_id=service_id,
            severity_rank=1,
            group_opened_at=at,
            first_alert_at=at,
            queued_at=at,
        )


async def test_stopped_group_is_not_investigated_and_never_queued() -> None:
    store = GroupingStore()
    batch = AlertGrouper().new_batch(T0)

    first = await batch.place(store, PODINFO, Severity.CRITICAL, T0, stopped=True)
    second = await batch.place(store, PODINFO, Severity.WARNING, T0, stopped=True)

    assert first.disposition is IntakeDisposition.STOPPED
    assert (first.membership, first.opened, first.queued) == (AlertMembership.PRIMARY, True, False)
    assert second.investigation_id == first.investigation_id
    assert second.disposition is IntakeDisposition.STOPPED
    assert second.membership is AlertMembership.CORRELATED
    assert store.joined == [first.investigation_id]
    investigation = store.investigations[first.investigation_id]
    assert investigation.not_investigated_reason is NotInvestigatedReason.STOPPED
    assert investigation.queued_at is None
    assert batch.opened_any
    assert not batch.queued_any, "nothing to wake the workers for"
    assert store.cap_queries == 0, "the kill switch wins; the cap is not consulted"


async def test_hourly_cap_reached_gives_a_capped_group() -> None:
    store = GroupingStore(max_per_hour=2)
    store.queued(PODINFO, T0 - timedelta(minutes=50))
    store.queued(PODINFO, T0 - timedelta(minutes=10))
    batch = AlertGrouper().new_batch(T0)

    capped = await batch.place(store, PODINFO, Severity.HIGH, T0)
    joined = await batch.place(store, PODINFO, Severity.CRITICAL, T0)
    other = await batch.place(store, CHECKOUT, Severity.HIGH, T0)

    assert capped.disposition is IntakeDisposition.CAPPED
    assert not capped.queued
    assert (joined.investigation_id, joined.disposition) == (
        capped.investigation_id,
        IntakeDisposition.CAPPED,
    )
    investigation = store.investigations[capped.investigation_id]
    assert investigation.not_investigated_reason is NotInvestigatedReason.CAPPED
    assert investigation.queued_at is None
    # The cap is per service: another service of the same notification is queued.
    assert other.disposition is IntakeDisposition.INVESTIGATED
    assert other.queued
    assert store.investigations[other.investigation_id].queued_at == T0
    assert batch.queued_any


async def test_cap_counts_only_queued_investigations_in_the_rolling_hour() -> None:
    store = GroupingStore(max_per_hour=2)
    store.queued(PODINFO, T0 - HOURLY_CAP_WINDOW)  # just outside the window
    store.queued(PODINFO, T0 - timedelta(minutes=5))
    stopped = (
        await AlertGrouper().new_batch(T0).place(store, PODINFO, Severity.HIGH, T0, stopped=True)
    )
    assert stopped.disposition is IntakeDisposition.STOPPED  # NOT_INVESTIGATED: never counts

    second = await AlertGrouper().new_batch(T0).place(store, PODINFO, Severity.HIGH, T0)
    third = await AlertGrouper().new_batch(T0).place(store, PODINFO, Severity.HIGH, T0)

    assert second.disposition is IntakeDisposition.INVESTIGATED
    assert third.disposition is IntakeDisposition.CAPPED


def test_an_investigation_is_either_queued_or_not_investigated() -> None:
    def new(queued_at: datetime | None, reason: NotInvestigatedReason | None) -> None:
        NewInvestigation(PODINFO, PODINFO, 1, T0, T0, queued_at, reason)

    with pytest.raises(ValueError, match="either queued"):
        new(None, None)
    with pytest.raises(ValueError, match="either queued"):
        new(T0, NotInvestigatedReason.CAPPED)
