"""Initial alert grouping (R4; correlation windows and late members are added in US5 by T159).

All grouping of a service runs inside one intake transaction holding
`pg_advisory_xact_lock(service_lock_key(service_id))`, so concurrent webhook deliveries cannot
create duplicate groups; the hourly cap (T111) and the correlation windows (T159) reuse that lock.

For now a group is the set of *new* alerts of one service in one notification: the first opens a
`QUEUED` investigation (`PRIMARY`), the others join it (`CORRELATED`). The investigation's
`first_alert_at` is the earliest member `starts_at` and its `severity_rank` the most severe
member's, both updated when a member joins.
"""

import hashlib
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final
from uuid import UUID

from roottrail_domain.model import AlertMembership, Severity, new_id
from roottrail_investigation.correlation.alert_store import AlertStore, NewInvestigation

_LOCK_NAMESPACE: Final = b"roottrail:alert-group:"
_UNROUTED: Final = b"unrouted"


def service_lock_key(service_id: UUID | None) -> int:
    """The signed 64-bit advisory-lock key of a service's alert grouping (`None`: unrouted)."""
    suffix = service_id.bytes if service_id is not None else _UNROUTED
    digest = hashlib.sha256(_LOCK_NAMESPACE + suffix).digest()
    return int.from_bytes(digest[:8], "big", signed=True)


@dataclass(frozen=True, slots=True)
class Placement:
    """Where a new alert of an onboarded service goes."""

    investigation_id: UUID
    membership: AlertMembership
    opened: bool


@dataclass(slots=True)
class GroupingBatch:
    """The groups opened in one intake transaction."""

    received_at: datetime
    _open: dict[UUID, UUID] = field(default_factory=dict[UUID, UUID])

    @property
    def opened_any(self) -> bool:
        return bool(self._open)

    async def place(
        self, store: AlertStore, service_id: UUID, severity: Severity, starts_at: datetime
    ) -> Placement:
        """Open the service's group for this batch, or join it."""
        investigation_id = self._open.get(service_id)
        if investigation_id is not None:
            await store.join_investigation(
                investigation_id, severity_rank=severity.rank, starts_at=starts_at
            )
            return Placement(investigation_id, AlertMembership.CORRELATED, opened=False)
        investigation_id = new_id(self.received_at)
        await store.insert_investigation(
            NewInvestigation(
                id=investigation_id,
                service_id=service_id,
                severity_rank=severity.rank,
                group_opened_at=self.received_at,
                first_alert_at=starts_at,
                queued_at=self.received_at,
            )
        )
        self._open[service_id] = investigation_id
        return Placement(investigation_id, AlertMembership.PRIMARY, opened=True)


class AlertGrouper:
    def new_batch(self, received_at: datetime) -> GroupingBatch:
        return GroupingBatch(received_at=received_at)
