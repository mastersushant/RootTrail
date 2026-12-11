"""`GET /api/v1/alerts`: alerts including the not-investigated ones (T107; FR-003, US7-2).

Filtered by `disposition` (`INVESTIGATED`, `NOT_ONBOARDED` = "not investigated (service not
onboarded)", `STOPPED` = "not investigated (stopped)", `CAPPED`, `RATE_LIMITED`) and by the time
RootTrail first received the alert (`from` inclusive, `to` exclusive). Newest first, keyset
pagination (`nextCursor`, opaque), at most `PAGE_SIZE` per page.

Access (FR-040): only alerts of the caller's visible services (`ServiceAccessPolicy` port). Alerts
without a service (`NOT_ONBOARDED`, unrouted) belong to no owning group, so only callers who see
every service (e.g. AUDITOR, the platform-operator group, or any role before group scoping) see
them.

`autoTriaged` (SC-002): `false` for an alert that was not investigated; otherwise `true` once the
first RCA post (earliest `DELIVERED` delivery attempt) came before `acknowledgedAt` (or there is no
acknowledgement yet), `false` when the acknowledgement came first, `null` while neither happened.
"""

import base64
import binascii
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import datetime
from http import HTTPStatus
from typing import Annotated, Any, Final
from uuid import UUID

from fastapi import APIRouter, Depends, Query, Request
from fastapi.responses import JSONResponse
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.api.openapi import problem_responses
from roottrail_app.problem_details import ProblemError
from roottrail_app.security.access import VisibleServicesDep
from roottrail_app.security.dependencies import PrincipalDep
from roottrail_domain.model import IntakeDisposition, ServiceScope

__all__ = ["PAGE_SIZE", "AlertPage", "AlertQuery", "router"]

router = APIRouter(prefix="/api/v1/alerts", tags=["investigations"])

PAGE_SIZE: Final = 100

_SELECT: Final = (
    "SELECT a.id, a.source_type, a.name, s.key AS service, a.severity, a.labels, a.status, "
    "a.starts_at, a.ends_at, a.notification_count, a.membership, a.intake_disposition, "
    "a.investigation_id, a.source_url, a.acknowledged_at, a.ack_source, a.acknowledged_by, "
    "a.first_received_at, (SELECT min(d.delivered_at) FROM roottrail.delivery_attempt d "
    "WHERE d.investigation_id = a.investigation_id AND d.status = 'DELIVERED') AS posted_at "
    "FROM roottrail.alert a LEFT JOIN roottrail.service s ON s.id = a.service_id"
)

_ACK_SOURCES: Final = ["ALERTMANAGER_SILENCE", "MATTERMOST_ACKNOWLEDGE", "ROOTTRAIL_ACTION"]
_DISPOSITIONS: Final = [d.value for d in IntakeDisposition]
ALERT_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "format": "uuid"},
        "source": {"type": "string", "enum": ["ALERTMANAGER", "GRAFANA"]},
        "name": {"type": "string"},
        "service": {"type": ["string", "null"]},
        "severity": {"type": "string"},
        "labels": {"type": "object", "additionalProperties": {"type": "string"}},
        "status": {"type": "string", "enum": ["FIRING", "RESOLVED"]},
        "startsAt": {"type": "string", "format": "date-time"},
        "endsAt": {"type": ["string", "null"], "format": "date-time"},
        "notificationCount": {"type": "integer"},
        "membership": {"type": "string", "enum": ["PRIMARY", "CORRELATED", "LATE"]},
        "disposition": {"type": "string", "enum": _DISPOSITIONS},
        "investigationId": {"type": ["string", "null"], "format": "uuid"},
        "sourceUrl": {"type": "string", "format": "uri"},
        "acknowledgedAt": {"type": ["string", "null"], "format": "date-time"},
        "ackSource": {"oneOf": [{"type": "string", "enum": _ACK_SOURCES}, {"type": "null"}]},
        "acknowledgedBy": {"type": ["string", "null"]},
        "autoTriaged": {"type": ["boolean", "null"]},
    },
}
_PAGE_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "items": {"type": "array", "items": ALERT_SCHEMA},
        "nextCursor": {"type": ["string", "null"]},
    },
}


class InvalidCursorError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.BAD_REQUEST,
            "The cursor is not valid.",
            problem_type="invalid-request",
            title="Invalid request",
        )


class AlertsUnavailableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, "Alerts are unavailable.")


@dataclass(frozen=True, slots=True)
class AlertPage:
    items: list[dict[str, Any]]
    next_cursor: str | None


def encode_cursor(received_at: datetime, alert_id: UUID) -> str:
    raw = f"{received_at.isoformat()}|{alert_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        at, _, alert_id = raw.partition("|")
        received_at = datetime.fromisoformat(at)
        if received_at.tzinfo is None:
            raise ValueError
        return received_at, UUID(alert_id)
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise InvalidCursorError from None


class AlertQuery:
    """Reads `roottrail.alert` as `roottrail_app` (read-only)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def page(
        self,
        scope: ServiceScope,
        *,
        disposition: IntakeDisposition | None = None,
        received_from: datetime | None = None,
        received_to: datetime | None = None,
        cursor: str | None = None,
        limit: int = PAGE_SIZE,
    ) -> AlertPage:
        if not scope.all_services and not scope.service_ids:
            return AlertPage(items=[], next_cursor=None)
        where: list[str] = []
        params: dict[str, Any] = {"limit": limit + 1}
        if not scope.all_services:
            where.append("a.service_id = ANY(:ids)")
            params["ids"] = list(scope.service_ids)
        if disposition is not None:
            where.append("a.intake_disposition = :disposition")
            params["disposition"] = disposition.value
        if received_from is not None:
            where.append("a.first_received_at >= :received_from")
            params["received_from"] = received_from
        if received_to is not None:
            where.append("a.first_received_at < :received_to")
            params["received_to"] = received_to
        if cursor is not None:
            at, alert_id = decode_cursor(cursor)
            where.append("(a.first_received_at, a.id) < (:cursor_at, :cursor_id)")
            params["cursor_at"], params["cursor_id"] = at, alert_id
        statement = _SELECT
        if where:
            statement += " WHERE " + " AND ".join(where)
        statement += " ORDER BY a.first_received_at DESC, a.id DESC LIMIT :limit"
        async with self._engine.connect() as conn:
            rows = (await conn.execute(text(statement), params)).mappings().all()
        page = rows[:limit]
        next_cursor = None
        if len(rows) > limit:
            last = page[-1]
            next_cursor = encode_cursor(last["first_received_at"], last["id"])
        return AlertPage(items=[_to_json(dict(row)) for row in page], next_cursor=next_cursor)

    async def for_investigation(self, investigation_id: UUID) -> list[dict[str, Any]]:
        """The member alerts of one investigation (`InvestigationDetail.alerts`), oldest first;
        the caller has checked that the investigation is visible."""
        statement = _SELECT + " WHERE a.investigation_id = :id ORDER BY a.first_received_at, a.id"
        async with self._engine.connect() as conn:
            rows = (await conn.execute(text(statement), {"id": investigation_id})).mappings().all()
        return [_to_json(dict(row)) for row in rows]


def _iso(value: object) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _auto_triaged(row: dict[str, Any]) -> bool | None:
    if row["intake_disposition"] != IntakeDisposition.INVESTIGATED.value:
        return False
    posted: datetime | None = row["posted_at"]
    acknowledged: datetime | None = row["acknowledged_at"]
    if posted is not None and (acknowledged is None or posted < acknowledged):
        return True
    if acknowledged is not None:
        return False
    return None


def _labels(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    labels: Mapping[object, object] = value  # pyright: ignore[reportUnknownVariableType]
    return {str(k): str(v) for k, v in labels.items()}


def _to_json(row: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "id": str(row["id"]),
        "source": row["source_type"],
        "name": row["name"],
        "service": row["service"],
        "severity": row["severity"],
        "labels": _labels(row["labels"]),
        "status": row["status"],
        "startsAt": _iso(row["starts_at"]),
        "endsAt": _iso(row["ends_at"]),
        "notificationCount": int(row["notification_count"]),
        "disposition": row["intake_disposition"],
        "investigationId": (
            str(row["investigation_id"]) if row["investigation_id"] is not None else None
        ),
        "acknowledgedAt": _iso(row["acknowledged_at"]),
        "ackSource": row["ack_source"],
        "acknowledgedBy": row["acknowledged_by"],
        "autoTriaged": _auto_triaged(row),
    }
    if row["membership"] is not None:
        out["membership"] = row["membership"]
    if row["source_url"] is not None:
        out["sourceUrl"] = row["source_url"]
    return out


async def alert_query(request: Request) -> AlertQuery:
    query: object = getattr(request.app.state, "alerts", None)
    if not isinstance(query, AlertQuery):
        raise AlertsUnavailableError
    return query


AlertQueryDep = Annotated[AlertQuery, Depends(alert_query)]


@router.get(
    "",
    summary="Alerts including not-investigated ones (FR-003, US7-2, edge cases)",
    response_model=None,
    responses={
        200: {"description": "OK", "content": {"application/json": {"schema": _PAGE_SCHEMA}}},
        **problem_responses(
            {400: "Invalid cursor or filter", 401: None, 503: "Alerts are unavailable"}
        ),
    },
)
async def list_alerts(
    principal: PrincipalDep,
    scope: VisibleServicesDep,
    query: AlertQueryDep,
    disposition: Annotated[IntakeDisposition | None, Query()] = None,
    received_from: Annotated[datetime | None, Query(alias="from")] = None,
    received_to: Annotated[datetime | None, Query(alias="to")] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> JSONResponse:
    del principal  # authentication only; the scope filters the rows
    page = await query.page(
        scope,
        disposition=disposition,
        received_from=received_from,
        received_to=received_to,
        cursor=cursor,
    )
    return JSONResponse({"items": page.items, "nextCursor": page.next_cursor})
