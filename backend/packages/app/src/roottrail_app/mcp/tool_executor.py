"""The worker-side MCP tool executor (T181a; contracts/mcp-tools.md "Execution", plan P15, R18).

Registered with the worker-call executor (T052a) for `MCP_TOOL_CALL`. For each claimed call:

1. the kill switch (global or the call's service; fail closed when unconfirmed) →
   `KILL_SWITCH_ACTIVE`;
2. the typed `ConnectorQuery` is rebuilt from the arguments the API validated, against the same
   `ToolDefinition` (`INVALID_ARGUMENTS` if they no longer validate), and the service scope in force
   picks the connection (none, or not configured in this worker → `POLICY_DENIED`);
3. the budget: with `WorkerCall.investigation_id` the investigation's `BudgetLedger`, rebuilt from
   its `budget_snapshot` (limits, start) with its checkpointed tool calls and the MCP calls already
   charged to it spent; otherwise the ad-hoc budget (`roottrail.mcp.adhoc-max-tool-calls`, 20, per
   caller and service in `roottrail.mcp.adhoc-window`, 10 min), counted from `worker_call` rows so
   it holds across worker replicas → `BUDGET_EXHAUSTED`;
4. the call runs through the worker's decorated connector (`PolicyEnforcingConnector →
   TracingConnector → RedactingConnector → implementation`, T052), in the `CONTROL` phase: scope,
   look-back and read-only refusals → `POLICY_DENIED`, other connector failures → the
   `ConnectorError` subclass name;
5. the result (redacted by `RedactingConnector`, capped at
   `roottrail.pipeline.max-results-per-query`
   records) is shaped by the tool's output model; the executor redacts it once more before it is
   stored.

An investigation's call is traced in its trace chain; an ad-hoc call has none. Both run inside
`mcp_call` (`roottrail_app.workercall.adhoc_trace`), so their `EXTERNAL_CALL` audit events name the
MCP caller (`WorkerCall.requested_by`, role OPERATOR) as the actor.
"""

import math
import uuid
from collections.abc import Mapping
from datetime import datetime, timedelta
from typing import Any, Final, cast

from sqlalchemy import func, or_, select, text, tuple_
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.config import Settings
from roottrail_app.config.mcp_settings import McpSettings
from roottrail_app.mcp.errors import (
    BUDGET_EXHAUSTED,
    INVALID_ARGUMENTS,
    KILL_SWITCH_ACTIVE,
    POLICY_DENIED,
)
from roottrail_app.wiring.connector_wiring import ConnectorRegistry, RunBinding
from roottrail_app.wiring.investigation_wiring import InvestigationRuntime
from roottrail_app.workercall.adhoc_trace import mcp_call
from roottrail_app.workercall.executor import ClaimedWorkerCall, WorkerCallFailedError
from roottrail_app.workercall.tables import worker_call
from roottrail_connectors.spi import (
    ConnectorError,
    ExecutionContext,
    ReadOnlyViolation,
    ScopeViolation,
    TimeRange,
)
from roottrail_domain.clock import Clock, SystemClock
from roottrail_domain.model import (
    BudgetLimits,
    ExhaustedLimit,
    Role,
    TracePhase,
    WorkerCallKind,
)
from roottrail_investigation.catalog import ServiceRecord, ServiceRepository, service_scope
from roottrail_investigation.pipeline.settings import PipelineSettings
from roottrail_investigation.pipeline.tool_definitions import (
    TOOLS,
    ToolArgumentsInvalid,
    ToolWindow,
)
from roottrail_safety.budget import BudgetExhausted, BudgetLedger, BudgetSettings
from roottrail_safety.killswitch import KillSwitchEngaged, KillSwitchGuard
from roottrail_safety.trace import phase_scope

__all__ = ["MCP_PHASE", "McpToolExecutor", "build_mcp_tool_executor"]

MCP_PHASE: Final = TracePhase.CONTROL
"""The trace phase of MCP tool calls (outside the pipeline's phases; the verifier and report
reserves of an investigation's budget stay held back)."""

_NOT_SPENT: Final = (BUDGET_EXHAUSTED, KILL_SWITCH_ACTIVE)
"""Calls refused before any budget was spent; they do not count against a budget."""

_INVESTIGATION: Final = text(
    "SELECT service_id, started_at, budget_snapshot, usage FROM roottrail.investigation "
    "WHERE id = :id"
)


class McpToolExecutor:
    """The `WorkerCallHandler` of `MCP_TOOL_CALL` (callable with a `ClaimedWorkerCall`)."""

    def __init__(
        self,
        engine: AsyncEngine,
        registry: ConnectorRegistry,
        kill_switch: KillSwitchGuard,
        *,
        mcp: McpSettings,
        budget: BudgetSettings,
        pipeline: PipelineSettings,
        clock: Clock | None = None,
    ) -> None:
        self._engine = engine
        self._sessions = async_sessionmaker(engine, expire_on_commit=False)
        self._registry = registry
        self._kill_switch = kill_switch
        self._mcp = mcp
        self._budget = budget
        self._pipeline = pipeline
        self._clock: Clock = clock or SystemClock()

    async def __call__(self, call: ClaimedWorkerCall) -> Mapping[str, object]:
        if call.kind is not WorkerCallKind.MCP_TOOL_CALL or call.service_id is None:
            raise WorkerCallFailedError(INVALID_ARGUMENTS)
        service_id = call.service_id
        try:
            self._kill_switch.check(service_id)
        except KillSwitchEngaged:
            raise WorkerCallFailedError(KILL_SWITCH_ACTIVE) from None
        tool = TOOLS.get(call.tool or "")
        if tool is None:
            raise WorkerCallFailedError(INVALID_ARGUMENTS)
        record = await self._service(service_id)
        if record is None:
            raise WorkerCallFailedError(POLICY_DENIED)
        scope = service_scope(record)
        now = self._clock.now()
        look_back = min(
            self._mcp.telemetry_window, timedelta(minutes=record.definition.lookback_telemetry_min)
        )
        try:
            args = tool.parse_args(call.request)
            query = tool.to_query(
                args, ToolWindow(now=now, telemetry=TimeRange(start=now - look_back, end=now))
            )
        except ToolArgumentsInvalid:
            raise WorkerCallFailedError(INVALID_ARGUMENTS) from None
        connection = tool.connection_for(args, scope)
        if connection is None or connection not in self._registry:
            raise WorkerCallFailedError(POLICY_DENIED)
        try:
            ledger = await self._ledger(call, service_id, record, now)
        except BudgetExhausted:
            raise WorkerCallFailedError(BUDGET_EXHAUSTED) from None
        connector = self._registry.for_run(connection, RunBinding(service_id, ledger))
        if tool.capability not in connector.capabilities:
            raise WorkerCallFailedError(POLICY_DENIED)
        ctx = ExecutionContext(
            investigation_id=call.investigation_id or call.id,
            scope=scope,
            connection=self._registry.ref(connection),
            timeout=timedelta(seconds=self._pipeline.per_call_timeout_s),
            max_results=self._pipeline.max_results_per_query,
        )
        try:
            # The MCP caller (the API required OPERATOR) is the actor of the call's audit events.
            with (
                phase_scope(MCP_PHASE),
                mcp_call(
                    call_id=call.id,
                    investigation_id=call.investigation_id,
                    actor=call.requested_by,
                    role=Role.OPERATOR,
                ),
            ):
                result = await connector.execute(query, ctx)
        except KillSwitchEngaged:
            raise WorkerCallFailedError(KILL_SWITCH_ACTIVE) from None
        except BudgetExhausted:
            raise WorkerCallFailedError(BUDGET_EXHAUSTED) from None
        except (ScopeViolation, ReadOnlyViolation):
            raise WorkerCallFailedError(POLICY_DENIED) from None
        except ConnectorError as exc:
            raise WorkerCallFailedError(type(exc).__name__) from None
        return tool.output(result).model_dump(mode="json", by_alias=True)

    # -- lookups -----------------------------------------------------------------------------

    async def _service(self, service_id: uuid.UUID) -> ServiceRecord | None:
        session: AsyncSession
        async with self._sessions() as session:
            return await ServiceRepository(session).get(service_id)

    # -- budgets -----------------------------------------------------------------------------

    async def _ledger(
        self, call: ClaimedWorkerCall, service_id: uuid.UUID, record: ServiceRecord, now: datetime
    ) -> BudgetLedger:
        if call.investigation_id is None:
            return await self._adhoc_ledger(call, service_id, now)
        return await self._investigation_ledger(call, call.investigation_id, service_id, record)

    async def _adhoc_ledger(
        self, call: ClaimedWorkerCall, service_id: uuid.UUID, now: datetime
    ) -> BudgetLedger:
        """One tool call if this call is among the caller's first N in the window, else none."""
        w = worker_call
        me = select(w.c.started_at).where(w.c.id == call.id).scalar_subquery()
        earlier = (
            select(func.count())
            .select_from(w)
            .where(
                w.c.kind == WorkerCallKind.MCP_TOOL_CALL.value,
                w.c.investigation_id.is_(None),
                w.c.requested_by == call.requested_by,
                w.c.service_id == service_id,
                w.c.started_at.is_not(None),
                w.c.started_at > now - self._mcp.adhoc_window,
                or_(w.c.error_code.is_(None), w.c.error_code.not_in(_NOT_SPENT)),
                # Ranked by claim time: concurrent calls on other replicas agree on the order.
                tuple_(w.c.started_at, w.c.id) <= tuple_(me, call.id),
            )
        )
        async with self._engine.connect() as conn:
            rank = int((await conn.execute(earlier)).scalar_one())
        if rank > self._mcp.adhoc_max_tool_calls:
            raise BudgetExhausted(ExhaustedLimit.TOOL_CALLS, MCP_PHASE)
        # One call's worth: the reserves the ledger holds back in CONTROL plus one tool call and
        # the time left until the call's deadline.
        until_deadline = max(1, math.ceil((call.deadline_at - now).total_seconds()))
        limits = BudgetLimits(
            wall_clock_s=self._budget.minimum_seconds + until_deadline,
            max_tokens=self._budget.minimum_tokens,
            max_tool_calls=self._budget.minimum_tool_calls,
            max_rounds=1,
        )
        return BudgetLedger(limits, self._budget, self._clock, started_at=now)

    async def _investigation_ledger(
        self,
        call: ClaimedWorkerCall,
        investigation_id: uuid.UUID,
        service_id: uuid.UUID,
        record: ServiceRecord,
    ) -> BudgetLedger:
        """The investigation's ledger as of now: its limits and start, with what it has spent."""
        async with self._engine.connect() as conn:
            row = (await conn.execute(_INVESTIGATION, {"id": investigation_id})).one_or_none()
            if row is None or row.service_id != service_id:
                raise WorkerCallFailedError(POLICY_DENIED)
            w = worker_call
            me = select(w.c.started_at).where(w.c.id == call.id).scalar_subquery()
            charged = (
                await conn.execute(
                    select(func.count())
                    .select_from(w)
                    .where(
                        w.c.kind == WorkerCallKind.MCP_TOOL_CALL.value,
                        w.c.investigation_id == investigation_id,
                        w.c.started_at.is_not(None),
                        or_(w.c.error_code.is_(None), w.c.error_code.not_in(_NOT_SPENT)),
                        tuple_(w.c.started_at, w.c.id) < tuple_(me, call.id),
                    )
                )
            ).scalar_one()
        snapshot = cast("dict[str, Any] | None", row.budget_snapshot)
        if snapshot:
            limits = BudgetLimits(
                wall_clock_s=int(snapshot["wallClockS"]),
                max_tokens=int(snapshot["maxTokens"]),
                max_tool_calls=int(snapshot["maxToolCalls"]),
                max_rounds=int(snapshot["maxRounds"]),
            )
            started_at = datetime.fromisoformat(str(snapshot["startedAt"]))
        else:  # not started yet: the service's budget, from now
            spec = record.definition.budget
            limits = BudgetLimits(
                wall_clock_s=spec.wall_clock_s,
                max_tokens=spec.max_tokens,
                max_tool_calls=spec.max_tool_calls,
                max_rounds=spec.max_rounds,
            )
            started_at = row.started_at or self._clock.now()
        usage = cast("dict[str, Any]", row.usage or {})
        spent = int(usage.get("tool_calls", 0)) + int(charged)
        ledger = BudgetLedger(limits, self._budget, self._clock, started_at=started_at)
        # Replay what is spent (VERIFY holds no tool calls back); raises once it is all gone.
        for _ in range(spent):
            ledger.reserve_tool_call(TracePhase.VERIFY)
        if ledger.tool_calls_available(MCP_PHASE) < 1:
            raise BudgetExhausted(ExhaustedLimit.TOOL_CALLS, MCP_PHASE)
        return ledger


def build_mcp_tool_executor(
    settings: Settings, engine: AsyncEngine, investigations: InvestigationRuntime
) -> McpToolExecutor:
    """The handler over the investigation path's decorated connectors and kill switch."""
    return McpToolExecutor(
        engine,
        investigations.registry,
        investigations.kill_switch,
        mcp=settings.mcp,
        budget=settings.budget,
        pipeline=settings.pipeline,
    )
