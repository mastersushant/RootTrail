"""``KillSwitchService``: activate and release the global or a per-service kill switch (T105).

One transaction per change (research R11, data-model.md ``KillSwitch``):

0. take the audit-chain lock (``AUDIT_CHAIN_LOCK_KEY``) first, so the kill-switch row is never
   held while waiting behind other audit appends (security review H1f: a flood of rejected
   requests cannot stretch the time a second change waits for the row), and the append in step 3
   re-enters the lock this transaction already holds;
1. create the scope's row if it is missing (``INSERT ... ON CONFLICT DO NOTHING``, inactive; the
   global row always exists), then lock it (``FOR UPDATE``) and read the state before, so two
   concurrent first changes of a service both see a row and the second audits the first's state
   as its "before" (security review L4);
2. upsert ``scope``, ``active``, ``reason``, ``changed_by`` and ``changed_at`` (database clock);
3. append ``KILL_SWITCH_ACTIVATED`` or ``KILL_SWITCH_RELEASED`` to the audit chain with the state
   before and after (every request is audited, also one that repeats the current state);
4. ``NOTIFY roottrail_kill_switch`` with the scope, delivered at commit, so every replica's
   ``KillSwitchListener`` re-reads the table at once (its 2 s poll is the fallback).

Who may change which scope is decided by the caller (the API); this service only records it.
"""

import uuid
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from roottrail_domain.model import Role
from roottrail_safety.killswitch.kill_switch_listener import CHANNEL
from roottrail_safety.killswitch.kill_switch_state import GLOBAL_SCOPE, service_scope
from roottrail_safety.trace import (
    AUDIT_CHAIN_LOCK_KEY,
    AuditEvents,
    AuditEventStore,
    KillSwitchAudit,
)

__all__ = ["MAX_REASON_LENGTH", "KillSwitchRecord", "KillSwitchService", "service_id_of"]

MAX_REASON_LENGTH: Final = 2000
_SERVICE_PREFIX: Final = "SERVICE:"

_COLUMNS: Final = "scope, active, reason, changed_by, changed_at"
_ALL = text(f"SELECT {_COLUMNS} FROM roottrail.kill_switch ORDER BY scope")  # noqa: S608
_AUDIT_LOCK = text("SELECT pg_advisory_xact_lock(:key)")
_ENSURE = text(
    "INSERT INTO roottrail.kill_switch (scope, active, reason, changed_by, changed_at) "
    "VALUES (:scope, false, NULL, :changed_by, now()) ON CONFLICT (scope) DO NOTHING"
)
_LOCK = text(
    f"SELECT {_COLUMNS} FROM roottrail.kill_switch WHERE scope = :scope FOR UPDATE"  # noqa: S608
)
_UPSERT = text(
    "INSERT INTO roottrail.kill_switch (scope, active, reason, changed_by, changed_at) "  # noqa: S608
    "VALUES (:scope, :active, :reason, :changed_by, now()) "
    "ON CONFLICT (scope) DO UPDATE SET active = excluded.active, reason = excluded.reason, "
    "changed_by = excluded.changed_by, changed_at = excluded.changed_at "
    f"RETURNING {_COLUMNS}"
)
_NOTIFY = text("SELECT pg_notify(:channel, :scope)")


@dataclass(frozen=True, slots=True)
class KillSwitchRecord:
    """One ``kill_switch`` row (``scope`` = ``GLOBAL`` or ``SERVICE:<uuid>``)."""

    scope: str
    active: bool
    reason: str | None
    changed_by: str
    changed_at: datetime

    @property
    def service_id(self) -> uuid.UUID | None:
        return service_id_of(self.scope)


def service_id_of(scope: str) -> uuid.UUID | None:
    """The service of a ``SERVICE:<uuid>`` scope; ``None`` for ``GLOBAL`` (or a malformed one)."""
    if not scope.startswith(_SERVICE_PREFIX):
        return None
    try:
        return uuid.UUID(scope.removeprefix(_SERVICE_PREFIX))
    except ValueError:
        return None


class KillSwitchService:
    def __init__(self, sessions: async_sessionmaker[AsyncSession], audit: AuditEventStore) -> None:
        self._sessions = sessions
        self._audit = audit

    async def states(self) -> Sequence[KillSwitchRecord]:
        """Every stored switch (the global row always exists)."""
        async with self._sessions() as session:
            rows = (await session.execute(_ALL)).all()
        return [_record(row) for row in rows]

    async def set_global(
        self, *, active: bool, reason: str, actor: str, role: Role | None
    ) -> KillSwitchRecord:
        return await self._change(
            GLOBAL_SCOPE, active=active, reason=reason, actor=actor, role=role
        )

    async def set_service(
        self,
        service_id: uuid.UUID,
        *,
        active: bool,
        reason: str,
        actor: str,
        role: Role | None,
    ) -> KillSwitchRecord:
        return await self._change(
            service_scope(service_id), active=active, reason=reason, actor=actor, role=role
        )

    async def _change(
        self, scope: str, *, active: bool, reason: str, actor: str, role: Role | None
    ) -> KillSwitchRecord:
        reason = reason.strip()
        if not reason or len(reason) > MAX_REASON_LENGTH:
            msg = f"the reason must be 1-{MAX_REASON_LENGTH} characters"
            raise ValueError(msg)
        async with self._sessions() as session, session.begin():
            await session.execute(_AUDIT_LOCK, {"key": AUDIT_CHAIN_LOCK_KEY})
            await session.execute(_ENSURE, {"scope": scope, "changed_by": actor})
            previous = (await session.execute(_LOCK, {"scope": scope})).one()
            before = KillSwitchAudit(scope=scope, active=bool(previous[1]), reason=previous[2])
            row = (
                await session.execute(
                    _UPSERT,
                    {"scope": scope, "active": active, "reason": reason, "changed_by": actor},
                )
            ).one()
            after = KillSwitchAudit(scope=scope, active=active, reason=reason)
            draft = (
                AuditEvents.kill_switch_activated(actor, role, before, after)
                if active
                else AuditEvents.kill_switch_released(actor, role, before, after)
            )
            await self._audit.append(session, draft)
            await session.execute(_NOTIFY, {"channel": CHANNEL, "scope": scope})
        return _record(row)


def _record(row: Sequence[object]) -> KillSwitchRecord:
    changed_at = row[4]
    if not isinstance(changed_at, datetime):  # pragma: no cover - the column is timestamptz
        msg = "kill_switch.changed_at is not a timestamp"
        raise TypeError(msg)
    return KillSwitchRecord(
        scope=str(row[0]),
        active=bool(row[1]),
        reason=None if row[2] is None else str(row[2]),
        changed_by=str(row[3]),
        changed_at=changed_at,
    )
