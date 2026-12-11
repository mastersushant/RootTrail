"""In-memory stand-ins for the ports delivery consumes (tests and the eval harness only)."""

import uuid
from collections.abc import Iterable, Sequence
from datetime import datetime

from roottrail_delivery.delivery_service import DeliveryAttemptRecord
from roottrail_domain.model import DeliveryStatus, ServiceSnapshot

__all__ = ["InMemoryDeliveryAttemptStore", "StaticServiceCatalog"]


class StaticServiceCatalog:
    """``ServiceCatalog`` over a fixed set of services."""

    def __init__(self, services: Iterable[ServiceSnapshot] = ()) -> None:
        self._by_id = {s.id: s for s in services}

    def put(self, service: ServiceSnapshot) -> None:
        self._by_id[service.id] = service

    async def get(self, service_id: uuid.UUID) -> ServiceSnapshot | None:
        return self._by_id.get(service_id)

    async def get_by_key(self, key: str) -> ServiceSnapshot | None:
        return next((s for s in self._by_id.values() if s.key == key), None)

    async def list_services(self) -> Sequence[ServiceSnapshot]:
        return sorted(self._by_id.values(), key=lambda s: s.key)


class InMemoryDeliveryAttemptStore:
    """``DeliveryAttemptStore`` over a list (insertion order = ``created_at`` order)."""

    def __init__(self) -> None:
        self.rows: list[DeliveryAttemptRecord] = []

    async def add(self, attempt: DeliveryAttemptRecord) -> None:
        key = (
            attempt.investigation_id,
            attempt.rca_version,
            attempt.channel_ref,
            attempt.attempt_no,
        )
        if any(
            (r.investigation_id, r.rca_version, r.channel_ref, r.attempt_no) == key
            for r in self.rows
        ):
            msg = "duplicate delivery attempt"
            raise ValueError(msg)
        self.rows.append(attempt)

    async def save(self, attempt: DeliveryAttemptRecord) -> None:
        for i, row in enumerate(self.rows):
            if row.id == attempt.id:
                self.rows[i] = attempt
                return
        msg = "unknown delivery attempt"
        raise KeyError(msg)

    def for_investigation(self, investigation_id: uuid.UUID) -> list[DeliveryAttemptRecord]:
        return [r for r in self.rows if r.investigation_id == investigation_id]

    async def latest(self, investigation_id: uuid.UUID) -> DeliveryAttemptRecord | None:
        rows = self.for_investigation(investigation_id)
        return rows[-1] if rows else None

    async def last_delivered(self, investigation_id: uuid.UUID) -> DeliveryAttemptRecord | None:
        rows = [
            r
            for r in self.for_investigation(investigation_id)
            if r.status is DeliveryStatus.DELIVERED
        ]
        return rows[-1] if rows else None

    async def claim_due(self, now: datetime, limit: int) -> Sequence[DeliveryAttemptRecord]:
        due = [
            r
            for r in self.rows
            if r.status in {DeliveryStatus.PENDING, DeliveryStatus.FAILED}
            and r.next_attempt_at is not None
            and r.next_attempt_at <= now
        ]
        due.sort(key=lambda r: r.next_attempt_at or now)
        claimed = due[:limit]
        for row in claimed:
            await self.save(row.model_copy(update={"next_attempt_at": None}))
        return [r.model_copy(update={"next_attempt_at": None}) for r in claimed]
