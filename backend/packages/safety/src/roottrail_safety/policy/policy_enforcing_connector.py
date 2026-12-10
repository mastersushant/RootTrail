"""``PolicyEnforcingConnector``: the outermost decorator (connector-spi; research R2, R5, R11, R15).

Order of checks before a call: kill switch (fail closed), scope and look-back, budget (tool call,
wall-clock deadline). The call then runs inside ``asyncio.timeout`` with the deadline-bounded
timeout. Refusals are recorded as a ``POLICY_DECISION(deny)`` step (``BUDGET_EVENT`` for budget,
``KILL_SWITCH`` for the switch), and a read-only-guard refusal from inside the connector also as an
``EXTERNAL_CALL_BLOCKED`` audit event. If the trace itself cannot be written, the refusal still
stands (the call never happens).

Decorator order (outermost first): ``PolicyEnforcingConnector → TracingConnector →
RedactingConnector → <implementation>``.
"""

import asyncio
import logging
import uuid
from collections.abc import Awaitable
from datetime import timedelta
from typing import Any

from roottrail_connectors.spi import (
    Capability,
    ConnectionRef,
    Connector,
    ConnectorQuery,
    ConnectorResult,
    ExecutionContext,
    HealthStatus,
    ReadOnlyViolation,
    ScopeViolation,
    SourceTimeout,
)
from roottrail_domain.model import TracePhase, TraceStepType
from roottrail_safety.budget import BudgetExhausted, BudgetLedger
from roottrail_safety.killswitch import KillSwitchEngaged, KillSwitchGuard
from roottrail_safety.policy.scope_validator import ScopeValidator
from roottrail_safety.trace import (
    AuditEvents,
    ExternalCallAudit,
    TraceStepDraft,
    TraceWriter,
    current_phase,
)

__all__ = ["DEFAULT_PER_CALL_TIMEOUT", "PolicyEnforcingConnector"]

DEFAULT_PER_CALL_TIMEOUT = timedelta(seconds=30)
_log = logging.getLogger(__name__)


class PolicyEnforcingConnector:
    def __init__(
        self,
        inner: Connector,
        *,
        service_id: uuid.UUID,
        scope_validator: ScopeValidator,
        budget: BudgetLedger,
        kill_switch: KillSwitchGuard,
        writer: TraceWriter,
        per_call_timeout: timedelta = DEFAULT_PER_CALL_TIMEOUT,
    ) -> None:
        self._inner = inner
        self._service_id = service_id
        self._scope = scope_validator
        self._budget = budget
        self._kill_switch = kill_switch
        self._writer = writer
        self._per_call = per_call_timeout

    @property
    def type(self) -> str:
        return self._inner.type

    @property
    def capabilities(self) -> frozenset[Capability]:
        return self._inner.capabilities

    async def health_check(self, ref: ConnectionRef) -> HealthStatus:
        return await self._inner.health_check(ref)

    async def execute(self, query: ConnectorQuery, ctx: ExecutionContext) -> ConnectorResult:
        phase = current_phase()
        try:
            self._kill_switch.check(self._service_id)
        except KillSwitchEngaged as exc:
            await self._record(ctx, phase, TraceStepType.KILL_SWITCH, query, exc.reason.value)
            raise
        try:
            self._scope.validate(query, ctx)
        except ScopeViolation as exc:
            await self._record(ctx, phase, TraceStepType.POLICY_DECISION, query, exc.message)
            raise
        try:
            self._budget.reserve_tool_call(phase)
            timeout = self._budget.call_timeout(phase, min(ctx.timeout, self._per_call))
        except BudgetExhausted as exc:
            await self._record(ctx, phase, TraceStepType.BUDGET_EVENT, query, exc.limit.value)
            raise
        bounded = ctx.model_copy(update={"timeout": timeout})
        try:
            async with asyncio.timeout(timeout.total_seconds()):
                return await self._inner.execute(query, bounded)
        except TimeoutError:
            raise SourceTimeout("deadline exceeded") from None
        except ReadOnlyViolation as exc:
            await self._record(ctx, phase, TraceStepType.POLICY_DECISION, query, exc.message)
            await self._safely(
                self._writer.audit(
                    AuditEvents.external_call_blocked(
                        ExternalCallAudit(
                            connector=self._inner.type,
                            operation=exc.operation or query.capability.value,
                            data_source=ctx.connection.name,
                            blocked_reason=exc.message[:200],
                        ),
                        investigation_id=ctx.investigation_id,
                    )
                )
            )
            raise

    async def _record(
        self,
        ctx: ExecutionContext,
        phase: TracePhase,
        step_type: TraceStepType,
        query: ConnectorQuery,
        reason: str,
    ) -> None:
        content: dict[str, Any] = {
            "decision": "deny",
            "capability": query.capability.value,
            "connection": ctx.connection.name,
            "reason": reason[:300],
        }
        await self._safely(
            self._writer.step(
                TraceStepDraft(
                    investigation_id=ctx.investigation_id,
                    phase=phase,
                    type=step_type,
                    actor="policy",
                    content=content,
                )
            )
        )

    @staticmethod
    async def _safely(write: Awaitable[object]) -> None:
        try:
            await write
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the refusal stands even if tracing fails
            _log.error("could not record a policy refusal", extra={"error": type(exc).__name__})
