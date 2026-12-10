"""Read/write ports over services, investigations and alerts (implemented with SQLAlchemy)."""

from collections.abc import Sequence
from datetime import datetime
from typing import Protocol
from uuid import UUID

from roottrail_domain.model import (
    AlertSummary,
    InvestigationStatus,
    InvestigationSummary,
    ServiceSnapshot,
)


class ServiceCatalog(Protocol):
    """Onboarded services and their configuration in force."""

    async def get(self, service_id: UUID) -> ServiceSnapshot | None:
        """The service with this id, or `None`."""
        ...

    async def get_by_key(self, key: str) -> ServiceSnapshot | None:
        """The service with this `Service.key`, or `None`."""
        ...

    async def list_services(self) -> Sequence[ServiceSnapshot]:
        """All services, ordered by key."""
        ...


class InvestigationRepository(Protocol):
    """Investigation state; the pipeline changes status only through `transition`."""

    async def get(self, investigation_id: UUID) -> InvestigationSummary | None:
        """The investigation, or `None` if it does not exist."""
        ...

    async def transition(
        self,
        investigation_id: UUID,
        expected: InvestigationStatus,
        target: InvestigationStatus,
        at: datetime,
    ) -> bool:
        """Compare-and-set `status` from `expected` to `target` (state machine checked by callers
        with `InvestigationStatus.can_transition_to`); `False` if the row was not in `expected`."""
        ...


class AlertRepository(Protocol):
    """Alerts of an investigation and unrouted alerts."""

    async def get(self, alert_id: UUID) -> AlertSummary | None:
        """The alert, or `None`."""
        ...

    async def list_for_investigation(self, investigation_id: UUID) -> Sequence[AlertSummary]:
        """Member alerts of an investigation, ordered by `first_received_at`."""
        ...
