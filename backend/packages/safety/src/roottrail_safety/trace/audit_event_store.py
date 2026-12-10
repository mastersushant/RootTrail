"""Append-only, hash-chained ``audit_event`` store (FR-035, research R10).

The audit chain is global: appends serialise on a transaction-scoped advisory lock, take the
database clock (made strictly increasing), and link to the latest event in ``(occurred_at, id)``
order. Only typed ``AuditEventDraft``s from ``audit_events.AuditEvents`` are accepted.
"""

import json
from datetime import datetime
from typing import Any, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from roottrail_domain.model import AuditAction, AuditClassification, Role
from roottrail_safety.trace.chain_building import build_audit_event, next_occurred_at
from roottrail_safety.trace.models import AuditEvent, AuditEventDraft, ContentScrubber
from roottrail_safety.trace.trace_step_store import TraceWriteError

__all__ = ["AUDIT_CHAIN_LOCK_KEY", "AuditEventStore"]

AUDIT_CHAIN_LOCK_KEY: Final = 0x524F_4F54_4155_4454  # "ROOTAUDT"

_COLUMNS: Final = (
    "id, occurred_at, actor, actor_role, action, target_type, target_id, before, after, "
    "investigation_id, classification, approved, prev_hash, hash"
)
_LOCK = text("SELECT pg_advisory_xact_lock(:key)")
_NOW = text("SELECT clock_timestamp()")
_LAST = text(
    "SELECT occurred_at, hash FROM roottrail.audit_event ORDER BY occurred_at DESC, id DESC LIMIT 1"
)
_INSERT = text(
    f"INSERT INTO roottrail.audit_event ({_COLUMNS}) VALUES ("  # noqa: S608 - constant columns
    ":id, :occurred_at, :actor, :actor_role, :action, :target_type, :target_id, "
    "CAST(:before AS jsonb), CAST(:after AS jsonb), :investigation_id, :classification, "
    ":approved, :prev_hash, :hash)"
)
_SELECT_CHAIN = text(
    f"SELECT {_COLUMNS} FROM roottrail.audit_event "  # noqa: S608 - constant columns
    "WHERE occurred_at >= :since ORDER BY occurred_at, id"
)


class AuditEventStore:
    def __init__(self, scrubber: ContentScrubber) -> None:
        self._scrubber = scrubber

    async def append(self, session: AsyncSession, draft: AuditEventDraft) -> AuditEvent:
        """Append ``draft`` inside the caller's open transaction on ``session``."""
        if not session.in_transaction():
            msg = "audit events are appended inside an explicit transaction"
            raise TraceWriteError(msg)
        await session.execute(_LOCK, {"key": AUDIT_CHAIN_LOCK_KEY})
        now: datetime = (await session.execute(_NOW)).scalar_one()
        last = (await session.execute(_LAST)).first()
        event = build_audit_event(
            draft,
            last_hash=str(last[1]) if last is not None else None,
            occurred_at=next_occurred_at(now, last[0] if last is not None else None),
            scrubber=self._scrubber,
        )
        await session.execute(_INSERT, _params(event))
        return event

    @staticmethod
    async def load_chain(session: AsyncSession, since: datetime) -> list[AuditEvent]:
        rows = (await session.execute(_SELECT_CHAIN, {"since": since})).mappings()
        return [_from_row(dict(row)) for row in rows]


def _json(value: Any) -> str | None:
    return None if value is None else json.dumps(value, sort_keys=True, ensure_ascii=False)


def _params(event: AuditEvent) -> dict[str, Any]:
    data = event.model_dump()
    data["action"] = event.action.value
    data["actor_role"] = event.actor_role.value if event.actor_role else None
    data["classification"] = event.classification.value if event.classification else None
    data["before"] = _json(data["before"])
    data["after"] = _json(data["after"])
    return data


def _from_row(row: dict[str, Any]) -> AuditEvent:
    row["action"] = AuditAction(row["action"])
    row["actor_role"] = Role(row["actor_role"]) if row["actor_role"] else None
    row["classification"] = (
        AuditClassification(row["classification"]) if row["classification"] else None
    )
    for key in ("before", "after"):
        if isinstance(row[key], str):
            row[key] = json.loads(row[key])
    return AuditEvent.model_validate(row)
