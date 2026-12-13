"""Release-gate waivers of a regressed pilot run (T175d; Principle IV, research R17).

`POST /api/v1/admin/benchmark-runs/{id}/waiver-approvals` records one authenticated approval per
call with the shared dual-approval rules (`roottrail_domain.dual_approval`, as the assist-gate and
memory-promotion waivers): the caller's own SSO subject and approver group, one approval per
group, two different users, a 3-2,000 character reason stored redacted. Only a `PILOT` run whose
gate is `FAILED` (a regression) can be waived; with both groups the gate becomes `WAIVED`, and the
release gate hook (`roottrail-eval run --suite pilot --release <version>`) then lets the upgrade
proceed. The database allows `FAILED` -> `WAIVED` only (revision 0014). Every recorded approval
writes one `BENCHMARK_GATE_WAIVER_APPROVED` audit event in the same transaction (revision 0015;
`waived` on the completing one); a refused attempt writes nothing.
"""

import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final
from uuid import UUID

from pydantic import TypeAdapter
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_domain.clock import Clock
from roottrail_domain.dual_approval import Approval, ApproverGroups, NotAnApproverError
from roottrail_domain.errors import NotFoundError, ValidationFailedError
from roottrail_domain.model import BenchmarkGateStatus, BenchmarkSuite, Caller, Role
from roottrail_safety.redaction import RedactionError, Redactor
from roottrail_safety.trace import AuditEvents, AuditEventStore, BenchmarkGateWaiverApprovalAudit

__all__ = ["BenchmarkRunWaiverService", "RunNotWaivableError", "WaiverResult"]

_MAX_STORED_REASON: Final = 2000  # the audit payload holds the reason (3-2000 characters)
_APPROVALS: Final = TypeAdapter(tuple[Approval, ...])
_LOCK: Final = text(
    "SELECT suite, gate_status, waiver, release_version FROM roottrail.benchmark_run "
    "WHERE id = :id FOR UPDATE"
)
_SET: Final = text(
    "UPDATE roottrail.benchmark_run SET waiver = CAST(:waiver AS jsonb), gate_status = :gate "
    "WHERE id = :id"
)


class RunNotWaivableError(ValidationFailedError):
    def __init__(self) -> None:
        super().__init__("only a pilot run whose release gate FAILED can be waived")


@dataclass(frozen=True, slots=True)
class WaiverResult:
    run_id: UUID
    gate_status: BenchmarkGateStatus
    approvals: tuple[Approval, ...]


def _approvals_of(waiver: object) -> tuple[Approval, ...]:
    if isinstance(waiver, str):
        waiver = json.loads(waiver)
    if not isinstance(waiver, Mapping):
        return ()
    data: Mapping[str, Any] = waiver  # pyright: ignore[reportUnknownVariableType]
    return _APPROVALS.validate_python(data.get("approvals", []))


def _waiver_json(approvals: Sequence[Approval]) -> str:
    """data-model.md `BenchmarkRun.waiver`: `{reason, approvals: [{subject, group, at}]}`."""
    return json.dumps(
        {
            "reason": approvals[0].reason,
            "approvals": [
                {"subject": a.subject, "group": a.group, "reason": a.reason, "at": a.at.isoformat()}
                for a in approvals
            ],
        }
    )


class BenchmarkRunWaiverService:
    def __init__(
        self, engine: AsyncEngine, approvers: ApproverGroups, redactor: Redactor, clock: Clock
    ) -> None:
        self._sessions = async_sessionmaker[AsyncSession](engine, expire_on_commit=False)
        self._audit = AuditEventStore(redactor)
        self._approvers = approvers
        self._redactor = redactor
        self._clock = clock

    def is_approver(self, caller: Caller) -> bool:
        return self._approvers.is_approver(caller)

    async def approve(
        self, run_id: UUID, caller: Caller, reason: str, *, role: Role | None = None
    ) -> WaiverResult:
        """Record the caller's approval; the second group's approval sets the gate `WAIVED`.

        Raises `NotAnApproverError` (403), `NotFoundError` (404), `RunNotWaivableError` and
        `ValidationFailedError` (422), `DuplicateApprovalError` (same user or group, 409).
        """
        if not self._approvers.is_approver(caller):
            raise NotAnApproverError
        stored = self._redact(ApproverGroups.require_reason(reason), run_id)
        async with self._sessions() as session, session.begin():
            row = (await session.execute(_LOCK, {"id": run_id})).first()
            if row is None:
                raise NotFoundError(str(run_id))
            if row[0] != BenchmarkSuite.PILOT or row[1] != BenchmarkGateStatus.FAILED:
                raise RunNotWaivableError
            existing = _approvals_of(row[2])
            group = self._approvers.group_for(caller, existing)
            approvals = (
                *existing,
                Approval(subject=caller.subject, group=group, reason=stored, at=self._clock.now()),
            )
            gate = (
                BenchmarkGateStatus.WAIVED
                if self._approvers.is_complete(approvals)
                else BenchmarkGateStatus.FAILED
            )
            await session.execute(
                _SET, {"id": run_id, "waiver": _waiver_json(approvals), "gate": gate.value}
            )
            approval = BenchmarkGateWaiverApprovalAudit(
                run_id=run_id,
                release=str(row[3]),
                approver=caller.subject,
                group=group,
                reason=stored,
                waived=gate is BenchmarkGateStatus.WAIVED,
            )
            await self._audit.append(
                session, AuditEvents.benchmark_gate_waiver_approved(caller.subject, role, approval)
            )
        return WaiverResult(run_id=run_id, gate_status=gate, approvals=approvals)

    def _redact(self, reason: str, run_id: UUID) -> str:
        try:
            redacted = self._redactor.redact_text(reason, str(run_id)).value
        except RedactionError:
            msg = "the reason could not be redacted"
            raise ValidationFailedError(msg) from None
        if len(redacted) > _MAX_STORED_REASON:
            msg = "the reason is too long after redaction"
            raise ValidationFailedError(msg)
        return redacted
