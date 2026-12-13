"""`AmendmentStore` over `investigation`, `alert`, `rca_report` and `delivery_attempt` (T160).

Each call is its own transaction (role `roottrail_app`). `write_amendment` locks the investigation
row `FOR NO KEY UPDATE SKIP LOCKED`, which does not block the intake inserting `LATE` alerts (their
foreign-key check takes `KEY SHARE`), but serialises the amenders of the worker replicas.
"""

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from roottrail_domain.model import AlertStatus, Severity
from roottrail_investigation.correlation.rca_amendments import Amendment, LateAlert, amend_report

__all__ = ["SqlAmendmentStore"]

_UNCOVERED: Final = (
    "a.membership = 'LATE' AND NOT coalesce(r.rendered_json -> 'lateAlertIds', '[]'::jsonb) "
    "@> jsonb_build_array(a.id::text)"
)
_LATEST_REPORT: Final = (
    "SELECT r.version, r.rendered_json, r.rendered_markdown, r.outcome, r.summary, "
    "r.sources_checked, r.manual_next_steps, r.created_at FROM roottrail.rca_report r "
    "WHERE r.investigation_id = {id} ORDER BY r.version DESC LIMIT 1"
)
_LATEST_ATTEMPT: Final = (
    "SELECT d.rca_version, d.status FROM roottrail.delivery_attempt d "
    "WHERE d.investigation_id = {id} "
    "ORDER BY d.created_at DESC, d.rca_version DESC, d.attempt_no DESC LIMIT 1"
)
_PENDING: Final = text(
    "SELECT i.id FROM roottrail.investigation i "  # noqa: S608 - constant SQL fragments
    f"JOIN LATERAL ({_LATEST_REPORT.format(id='i.id')}) r ON true "
    f"JOIN LATERAL ({_LATEST_ATTEMPT.format(id='i.id')}) d ON d.status = 'DELIVERED' "
    "WHERE i.status = 'COMPLETED' AND i.completed_at > :since AND ("
    "(d.rca_version < r.version AND r.created_at < :settled) "
    "OR (d.rca_version = r.version AND ("
    "(i.auto_resolved AND NOT coalesce((r.rendered_json ->> 'autoResolved')::boolean, false)) "
    f"OR EXISTS (SELECT 1 FROM roottrail.alert a WHERE a.investigation_id = i.id AND {_UNCOVERED})"
    "))) ORDER BY i.completed_at, i.id LIMIT :limit"
)
_LOCK: Final = text(
    "SELECT auto_resolved FROM roottrail.investigation WHERE id = :id AND status = 'COMPLETED' "
    "FOR NO KEY UPDATE SKIP LOCKED"
)
_REPORT: Final = text(_LATEST_REPORT.format(id=":id"))
_ATTEMPT: Final = text(_LATEST_ATTEMPT.format(id=":id"))
_LATE: Final = text(
    "SELECT a.id, a.name, a.severity, a.status, a.starts_at FROM roottrail.alert a "  # noqa: S608
    f"JOIN LATERAL ({_LATEST_REPORT.format(id='a.investigation_id')}) r ON true "
    f"WHERE a.investigation_id = :id AND {_UNCOVERED} ORDER BY a.first_received_at, a.id"
)
_INSERT: Final = text(
    "INSERT INTO roottrail.rca_report (investigation_id, version, outcome, summary, "
    "rendered_markdown, rendered_json, sources_checked, manual_next_steps, created_at) VALUES ("
    ":investigation_id, :version, :outcome, CAST(:summary AS jsonb), :rendered_markdown, "
    "CAST(:rendered_json AS jsonb), CAST(:sources_checked AS jsonb), "
    "CAST(:manual_next_steps AS jsonb), :created_at)"
)


def _json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, default=str)


def _mapping(value: object) -> Mapping[str, Any]:
    loaded: object = json.loads(value) if isinstance(value, str) else value
    return cast("Mapping[str, Any]", loaded) if isinstance(loaded, dict) else {}


class SqlAmendmentStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def pending(
        self, completed_since: datetime, settled_before: datetime, limit: int
    ) -> Sequence[UUID]:
        async with self._engine.connect() as conn:
            result = await conn.execute(
                _PENDING, {"since": completed_since, "settled": settled_before, "limit": limit}
            )
            return [row[0] for row in result.all()]

    async def write_amendment(
        self, investigation_id: UUID, now: datetime, settled_before: datetime
    ) -> Amendment | None:
        async with self._engine.begin() as conn:
            locked = (await conn.execute(_LOCK, {"id": investigation_id})).first()
            if locked is None:
                return None
            report = (await conn.execute(_REPORT, {"id": investigation_id})).mappings().first()
            attempt = (await conn.execute(_ATTEMPT, {"id": investigation_id})).mappings().first()
            if report is None or attempt is None or attempt["status"] != "DELIVERED":
                return None
            version = int(report["version"])
            if int(attempt["rca_version"]) < version:
                # Written earlier, its update never sent (worker crash): send it again.
                if report["created_at"] < settled_before:
                    return Amendment(investigation_id, version)
                return None
            return await self._write(
                conn, investigation_id, report, now, auto_resolved=bool(locked[0])
            )

    @staticmethod
    async def _write(
        conn: AsyncConnection,
        investigation_id: UUID,
        report: Mapping[Any, Any],
        now: datetime,
        *,
        auto_resolved: bool,
    ) -> Amendment | None:
        rendered = _mapping(report["rendered_json"])
        rows = (await conn.execute(_LATE, {"id": investigation_id})).mappings().all()
        late = tuple(
            LateAlert(
                id=row["id"],
                name=str(row["name"]),
                severity=Severity(row["severity"]),
                status=AlertStatus(row["status"]),
                starts_at=row["starts_at"],
            )
            for row in rows
        )
        note = auto_resolved and not bool(rendered.get("autoResolved"))
        if not late and not note:
            return None
        amendment = Amendment(investigation_id, int(report["version"]) + 1, late, note)
        rendered_json, markdown = amend_report(
            rendered, str(report["rendered_markdown"]), amendment, now
        )
        await conn.execute(
            _INSERT,
            {
                "investigation_id": investigation_id,
                "version": amendment.version,
                "outcome": report["outcome"],
                "summary": _json(report["summary"]),
                "rendered_markdown": markdown,
                "rendered_json": _json(rendered_json),
                "sources_checked": _json(report["sources_checked"]),
                "manual_next_steps": _json(report["manual_next_steps"]),
                "created_at": now,
            },
        )
        return amendment
