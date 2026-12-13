"""`AssistWaiverExpiryTask`: ends assist-gate waivers that ran out (FR-045, plan P14, P19, T150b).

Run by `roottrail-worker` every 5 minutes and by `roottrail-worker job assist-waiver-expiry`.

- An `ACTIVE` waiver past `expires_at` becomes `EXPIRED` (`ASSIST_GATE_WAIVER_EXPIRED` with the gate
  figures and the outcome). If the service is `ASSIST`, the gate is re-evaluated: met, or another
  `ACTIVE` waiver, and it stays; otherwise it is set to `SHADOW` by `system` with reason
  `ASSIST_GATE_WAIVER_EXPIRED` (`POSTING_MODE_CHANGED`), in the same transaction, so the next
  delivery goes to the shadow channel.
- A `PENDING_APPROVAL` waiver past `requested_at + pending-timeout-days` becomes `CANCELLED`
  (`end_reason = PENDING_TIMEOUT`, `ASSIST_GATE_WAIVER_CANCELLED`); a later approval starts a new
  waiver.

Each waiver is handled in its own transaction under the service's row lock (the same lock the
approvals and the posting-mode switch take), so the task is safe to run on several replicas.
"""

import logging
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from roottrail_domain.clock import Clock
from roottrail_domain.model import AssistGateWaiverStatus, PostingMode
from roottrail_investigation.catalog.assist_gate import AssistGate, AssistGateWaiverView
from roottrail_investigation.catalog.assist_gate_waiver_service import (
    PENDING_TIMEOUT,
    WaiverLimits,
    cancelled_audit,
    end_waiver,
    waiver_view,
)
from roottrail_investigation.catalog.posting_mode_service import PostingModeService
from roottrail_safety.trace import (
    AuditEvents,
    AuditEventStore,
    WaiverExpiredAudit,
    WaiverExpiryOutcome,
)

__all__ = ["EXPIRY_INTERVAL_MINUTES", "REVERT_REASON", "AssistWaiverExpiryTask", "ExpiryReport"]

EXPIRY_INTERVAL_MINUTES: Final = 5
REVERT_REASON: Final = "ASSIST_GATE_WAIVER_EXPIRED"
_EXPIRED: Final = "EXPIRED"

_log = logging.getLogger(__name__)

_COLUMNS: Final = (
    "id, service_id, status, approvals, requested_at, activated_at, expires_at, gate_figures"
)
_DUE_ACTIVE = text(
    "SELECT id, service_id FROM roottrail.assist_gate_waiver "
    "WHERE status = 'ACTIVE' AND expires_at <= :now ORDER BY expires_at"
)
_DUE_PENDING = text(
    "SELECT id, service_id FROM roottrail.assist_gate_waiver "
    "WHERE status = 'PENDING_APPROVAL' AND requested_at <= :cutoff ORDER BY requested_at"
)
_LOCK_SERVICE = text("SELECT posting_mode FROM roottrail.service WHERE id = :id FOR UPDATE")
_WAIVER_FOR_UPDATE = text(
    f"SELECT {_COLUMNS} FROM roottrail.assist_gate_waiver "  # noqa: S608 - constant columns
    "WHERE id = :id AND status = :status FOR UPDATE"
)
_OTHER_ACTIVE = text(
    "SELECT 1 FROM roottrail.assist_gate_waiver "
    "WHERE service_id = :service_id AND status = 'ACTIVE' AND id <> :id AND expires_at > :now"
)


@dataclass(slots=True)
class ExpiryReport:
    expired: dict[UUID, WaiverExpiryOutcome] = field(
        default_factory=dict[UUID, WaiverExpiryOutcome]
    )
    cancelled: list[UUID] = field(default_factory=list[UUID])


class AssistWaiverExpiryTask:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        audit: AuditEventStore,
        clock: Clock,
        gate: AssistGate,
        posting_modes: PostingModeService,
        limits: WaiverLimits | None = None,
    ) -> None:
        """`gate` should use the same `clock`, so a `--clock-offset` run sees one time."""
        self._sessions = sessions
        self._audit = audit
        self._clock = clock
        self._gate = gate
        self._posting_modes = posting_modes
        self._limits = limits or WaiverLimits()

    async def tick(self) -> None:
        """The scheduled run (`roottrail-worker`, every 5 minutes)."""
        report = await self.run()
        if report.expired or report.cancelled:
            _log.info(
                "assist-gate waivers ended",
                extra={"expired": len(report.expired), "cancelled": len(report.cancelled)},
            )

    async def run(self) -> ExpiryReport:
        now = self._clock.now()
        report = ExpiryReport()
        async with self._sessions() as session:
            due_active = (await session.execute(_DUE_ACTIVE, {"now": now})).all()
            due_pending = (
                await session.execute(_DUE_PENDING, {"cutoff": now - self._limits.pending_timeout})
            ).all()
        for waiver_id, service_id in due_active:
            outcome = await self._expire(waiver_id, service_id, now)
            if outcome is not None:
                report.expired[waiver_id] = outcome
        for waiver_id, service_id in due_pending:
            if await self._cancel(waiver_id, service_id, now):
                report.cancelled.append(waiver_id)
        return report

    async def _expire(
        self, waiver_id: UUID, service_id: UUID, now: datetime
    ) -> WaiverExpiryOutcome | None:
        async with self._sessions() as session, session.begin():
            mode_row = (await session.execute(_LOCK_SERVICE, {"id": service_id})).first()
            waiver = await _locked(session, waiver_id, AssistGateWaiverStatus.ACTIVE)
            if mode_row is None or waiver is None:  # handled meanwhile (another replica)
                return None
            await end_waiver(
                session,
                waiver_id,
                from_status=AssistGateWaiverStatus.ACTIVE,
                status=AssistGateWaiverStatus.EXPIRED,
                at=now,
                reason=_EXPIRED,
            )
            status = await self._gate.status(service_id)
            figures = status.figures()
            other_active = (
                await session.execute(
                    _OTHER_ACTIVE, {"service_id": service_id, "id": waiver_id, "now": now}
                )
            ).first() is not None
            if PostingMode(mode_row[0]) is PostingMode.SHADOW:
                outcome = WaiverExpiryOutcome.SERVICE_IN_SHADOW
            elif other_active:
                outcome = WaiverExpiryOutcome.RENEWED
            elif status.met:
                outcome = WaiverExpiryOutcome.GATE_MET
            else:
                outcome = WaiverExpiryOutcome.REVERTED_TO_SHADOW
            await self._audit.append(
                session,
                AuditEvents.assist_gate_waiver_expired(
                    service_id,
                    WaiverExpiredAudit(waiver_id=waiver_id, outcome=outcome, gate=figures),
                ),
            )
            if outcome is WaiverExpiryOutcome.REVERTED_TO_SHADOW:
                await self._posting_modes.revert_to_shadow(
                    service_id,
                    REVERT_REASON,
                    waiver_id=waiver_id,
                    gate=figures,
                    session=session,
                )
            return outcome

    async def _cancel(self, waiver_id: UUID, service_id: UUID, now: datetime) -> bool:
        async with self._sessions() as session, session.begin():
            if (await session.execute(_LOCK_SERVICE, {"id": service_id})).first() is None:
                return False
            waiver = await _locked(session, waiver_id, AssistGateWaiverStatus.PENDING_APPROVAL)
            if waiver is None or now < waiver.requested_at + self._limits.pending_timeout:
                return False
            figures = (await self._gate.status(service_id)).figures()
            await end_waiver(
                session,
                waiver_id,
                from_status=AssistGateWaiverStatus.PENDING_APPROVAL,
                status=AssistGateWaiverStatus.CANCELLED,
                at=now,
                reason=PENDING_TIMEOUT,
            )
            await self._audit.append(
                session,
                AuditEvents.assist_gate_waiver_cancelled(
                    service_id, cancelled_audit(waiver, figures)
                ),
            )
            return True


async def _locked(
    session: AsyncSession, waiver_id: UUID, status: AssistGateWaiverStatus
) -> AssistGateWaiverView | None:
    row = (
        await session.execute(_WAIVER_FOR_UPDATE, {"id": waiver_id, "status": status.value})
    ).first()
    return waiver_view(row) if row is not None else None
