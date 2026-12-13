"""Assist-gate waivers: dual approval and storage (FR-045, research R24, plan P14, P19, T150b).

A service that cannot reach the accuracy gate may move to `ASSIST` under a time-limited waiver
approved by both configured approver groups (`roottrail.benchmark.waiver.approver-groups`), by two
different users (the rules of `roottrail_domain.dual_approval`, shared with the memory-promotion and
release-gate waivers).

- The first approval creates a `PENDING_APPROVAL` waiver. The approval of the other group, by a
  different user, makes it `ACTIVE` with `expires_at = activated_at +
  roottrail.posting-mode.assist-gate.waiver.validity-days` and the gate figures at activation
  (`ShadowAccuracySource`, through `AssistGate`). An `ACTIVE` waiver of the same service is then
  `SUPERSEDED` (a renewal; `end_reason` = the new waiver's id).
- The approver and group come from the caller's own SSO session; the reason (3-2,000 characters)
  is stored redacted. Every approval writes `ASSIST_GATE_WAIVER_APPROVED` with the current figures.
- A pending waiver past `requested_at + pending-timeout-days` is never completed: the expiry task
  cancels it (`assist_waiver_expiry_task.py`), and an approval arriving first cancels it too and
  starts a new waiver.
- A waiver never switches the service; an OPERATOR still calls `PUT .../posting-mode`.

`StoredAssistGateWaivers` is the `AssistGateWaiverLookup` of the gate.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any, Final
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from roottrail_domain.clock import Clock
from roottrail_domain.dual_approval import Approval, ApproverGroups, NotAnApproverError
from roottrail_domain.errors import NotFoundError, ValidationFailedError
from roottrail_domain.model import AssistGateWaiverStatus, Caller, Role, new_id
from roottrail_investigation.catalog.assist_gate import (
    AssistGate,
    AssistGateWaiverView,
    WaiverApprovalView,
)
from roottrail_safety.redaction import RedactionError, Redactor
from roottrail_safety.trace import (
    AuditEvents,
    AuditEventStore,
    GateFigures,
    WaiverApprovedAudit,
    WaiverCancelledAudit,
)

__all__ = [
    "PENDING_TIMEOUT",
    "AssistGateWaiverService",
    "StoredAssistGateWaivers",
    "WaiverApprovalResult",
    "WaiverLimits",
]

PENDING_TIMEOUT: Final = "PENDING_TIMEOUT"
"""`end_reason` of a waiver cancelled with a single approval (P19)."""
_MAX_STORED_REASON: Final = 2000

_COLUMNS: Final = (
    "id, service_id, status, approvals, requested_at, activated_at, expires_at, gate_figures"
)
_CURRENT = text(
    f"SELECT {_COLUMNS} FROM roottrail.assist_gate_waiver "  # noqa: S608 - constant columns
    "WHERE service_id = :service_id AND status IN ('ACTIVE', 'PENDING_APPROVAL') "
    "ORDER BY status = 'ACTIVE' DESC LIMIT 1"
)
_LOCK_SERVICE = text("SELECT id FROM roottrail.service WHERE id = :id FOR UPDATE")
_BY_STATUS_FOR_UPDATE = text(
    f"SELECT {_COLUMNS} FROM roottrail.assist_gate_waiver "  # noqa: S608 - constant columns
    "WHERE service_id = :service_id AND status = :status FOR UPDATE"
)
_INSERT = text(
    "INSERT INTO roottrail.assist_gate_waiver (id, service_id, status, approvals, requested_at) "
    "VALUES (:id, :service_id, 'PENDING_APPROVAL', CAST(:approvals AS jsonb), :at)"
)
_ACTIVATE = text(
    "UPDATE roottrail.assist_gate_waiver SET status = 'ACTIVE', "
    "approvals = CAST(:approvals AS jsonb), activated_at = :at, expires_at = :expires_at, "
    "gate_figures = CAST(:figures AS jsonb) WHERE id = :id AND status = 'PENDING_APPROVAL'"
)
_END = text(
    "UPDATE roottrail.assist_gate_waiver SET status = :status, ended_at = :at, "
    "end_reason = :reason WHERE id = :id AND status = :from_status RETURNING id"
)
_APPROVALS: Final = TypeAdapter(tuple[Approval, ...])


@dataclass(frozen=True, slots=True)
class WaiverLimits:
    """`roottrail.posting-mode.assist-gate.waiver.*` (ranges checked at start-up, T119)."""

    validity_days: int = 90
    pending_timeout_days: int = 7

    @property
    def validity(self) -> timedelta:
        return timedelta(days=self.validity_days)

    @property
    def pending_timeout(self) -> timedelta:
        return timedelta(days=self.pending_timeout_days)


@dataclass(frozen=True, slots=True)
class WaiverApprovalResult:
    waiver: AssistGateWaiverView
    activated: bool
    renewed: bool


# --- row mapping (shared with the expiry task) ------------------------------------------------


def figures_json(figures: GateFigures) -> str:
    """data-model.md `AssistGateWaiver.gate_figures` (camelCase, numbers)."""
    top1 = figures.top1_accuracy
    return json.dumps(
        {
            "top1Accuracy": float(top1) if top1 is not None else None,
            "gradedCount": figures.graded_count,
            "requiredTop1Accuracy": float(figures.required_top1_accuracy),
            "requiredGraded": figures.required_graded,
            "lookbackDays": figures.lookback_days,
        }
    )


def _figures(value: object) -> GateFigures | None:
    if not isinstance(value, Mapping):
        return None
    data: Mapping[str, Any] = value  # pyright: ignore[reportUnknownVariableType]
    top1 = data.get("top1Accuracy")
    return GateFigures(
        top1_accuracy=Decimal(str(top1)) if top1 is not None else None,
        graded_count=int(data["gradedCount"]),
        required_top1_accuracy=Decimal(str(data["requiredTop1Accuracy"])),
        required_graded=int(data["requiredGraded"]),
        lookback_days=int(data["lookbackDays"]),
    )


def _approvals_json(approvals: Sequence[Approval]) -> str:
    return json.dumps(
        [
            {"subject": a.subject, "group": a.group, "reason": a.reason, "at": a.at.isoformat()}
            for a in approvals
        ]
    )


def _approvals(value: object) -> tuple[Approval, ...]:
    return _APPROVALS.validate_python(value)


def waiver_view(row: Any, pending_timeout: timedelta | None = None) -> AssistGateWaiverView:
    """`cancels_at` = `requested_at + pending_timeout` while `PENDING_APPROVAL` (when given)."""
    status = AssistGateWaiverStatus(row.status)
    pending = status is AssistGateWaiverStatus.PENDING_APPROVAL and pending_timeout is not None
    return AssistGateWaiverView(
        id=row.id,
        status=status,
        approvals=tuple(
            WaiverApprovalView(subject=a.subject, group=a.group, reason=a.reason, at=a.at)
            for a in _approvals(row.approvals)
        ),
        requested_at=row.requested_at,
        activated_at=row.activated_at,
        expires_at=row.expires_at,
        gate_figures=_figures(row.gate_figures),
        cancels_at=row.requested_at + pending_timeout if pending and pending_timeout else None,
    )


async def end_waiver(
    session: AsyncSession,
    waiver_id: UUID,
    *,
    from_status: AssistGateWaiverStatus,
    status: AssistGateWaiverStatus,
    at: datetime,
    reason: str,
) -> bool:
    result = await session.execute(
        _END,
        {
            "id": waiver_id,
            "status": status.value,
            "from_status": from_status.value,
            "at": at,
            "reason": reason,
        },
    )
    return result.first() is not None


def cancelled_audit(waiver: AssistGateWaiverView, gate: GateFigures) -> WaiverCancelledAudit:
    first = waiver.approvals[0]
    return WaiverCancelledAudit(
        waiver_id=waiver.id,
        approver=first.subject,
        group=first.group,
        requested_at=waiver.requested_at,
        gate=gate,
    )


# --- lookup -----------------------------------------------------------------------------------


class StoredAssistGateWaivers:
    """`AssistGateWaiverLookup` over `roottrail.assist_gate_waiver` (revision 0012)."""

    def __init__(
        self, sessions: async_sessionmaker[AsyncSession], limits: WaiverLimits | None = None
    ) -> None:
        self._sessions = sessions
        self._limits = limits or WaiverLimits()

    async def current_waiver(self, service_id: UUID) -> AssistGateWaiverView | None:
        """The `ACTIVE` waiver, else the `PENDING_APPROVAL` one, else `None`."""
        async with self._sessions() as session:
            row = (await session.execute(_CURRENT, {"service_id": service_id})).first()
        return waiver_view(row, self._limits.pending_timeout) if row is not None else None


# --- approvals --------------------------------------------------------------------------------


class AssistGateWaiverService:
    def __init__(
        self,
        sessions: async_sessionmaker[AsyncSession],
        audit: AuditEventStore,
        clock: Clock,
        redactor: Redactor,
        gate: AssistGate,
        approvers: ApproverGroups,
        limits: WaiverLimits | None = None,
    ) -> None:
        self._sessions = sessions
        self._audit = audit
        self._clock = clock
        self._redactor = redactor
        self._gate = gate
        self._approvers = approvers
        self._limits = limits or WaiverLimits()

    @property
    def approvers(self) -> ApproverGroups:
        return self._approvers

    @property
    def limits(self) -> WaiverLimits:
        return self._limits

    def is_approver(self, caller: Caller) -> bool:
        return self._approvers.is_approver(caller)

    async def approve(
        self, service_id: UUID, caller: Caller, reason: str, *, role: Role | None = None
    ) -> WaiverApprovalResult:
        """Record the caller's approval for `service_id`.

        Raises `NotAnApproverError` (403), `ValidationFailedError` (reason, 422),
        `DuplicateApprovalError` (same user or group, 409) and `NotFoundError`."""
        if not self._approvers.is_approver(caller):
            raise NotAnApproverError
        stored_reason = self._redact(ApproverGroups.require_reason(reason), service_id)
        figures = (await self._gate.status(service_id)).figures()
        now = self._clock.now()
        async with self._sessions() as session, session.begin():
            # Serialises approvals and expiry of one service (and the posting-mode switch).
            if (await session.execute(_LOCK_SERVICE, {"id": service_id})).first() is None:
                raise NotFoundError(str(service_id))
            pending = await self._locked(
                session, service_id, AssistGateWaiverStatus.PENDING_APPROVAL
            )
            if pending is not None and now >= pending.requested_at + self._limits.pending_timeout:
                await self._cancel(session, service_id, pending, figures, now)
                pending = None
            existing = _approvals_of(pending)
            group = self._approvers.group_for(caller, existing)
            approval = Approval(subject=caller.subject, group=group, reason=stored_reason, at=now)
            result = await self._record(session, service_id, pending, approval, figures, now)
            await self._audit.append(
                session,
                AuditEvents.assist_gate_waiver_approved(
                    caller.subject,
                    role,
                    service_id,
                    WaiverApprovedAudit(
                        waiver_id=result.waiver.id,
                        approver=caller.subject,
                        group=group,
                        reason=stored_reason,
                        activated=result.activated,
                        renewed=result.renewed,
                        expires_at=result.waiver.expires_at,
                        gate=figures,
                    ),
                ),
            )
            return result

    async def _record(
        self,
        session: AsyncSession,
        service_id: UUID,
        pending: AssistGateWaiverView | None,
        approval: Approval,
        figures: GateFigures,
        now: datetime,
    ) -> WaiverApprovalResult:
        if pending is None:
            waiver_id = new_id(now)
            await session.execute(
                _INSERT,
                {
                    "id": waiver_id,
                    "service_id": service_id,
                    "approvals": _approvals_json((approval,)),
                    "at": now,
                },
            )
            return WaiverApprovalResult(
                waiver=await self._get(
                    session, service_id, AssistGateWaiverStatus.PENDING_APPROVAL
                ),
                activated=False,
                renewed=False,
            )
        approvals = (*_approvals_of(pending), approval)
        if not self._approvers.is_complete(approvals):  # pragma: no cover - two groups
            msg = "the approvals do not complete the waiver"
            raise ValidationFailedError(msg)
        active = await self._locked(session, service_id, AssistGateWaiverStatus.ACTIVE)
        if active is not None:  # a renewal: the old waiver ends before the new one starts
            await end_waiver(
                session,
                active.id,
                from_status=AssistGateWaiverStatus.ACTIVE,
                status=AssistGateWaiverStatus.SUPERSEDED,
                at=now,
                reason=str(pending.id),
            )
        await session.execute(
            _ACTIVATE,
            {
                "id": pending.id,
                "approvals": _approvals_json(approvals),
                "at": now,
                "expires_at": now + self._limits.validity,
                "figures": figures_json(figures),
            },
        )
        return WaiverApprovalResult(
            waiver=await self._get(session, service_id, AssistGateWaiverStatus.ACTIVE),
            activated=True,
            renewed=active is not None,
        )

    async def _cancel(
        self,
        session: AsyncSession,
        service_id: UUID,
        pending: AssistGateWaiverView,
        figures: GateFigures,
        now: datetime,
    ) -> None:
        await end_waiver(
            session,
            pending.id,
            from_status=AssistGateWaiverStatus.PENDING_APPROVAL,
            status=AssistGateWaiverStatus.CANCELLED,
            at=now,
            reason=PENDING_TIMEOUT,
        )
        await self._audit.append(
            session,
            AuditEvents.assist_gate_waiver_cancelled(service_id, cancelled_audit(pending, figures)),
        )

    async def _locked(
        self, session: AsyncSession, service_id: UUID, status: AssistGateWaiverStatus
    ) -> AssistGateWaiverView | None:
        row = (
            await session.execute(
                _BY_STATUS_FOR_UPDATE, {"service_id": service_id, "status": status.value}
            )
        ).first()
        return waiver_view(row, self._limits.pending_timeout) if row is not None else None

    async def _get(
        self, session: AsyncSession, service_id: UUID, status: AssistGateWaiverStatus
    ) -> AssistGateWaiverView:
        waiver = await self._locked(session, service_id, status)
        if waiver is None:  # pragma: no cover - just written
            raise NotFoundError(str(service_id))
        return waiver

    def _redact(self, reason: str, service_id: UUID) -> str:
        try:
            redacted = self._redactor.redact_text(reason, str(service_id)).value
        except RedactionError:
            # Fail closed: nothing unredacted is stored.
            msg = "the reason could not be redacted"
            raise ValidationFailedError(msg) from None
        if len(redacted) > _MAX_STORED_REASON:
            msg = "the reason is too long after redaction"
            raise ValidationFailedError(msg)
        return redacted


def _approvals_of(waiver: AssistGateWaiverView | None) -> tuple[Approval, ...]:
    if waiver is None:
        return ()
    return tuple(
        Approval(subject=a.subject, group=a.group, reason=a.reason, at=a.at)
        for a in waiver.approvals
    )
