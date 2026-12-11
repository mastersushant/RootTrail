"""`AlertStore` over the intake transaction's `AsyncSession` (tables of revision 0003)."""

import json
from collections.abc import Sequence
from datetime import datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from roottrail_domain.model import AlertStatus, IntakeDisposition, InvestigationStatus
from roottrail_investigation.correlation.alert_grouper import service_lock_key
from roottrail_investigation.correlation.alert_store import (
    HourlyCap,
    NewAlert,
    NewInvestigation,
    OpenAlert,
)
from roottrail_investigation.queue.queue_repository import INVESTIGATION_QUEUED_CHANNEL

_LOCK: Final = text("SELECT pg_advisory_xact_lock(:key)")
_FIND_OPEN: Final = text(
    "SELECT id, investigation_id, service_id, intake_disposition, status, notification_count "
    "FROM roottrail.alert WHERE alert_key = :key AND dedup_open FOR UPDATE"
)
_FIND_CLOSED: Final = text(
    "SELECT id, investigation_id, service_id, intake_disposition, status, notification_count "
    "FROM roottrail.alert WHERE alert_key = :key AND NOT dedup_open "
    "ORDER BY first_received_at DESC, id DESC LIMIT 1"
)
_REPEAT: Final = text(
    "UPDATE roottrail.alert SET status = :status, ends_at = :ends_at, "
    "last_seen_at = coalesce(:seen_at, last_seen_at), "
    "notification_count = notification_count + :increment, "
    "dedup_open = dedup_open AND NOT :close WHERE id = :id"
)
_INSERT_INVESTIGATION: Final = text(
    "INSERT INTO roottrail.investigation (id, service_id, status, severity_rank, group_opened_at, "
    "first_alert_at, queued_at) VALUES (:id, :service_id, :status, :severity_rank, "
    ":group_opened_at, :first_alert_at, :queued_at)"
)
_NOT_INVESTIGATED: Final = text(
    "UPDATE roottrail.investigation SET status = :status, not_investigated_reason = :reason "
    "WHERE id = :id AND status = :received"
)
_HOURLY_CAP: Final = text(
    "SELECT s.max_investigations_per_hour, (SELECT count(*) FROM roottrail.investigation i "
    "WHERE i.service_id = s.id AND i.queued_at > :since) FROM roottrail.service s WHERE s.id = :id"
)
_JOIN: Final = text(
    "UPDATE roottrail.investigation SET severity_rank = least(severity_rank, :severity_rank), "
    "first_alert_at = least(first_alert_at, :starts_at) WHERE id = :id"
)
_INSERT_ALERT: Final = text(
    "INSERT INTO roottrail.alert (id, alert_key, source_type, source_instance, "
    "source_fingerprint, investigation_id, service_id, name, severity, severity_rank, labels, "
    "annotations, status, starts_at, ends_at, first_received_at, last_seen_at, source_url, "
    "membership, intake_disposition) VALUES (:id, :alert_key, :source_type, :source_instance, "
    ":source_fingerprint, :investigation_id, :service_id, :name, :severity, :severity_rank, "
    "CAST(:labels AS jsonb), CAST(:annotations AS jsonb), :status, :starts_at, :ends_at, "
    ":received_at, :received_at, :source_url, :membership, :intake_disposition)"
)
_NOTIFY: Final = text("SELECT pg_notify(:channel, '')")


class SqlAlertStore:
    def __init__(self, session: AsyncSession) -> None:
        self._session = session

    async def lock_service(self, service_id: UUID | None) -> None:
        await self._session.execute(_LOCK, {"key": service_lock_key(service_id)})

    async def find_open_alert(self, alert_key: str) -> OpenAlert | None:
        return _open_alert((await self._session.execute(_FIND_OPEN, {"key": alert_key})).first())

    async def find_closed_alert(self, alert_key: str) -> OpenAlert | None:
        return _open_alert((await self._session.execute(_FIND_CLOSED, {"key": alert_key})).first())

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
        await self._session.execute(
            _REPEAT,
            {
                "id": alert_id,
                "status": status.value,
                "ends_at": ends_at,
                "seen_at": seen_at,
                "increment": 1 if count else 0,
                "close": close,
            },
        )

    async def hourly_cap(self, service_id: UUID, since: datetime) -> HourlyCap:
        row = (await self._session.execute(_HOURLY_CAP, {"id": service_id, "since": since})).one()
        return HourlyCap(max_per_hour=int(row[0]), started=int(row[1]))

    async def insert_investigation(self, investigation: NewInvestigation) -> None:
        reason = investigation.not_investigated_reason
        await self._session.execute(
            _INSERT_INVESTIGATION,
            {
                "id": investigation.id,
                "service_id": investigation.service_id,
                "status": (
                    InvestigationStatus.QUEUED if reason is None else InvestigationStatus.RECEIVED
                ).value,
                "severity_rank": investigation.severity_rank,
                "group_opened_at": investigation.group_opened_at,
                "first_alert_at": investigation.first_alert_at,
                "queued_at": investigation.queued_at,
            },
        )
        if reason is not None:  # RECEIVED -> NOT_INVESTIGATED, never queued
            await self._session.execute(
                _NOT_INVESTIGATED,
                {
                    "id": investigation.id,
                    "status": InvestigationStatus.NOT_INVESTIGATED.value,
                    "reason": reason.value,
                    "received": InvestigationStatus.RECEIVED.value,
                },
            )

    async def join_investigation(
        self, investigation_id: UUID, *, severity_rank: int, starts_at: datetime
    ) -> None:
        await self._session.execute(
            _JOIN, {"id": investigation_id, "severity_rank": severity_rank, "starts_at": starts_at}
        )

    async def insert_alert(self, alert: NewAlert) -> None:
        await self._session.execute(
            _INSERT_ALERT,
            {
                "id": alert.id,
                "alert_key": alert.alert_key,
                "source_type": alert.source_type.value,
                "source_instance": alert.source_instance,
                "source_fingerprint": alert.source_fingerprint,
                "investigation_id": alert.investigation_id,
                "service_id": alert.service_id,
                "name": alert.name,
                "severity": alert.severity.value,
                "severity_rank": alert.severity.rank,
                "labels": json.dumps(dict(alert.labels), ensure_ascii=False),
                "annotations": json.dumps(dict(alert.annotations), ensure_ascii=False),
                "status": alert.status.value,
                "starts_at": alert.starts_at,
                "ends_at": alert.ends_at,
                "received_at": alert.received_at,
                "source_url": alert.source_url,
                "membership": alert.membership.value if alert.membership else None,
                "intake_disposition": alert.intake_disposition.value,
            },
        )

    async def notify_queued(self) -> None:
        await self._session.execute(_NOTIFY, {"channel": INVESTIGATION_QUEUED_CHANNEL})


def _open_alert(row: Sequence[Any] | None) -> OpenAlert | None:
    if row is None:
        return None
    return OpenAlert(
        id=row[0],
        investigation_id=row[1],
        service_id=row[2],
        intake_disposition=IntakeDisposition(row[3]),
        status=AlertStatus(row[4]),
        notification_count=int(row[5]),
    )
