"""`GET /api/v1/audit-events`: the audit record, metadata only (FR-035, US7-3, SC-005, T116).

- `AUDITOR` (and platform operators) read every event.
- `OPERATOR` reads the events of the services it may see (`ServiceAccessPolicy` port): events
  targeting one of those services (configuration, posting mode, waivers), its per-service kill
  switch, or one of its investigations (external calls, grades, rejected callbacks). Global
  events (global kill switch, logins, webhook rejections, imports, retention) are not shown.
- `VIEWER` only: 403.

Newest first, keyset-paginated (`cursor` = opaque `nextCursor`, 100 per page). Filters:
`investigationId`, `action` (repeatable), `classification`, `from` (inclusive), `to` (exclusive).
The rows are read with the API's own role; nothing here writes `audit_event` (R21 contract 4).
"""

import base64
import binascii
import json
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
from roottrail_app.security.dependencies import Principal, require_role
from roottrail_domain.model import AuditClassification, Role, ServiceScope

__all__ = ["PAGE_SIZE", "AuditEventQuery", "AuditFilter", "router"]

router = APIRouter(prefix="/api/v1/audit-events", tags=["audit"])

PAGE_SIZE: Final = 100
MAX_CURSOR: Final = 200

_COLUMNS: Final = (
    "e.id, e.occurred_at, e.actor, e.action, e.target_type, e.target_id, e.investigation_id, "
    "e.classification, e.approved, e.before, e.after"
)
_SCOPED: Final = (
    "((e.target_type = 'service' AND e.target_id = ANY(CAST(:service_ids AS text[])))"
    " OR (e.target_type = 'kill_switch' AND e.target_id = ANY(CAST(:kill_switches AS text[])))"
    " OR (e.investigation_id IS NOT NULL AND EXISTS (SELECT 1 FROM roottrail.investigation i"
    " WHERE i.id = e.investigation_id AND i.service_id = ANY(CAST(:ids AS uuid[])))))"
)


@dataclass(frozen=True, slots=True)
class AuditFilter:
    investigation_id: UUID | None = None
    actions: tuple[str, ...] = ()
    classification: AuditClassification | None = None
    occurred_from: datetime | None = None
    occurred_to: datetime | None = None
    after: tuple[datetime, UUID] | None = None
    """Keyset position: events strictly older than `(occurred_at, id)`."""


class AuditEventQuery:
    """Reads `roottrail.audit_event` scoped to a `ServiceScope` (FR-040)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def page(
        self, scope: ServiceScope, where: AuditFilter, limit: int = PAGE_SIZE
    ) -> list[dict[str, Any]]:
        """Up to `limit + 1` rows, newest first (the extra row tells whether a next page exists)."""
        if not scope.all_services and not scope.service_ids:
            return []
        clauses: list[str] = []
        params: dict[str, Any] = {"limit": limit + 1}
        if not scope.all_services:
            ids = sorted(scope.service_ids)
            clauses.append(_SCOPED)
            params["ids"] = ids
            params["service_ids"] = [str(i) for i in ids]
            params["kill_switches"] = [f"SERVICE:{i}" for i in ids]
        if where.investigation_id is not None:
            clauses.append("e.investigation_id = :investigation_id")
            params["investigation_id"] = where.investigation_id
        if where.actions:
            clauses.append("e.action = ANY(CAST(:actions AS text[]))")
            params["actions"] = list(where.actions)
        if where.classification is not None:
            clauses.append("e.classification = :classification")
            params["classification"] = where.classification.value
        if where.occurred_from is not None:
            clauses.append("e.occurred_at >= :occurred_from")
            params["occurred_from"] = where.occurred_from
        if where.occurred_to is not None:
            clauses.append("e.occurred_at < :occurred_to")
            params["occurred_to"] = where.occurred_to
        if where.after is not None:
            clauses.append("(e.occurred_at, e.id) < (:after_at, :after_id)")
            params["after_at"], params["after_id"] = where.after
        condition = " WHERE " + " AND ".join(clauses) if clauses else ""
        sql = text(
            f"SELECT {_COLUMNS} FROM roottrail.audit_event e{condition} "  # noqa: S608 - constant
            "ORDER BY e.occurred_at DESC, e.id DESC LIMIT :limit"
        )
        async with self._engine.connect() as conn:
            result = await conn.execute(sql, params)
            return [dict(row) for row in result.mappings()]


class AuditUnavailableError(ProblemError):
    def __init__(self) -> None:
        super().__init__(HTTPStatus.SERVICE_UNAVAILABLE, "The audit record is unavailable.")


class InvalidCursorError(ProblemError):
    def __init__(self) -> None:
        super().__init__(
            HTTPStatus.BAD_REQUEST,
            "The cursor is not valid; start again without it.",
            problem_type="invalid-cursor",
            title="Bad request",
        )


async def audit_query(request: Request) -> AuditEventQuery:
    query: object = getattr(request.app.state, "audit_events", None)
    if not isinstance(query, AuditEventQuery):
        raise AuditUnavailableError
    return query


AuditQueryDep = Annotated[AuditEventQuery, Depends(audit_query)]
ReaderDep = Annotated[Principal, Depends(require_role(Role.OPERATOR, Role.AUDITOR))]


def encode_cursor(occurred_at: datetime, event_id: UUID) -> str:
    raw = json.dumps([occurred_at.isoformat(), str(event_id)]).encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    if len(cursor) > MAX_CURSOR:
        raise InvalidCursorError
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4))
        at, event_id = json.loads(raw)
        position = (datetime.fromisoformat(str(at)), UUID(str(event_id)))
    except (binascii.Error, ValueError, TypeError) as exc:
        raise InvalidCursorError from exc
    if position[0].tzinfo is None:
        raise InvalidCursorError
    return position


def to_json(row: dict[str, Any]) -> dict[str, Any]:
    investigation_id = row["investigation_id"]
    return {
        "id": str(row["id"]),
        "occurredAt": row["occurred_at"].isoformat(),
        "actor": row["actor"],
        "action": row["action"],
        "targetType": row["target_type"],
        "targetId": row["target_id"],
        "investigationId": str(investigation_id) if investigation_id is not None else None,
        "classification": row["classification"],
        "approved": row["approved"],
        "before": row["before"],
        "after": row["after"],
    }


_AUDIT_EVENT_SCHEMA: Final[dict[str, Any]] = {
    "type": "object",
    "properties": {
        "id": {"type": "string", "format": "uuid"},
        "occurredAt": {"type": "string", "format": "date-time"},
        "actor": {"type": "string"},
        "action": {"type": "string"},
        "targetType": {"type": "string"},
        "targetId": {"type": "string"},
        "investigationId": {"type": ["string", "null"], "format": "uuid"},
        "classification": {"type": ["string", "null"], "enum": ["READ", "WRITE", "BLOCKED", None]},
        "approved": {"type": ["boolean", "null"]},
        "before": {"type": ["object", "null"]},
        "after": {"type": ["object", "null"]},
    },
}


@router.get(
    "",
    summary="Audit record, incl. every external call classified READ/WRITE/BLOCKED (US7-3, SC-005)"
    " - OPERATOR",
    description="Audit events are retained for the configured audit retention (default 7 years,"
    " FR-035), independently of the 1-year retention of traces, evidence, grades and RCAs; they"
    " carry metadata only.",
    response_model=None,
    responses={
        200: {
            "description": "OK",
            "content": {
                "application/json": {
                    "schema": {
                        "type": "object",
                        "properties": {
                            "items": {"type": "array", "items": _AUDIT_EVENT_SCHEMA},
                            "nextCursor": {"type": ["string", "null"]},
                        },
                    }
                }
            },
        },
        **problem_responses(
            {
                400: "Invalid cursor or filter",
                401: None,
                403: "Neither OPERATOR nor AUDITOR",
                503: "The audit record is unavailable",
            }
        ),
    },
)
async def list_audit_events(
    principal: ReaderDep,
    scope: VisibleServicesDep,
    query: AuditQueryDep,
    investigation_id: Annotated[UUID | None, Query(alias="investigationId")] = None,
    action: Annotated[list[str] | None, Query()] = None,
    classification: Annotated[AuditClassification | None, Query()] = None,
    occurred_from: Annotated[datetime | None, Query(alias="from")] = None,
    occurred_to: Annotated[datetime | None, Query(alias="to")] = None,
    cursor: Annotated[str | None, Query()] = None,
) -> JSONResponse:
    del principal
    where = AuditFilter(
        investigation_id=investigation_id,
        actions=tuple(action or ()),
        classification=classification,
        occurred_from=occurred_from,
        occurred_to=occurred_to,
        after=decode_cursor(cursor) if cursor else None,
    )
    rows = await query.page(scope, where)
    page = rows[:PAGE_SIZE]
    next_cursor = (
        encode_cursor(page[-1]["occurred_at"], page[-1]["id"]) if len(rows) > PAGE_SIZE else None
    )
    return JSONResponse({"items": [to_json(r) for r in page], "nextCursor": next_cursor})
