"""PolicyEnforcingConnector: kill switch and budget refusals happen before the call and are traced;
an allowed call counts one tool call."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from roottrail_connectors.spi import (
    Capability,
    ConnectionRef,
    ExecutionContext,
    LabelMatcher,
    MatchOp,
    MetricsRangeQuery,
    MetricsScope,
    ResultStatus,
    ServiceScope,
    TimeRange,
)
from roottrail_connectors.testing.fixture_connector import FixtureConnector
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import BudgetLimits, ExhaustedLimit, TraceStepType
from roottrail_safety.budget import BudgetExhausted, BudgetLedger, BudgetSettings
from roottrail_safety.killswitch import (
    GLOBAL_SCOPE,
    KillSwitchEngaged,
    KillSwitchGuard,
    KillSwitchState,
)
from roottrail_safety.policy import PolicyEnforcingConnector, ScopeValidator
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import InMemoryTraceWriter

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
INV = uuid.UUID(int=5)
CTX = ExecutionContext(
    investigation_id=INV,
    scope=ServiceScope(
        service_key="svc",
        metrics=(
            MetricsScope(
                data_source="prom",
                required_matchers=(LabelMatcher(label="ns", op=MatchOp.EQ, value="a"),),
            ),
        ),
    ),
    connection=ConnectionRef(name="prom", connector_type="prometheus"),
    timeout=timedelta(seconds=5),
    max_results=10,
)
QUERY = MetricsRangeQuery(
    data_source="prom",
    promql='up{ns="a"}',
    range=TimeRange(start=NOW - timedelta(minutes=5), end=NOW),
)


def _build(
    active: dict[str, bool], tool_calls: int = 5
) -> tuple[PolicyEnforcingConnector, FixtureConnector, InMemoryTraceWriter, BudgetLedger]:
    clock = FixedClock(NOW)
    state = KillSwitchState(clock)
    state.apply_snapshot(active)
    writer = InMemoryTraceWriter(PipelineRedactor(HmacPseudonymiser(b"p" * 32)), now=clock.now)
    inner = FixtureConnector(
        [], capabilities=frozenset({Capability.METRICS_RANGE_QUERY}), clock=clock.now
    )
    ledger = BudgetLedger(
        BudgetLimits(wall_clock_s=480, max_tokens=50_000, max_tool_calls=tool_calls, max_rounds=3),
        BudgetSettings(),
        clock,
    )
    connector = PolicyEnforcingConnector(
        inner,
        service_id=uuid.uuid4(),
        scope_validator=ScopeValidator(clock),
        budget=ledger,
        kill_switch=KillSwitchGuard(state),
        writer=writer,
    )
    return connector, inner, writer, ledger


async def test_allowed_call_counts_a_tool_call() -> None:
    connector, inner, writer, ledger = _build({})
    result = await connector.execute(QUERY, CTX)
    assert result.status is ResultStatus.EMPTY
    assert len(inner.executed) == 1
    assert ledger.usage().tool_calls == 1
    assert writer.steps(INV) == []


async def test_kill_switch_refuses_before_the_call() -> None:
    connector, inner, writer, _ = _build({GLOBAL_SCOPE: True})
    with pytest.raises(KillSwitchEngaged):
        await connector.execute(QUERY, CTX)
    assert inner.executed == []
    (step,) = writer.steps(INV)
    assert step.type is TraceStepType.KILL_SWITCH


async def test_budget_refuses_before_the_call() -> None:
    connector, inner, writer, _ = _build({}, tool_calls=4)  # 3 held back for VERIFY
    await connector.execute(QUERY, CTX)
    with pytest.raises(BudgetExhausted) as raised:
        await connector.execute(QUERY, CTX)
    assert raised.value.limit is ExhaustedLimit.TOOL_CALLS
    assert len(inner.executed) == 1
    (step,) = writer.steps(INV)
    assert step.type is TraceStepType.BUDGET_EVENT
