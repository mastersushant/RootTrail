"""Switching a service between `SHADOW` and `ASSIST` (FR-022, FR-044, FR-045, T150, T150a).

- Every change needs a reason (3-2,000 characters) and writes `POSTING_MODE_CHANGED` with the mode
  before and after, in the same transaction as the change; `Service.version` increases.
- `ASSIST` needs `Service.incident_channel_ref` (data-model.md).
- SHADOW -> ASSIST evaluates the assist gate (`AssistGate`): applied when the gate is met
  (`basis=GATE`) or an `ACTIVE` waiver covers it (`basis=WAIVER`, with the waiver id), with the
  current gate figures; otherwise refused (`AssistGateRefusedError` with the figures), the mode is
  unchanged and `POSTING_MODE_CHANGE_REFUSED` is written.
- ASSIST -> SHADOW is always applied (`basis=OPERATOR`).
- `revert_to_shadow` is the system path (actor `system`) used when the waiver a service relied on
  expires (T150b); it may run inside the caller's transaction.

Requesting the mode a service already has changes nothing and writes no audit event.
"""

from typing import Final
from uuid import UUID

from sqlalchemy import TextClause, text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from roottrail_domain.errors import ConflictError, NotFoundError, ValidationFailedError
from roottrail_domain.model import PostingMode, Role, ServiceScope
from roottrail_investigation.catalog.assist_gate import AssistGate, AssistGateStatus
from roottrail_investigation.catalog.models import ServiceRecord
from roottrail_investigation.catalog.service_repository import ServiceRepository
from roottrail_safety.trace import (
    SYSTEM_ACTOR,
    AuditEvents,
    AuditEventStore,
    GateFigures,
    PostingModeAudit,
)

__all__ = [
    "REASON_LENGTH",
    "AssistGateRefusedError",
    "IncidentChannelRequiredError",
    "PostingModeReasonError",
    "PostingModeService",
]

REASON_LENGTH: Final = (3, 2000)

_LOCK_BY_KEY: Final = text("SELECT id FROM roottrail.service WHERE key = :key FOR UPDATE")
_LOCK_BY_ID: Final = text("SELECT id FROM roottrail.service WHERE id = :id FOR UPDATE")
_SET_MODE: Final = text(
    "UPDATE roottrail.service SET posting_mode = :mode, version = version + 1, "
    "updated_at = now() WHERE id = :id"
)


class PostingModeReasonError(ValidationFailedError):
    def __init__(self) -> None:
        low, high = REASON_LENGTH
        super().__init__(f"a reason of {low}-{high} characters is required")


class IncidentChannelRequiredError(ValidationFailedError):
    def __init__(self) -> None:
        super().__init__("ASSIST needs an incident channel")


class AssistGateRefusedError(ConflictError):
    """SHADOW -> ASSIST refused: the gate is not met and no waiver is `ACTIVE` (`status`)."""

    def __init__(self, status: AssistGateStatus) -> None:
        super().__init__("the assist gate is not met")
        self.status = status


def _checked_reason(reason: str | None) -> str:
    stripped = (reason or "").strip()
    low, high = REASON_LENGTH
    if not low <= len(stripped) <= high:
        raise PostingModeReasonError
    return stripped


class PostingModeService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        audit: AuditEventStore,
        gate: AssistGate,
    ) -> None:
        self._sessions = sessions
        self._audit = audit
        self._gate = gate

    @property
    def gate(self) -> AssistGate:
        return self._gate

    async def gate_status(
        self, key: str, scope: ServiceScope | None = None
    ) -> tuple[ServiceRecord, AssistGateStatus]:
        """The service and its gate now. Raises `NotFoundError` (also outside `scope`)."""
        async with self._sessions() as session:
            record = await ServiceRepository(session).get_by_key(key)
        if record is None or (scope is not None and not scope.contains(record.id)):
            raise NotFoundError(key)
        return record, await self._gate.status(record.id)

    async def change(
        self,
        key: str,
        mode: PostingMode,
        reason: str | None,
        *,
        actor: str,
        role: Role | None,
        scope: ServiceScope | None = None,
    ) -> ServiceRecord:
        """Apply `mode` to the service `key`.

        Raises `PostingModeReasonError`, `NotFoundError` (also outside `scope`),
        `IncidentChannelRequiredError`, `AssistGateRefusedError` (the refusal is audited)."""
        reason = _checked_reason(reason)
        async with self._sessions() as session, session.begin():
            current = await self._locked(session, _LOCK_BY_KEY, {"key": key})
            if current is None or (scope is not None and not scope.contains(current.id)):
                raise NotFoundError(key)
            before = current.definition.posting_mode
            if mode is before:
                return current
            if mode is PostingMode.SHADOW:
                audit = PostingModeAudit(posting_mode=mode, reason=reason, basis="OPERATOR")
                return await self._apply(session, current, mode, actor, role, audit)
            if current.definition.incident_channel_ref is None:
                raise IncidentChannelRequiredError
            status = await self._gate.status(current.id)
            if status.allows_assist:
                waiver = status.waiver if not status.met else None
                return await self._apply(
                    session,
                    current,
                    mode,
                    actor,
                    role,
                    PostingModeAudit(
                        posting_mode=mode,
                        reason=reason,
                        basis="GATE" if waiver is None else "WAIVER",
                        waiver_id=waiver.id if waiver is not None else None,
                        gate=status.figures(),
                    ),
                )
            await self._audit.append(
                session,
                AuditEvents.posting_mode_change_refused(
                    actor,
                    role,
                    current.id,
                    PostingModeAudit(
                        posting_mode=mode, reason=reason, basis="GATE", gate=status.figures()
                    ),
                ),
            )
        # Committed with the refusal audit event; the mode is unchanged.
        raise AssistGateRefusedError(status)

    async def revert_to_shadow(
        self,
        service_id: UUID,
        reason: str,
        *,
        actor: str = SYSTEM_ACTOR,
        basis: str = "WAIVER_EXPIRED",
        waiver_id: UUID | None = None,
        gate: GateFigures | None = None,
        session: AsyncSession | None = None,
    ) -> ServiceRecord | None:
        """Set the service to `SHADOW` without a gate (system path, e.g. reason
        `ASSIST_GATE_WAIVER_EXPIRED`), writing `POSTING_MODE_CHANGED` by `actor` (`system`).

        Runs in `session`'s open transaction when given, else in its own. Returns the updated
        service, or `None` when it does not exist or is already `SHADOW` (nothing written)."""
        reason = _checked_reason(reason)
        after = PostingModeAudit(
            posting_mode=PostingMode.SHADOW,
            reason=reason,
            basis=basis,
            waiver_id=waiver_id,
            gate=gate,
        )
        if session is not None:
            return await self._revert(session, service_id, actor, after)
        async with self._sessions() as own, own.begin():
            return await self._revert(own, service_id, actor, after)

    async def _revert(
        self, session: AsyncSession, service_id: UUID, actor: str, after: PostingModeAudit
    ) -> ServiceRecord | None:
        current = await self._locked(session, _LOCK_BY_ID, {"id": service_id})
        if current is None or current.definition.posting_mode is PostingMode.SHADOW:
            return None
        return await self._apply(session, current, PostingMode.SHADOW, actor, None, after)

    @staticmethod
    async def _locked(
        session: AsyncSession, statement: TextClause, params: dict[str, object]
    ) -> ServiceRecord | None:
        row = (await session.execute(statement, params)).first()
        if row is None:
            return None
        return await ServiceRepository(session).get(row[0])

    async def _apply(
        self,
        session: AsyncSession,
        current: ServiceRecord,
        mode: PostingMode,
        actor: str,
        role: Role | None,
        after: PostingModeAudit,
    ) -> ServiceRecord:
        await session.execute(_SET_MODE, {"id": current.id, "mode": mode.value})
        record = await ServiceRepository(session).get(current.id)
        if record is None:  # pragma: no cover - locked row
            raise NotFoundError(str(current.id))
        await self._audit.append(
            session,
            AuditEvents.posting_mode_changed(
                actor,
                role,
                current.id,
                PostingModeAudit(posting_mode=current.definition.posting_mode),
                after,
            ),
        )
        return record
