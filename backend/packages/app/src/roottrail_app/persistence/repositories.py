"""`InvestigationRepository` and `AlertRepository` over `investigation` and `alert` (rev. 0003)."""

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_domain.model import (
    AlertMembership,
    AlertSourceType,
    AlertStatus,
    AlertSummary,
    IntakeDisposition,
    InvestigationStatus,
    InvestigationSummary,
    NotInvestigatedReason,
    Outcome,
    Severity,
    VerificationStatus,
)

__all__ = ["SqlAlertRepository", "SqlInvestigationRepository"]

_INVESTIGATION: Final = text(
    "SELECT id, service_id, status, outcome, not_investigated_reason, verification_status, "
    "severity_rank, group_opened_at, first_alert_at, queued_at, started_at, completed_at, "
    "follow_up_of FROM roottrail.investigation WHERE id = :id"
)
_TRANSITION: Final = text(
    "UPDATE roottrail.investigation SET status = :target, "
    "started_at = coalesce(started_at, :started_at) "
    "WHERE id = :id AND status = :expected RETURNING id"
)
_ALERT_COLUMNS: Final = (
    "id, alert_key, investigation_id, service_id, source_type, source_instance, name, severity, "
    "status, labels, annotations, starts_at, first_received_at, last_seen_at, membership, "
    "intake_disposition, acknowledged_at"
)
_ALERT: Final = text(
    f"SELECT {_ALERT_COLUMNS} FROM roottrail.alert WHERE id = :id"  # noqa: S608 - constant
)
_ALERTS_OF: Final = text(
    f"SELECT {_ALERT_COLUMNS} FROM roottrail.alert "  # noqa: S608 - constant columns
    "WHERE investigation_id = :id ORDER BY first_received_at, id"
)


class SqlInvestigationRepository:
    """Each call is its own transaction."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def get(self, investigation_id: UUID) -> InvestigationSummary | None:
        async with self._engine.connect() as conn:
            row = (await conn.execute(_INVESTIGATION, {"id": investigation_id})).mappings().first()
        if row is None:
            return None
        return InvestigationSummary(
            id=row["id"],
            service_id=row["service_id"],
            status=InvestigationStatus(row["status"]),
            outcome=Outcome(row["outcome"]) if row["outcome"] else None,
            not_investigated_reason=(
                NotInvestigatedReason(row["not_investigated_reason"])
                if row["not_investigated_reason"]
                else None
            ),
            verification_status=(
                VerificationStatus(row["verification_status"])
                if row["verification_status"]
                else None
            ),
            severity_rank=int(row["severity_rank"]),
            group_opened_at=row["group_opened_at"],
            first_alert_at=row["first_alert_at"],
            queued_at=row["queued_at"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            follow_up_of=row["follow_up_of"],
        )

    async def transition(
        self,
        investigation_id: UUID,
        expected: InvestigationStatus,
        target: InvestigationStatus,
        at: datetime,
    ) -> bool:
        async with self._engine.begin() as conn:
            result = await conn.execute(
                _TRANSITION,
                {
                    "id": investigation_id,
                    "expected": expected.value,
                    "target": target.value,
                    "started_at": at if target is InvestigationStatus.RUNNING else None,
                },
            )
            return result.first() is not None


class SqlAlertRepository:
    """Alerts with their (intake-redacted) labels and annotations; untrusted data (R2)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def get(self, alert_id: UUID) -> AlertSummary | None:
        async with self._engine.connect() as conn:
            row = (await conn.execute(_ALERT, {"id": alert_id})).mappings().first()
        return _alert(row) if row is not None else None

    async def list_for_investigation(self, investigation_id: UUID) -> Sequence[AlertSummary]:
        async with self._engine.connect() as conn:
            rows = (await conn.execute(_ALERTS_OF, {"id": investigation_id})).mappings().all()
        return [_alert(row) for row in rows]


def _string_map(value: object) -> dict[str, str]:
    loaded: object = json.loads(value) if isinstance(value, str) else value
    if not isinstance(loaded, dict):
        return {}
    return {str(k): str(v) for k, v in cast("dict[Any, Any]", loaded).items()}


def _alert(row: Mapping[Any, Any]) -> AlertSummary:
    return AlertSummary(
        id=row["id"],
        alert_key=str(row["alert_key"]).strip(),
        investigation_id=row["investigation_id"],
        service_id=row["service_id"],
        source_type=AlertSourceType(row["source_type"]),
        source_instance=row["source_instance"],
        name=row["name"],
        severity=Severity(row["severity"]),
        status=AlertStatus(row["status"]),
        labels=_string_map(row["labels"]),
        annotations=_string_map(row["annotations"]),
        starts_at=row["starts_at"],
        first_received_at=row["first_received_at"],
        last_seen_at=row["last_seen_at"],
        membership=AlertMembership(row["membership"]) if row["membership"] else None,
        intake_disposition=IntakeDisposition(row["intake_disposition"]),
        acknowledged_at=row["acknowledged_at"],
    )
