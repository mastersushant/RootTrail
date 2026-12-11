"""What deduplication and grouping need from storage, inside one intake transaction (R4).

`SqlAlertStore` implements it over the intake transaction's `AsyncSession`; tests use an in-memory
fake. Every method runs inside the caller's open transaction.
"""

from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Protocol
from uuid import UUID

from roottrail_domain.model import (
    AlertMembership,
    AlertSourceType,
    AlertStatus,
    IntakeDisposition,
    NotInvestigatedReason,
    Severity,
)


@dataclass(frozen=True, slots=True)
class OpenAlert:
    """An alert row inside the dedup scope of its `alert_key` (`dedup_open`)."""

    id: UUID
    investigation_id: UUID | None
    service_id: UUID | None
    intake_disposition: IntakeDisposition
    status: AlertStatus
    notification_count: int


@dataclass(frozen=True, slots=True)
class NewAlert:
    """A new `alert` row (labels, annotations, name and link already redacted)."""

    id: UUID
    alert_key: str
    source_type: AlertSourceType
    source_instance: str
    source_fingerprint: str
    investigation_id: UUID | None
    service_id: UUID | None
    name: str
    severity: Severity
    labels: Mapping[str, str]
    annotations: Mapping[str, str]
    status: AlertStatus
    starts_at: datetime
    ends_at: datetime | None
    received_at: datetime
    source_url: str | None
    membership: AlertMembership | None
    intake_disposition: IntakeDisposition


@dataclass(frozen=True, slots=True)
class NewInvestigation:
    """A new investigation of the intake transaction: enqueued (`QUEUED`, `queued_at` set), or,
    with a `not_investigated_reason`, created in `RECEIVED` and moved straight to
    `NOT_INVESTIGATED` without being queued (`queued_at` None; FR-017, FR-038, FR-041)."""

    id: UUID
    service_id: UUID
    severity_rank: int
    group_opened_at: datetime
    first_alert_at: datetime
    queued_at: datetime | None
    not_investigated_reason: NotInvestigatedReason | None = None

    def __post_init__(self) -> None:
        if (self.not_investigated_reason is None) == (self.queued_at is None):
            msg = "an investigation is either queued or not investigated (with its reason)"
            raise ValueError(msg)


@dataclass(frozen=True, slots=True)
class HourlyCap:
    """A service's hourly investigation cap (FR-041) and its use in the rolling hour."""

    max_per_hour: int
    started: int

    @property
    def reached(self) -> bool:
        return self.started >= self.max_per_hour


class AlertStore(Protocol):
    async def lock_service(self, service_id: UUID | None) -> None:
        """Take the transaction-scoped grouping lock of a service (`None`: unrouted alerts)."""
        ...

    async def find_open_alert(self, alert_key: str) -> OpenAlert | None:
        """The alert row of `alert_key` inside its dedup scope, locked for update, or `None`."""
        ...

    async def find_closed_alert(self, alert_key: str) -> OpenAlert | None:
        """The most recent alert row of `alert_key` whose dedup scope is closed, or `None`."""
        ...

    async def record_repeat(
        self,
        alert_id: UUID,
        *,
        status: AlertStatus,
        ends_at: datetime | None,
        seen_at: datetime | None,
        count: bool,
        close: bool = False,
    ) -> None:
        """Update a known alert: `status` and `ends_at`; with `seen_at` also `last_seen_at`; with
        `count` also `notification_count + 1`; with `close` also `dedup_open = false` (the key's
        dedup scope ends, so a later firing notification is a new alert)."""
        ...

    async def hourly_cap(self, service_id: UUID, since: datetime) -> HourlyCap:
        """`Service.max_investigations_per_hour` and the investigations of the service queued
        after `since` (`NOT_INVESTIGATED` ones never count). Called under the service's lock."""
        ...

    async def insert_investigation(self, investigation: NewInvestigation) -> None: ...

    async def join_investigation(
        self, investigation_id: UUID, *, severity_rank: int, starts_at: datetime
    ) -> None:
        """A member joined: `severity_rank = least(...)`, `first_alert_at = least(...)`."""
        ...

    async def insert_alert(self, alert: NewAlert) -> None: ...

    async def notify_queued(self) -> None:
        """Wake the workers (`NOTIFY`, delivered at commit)."""
        ...
