"""Scope validator (T031, C6): out-of-scope data sources, matchers, ranges are rejected with
``ScopeViolation`` before any network call, and recorded as ``POLICY_DECISION(deny)``."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest

from roottrail_connectors.spi import (
    Capability,
    ConnectionRef,
    ExecutionContext,
    LabelMatcher,
    LogsScope,
    LogsSearch,
    MatchOp,
    MetricsRangeQuery,
    MetricsScope,
    ScopeViolation,
    ServiceScope,
    TimeRange,
)
from roottrail_connectors.testing.fixture_connector import FixtureConnector
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import BudgetLimits, TraceStepType
from roottrail_safety.budget import BudgetLedger, BudgetSettings
from roottrail_safety.killswitch import KillSwitchGuard, KillSwitchState
from roottrail_safety.policy import PolicyEnforcingConnector, ScopeValidator
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import InMemoryTraceWriter

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
CLOCK = FixedClock(NOW)
SCOPE = ServiceScope(
    service_key="checkout",
    metrics=(
        MetricsScope(
            data_source="prom",
            required_matchers=(LabelMatcher(label="namespace", op=MatchOp.EQ, value="shop"),),
        ),
    ),
    logs=(LogsScope(data_source="es", index_patterns=("logs-checkout-*",)),),
)


def _ctx(name: str = "prom", kind: str = "prometheus") -> ExecutionContext:
    return ExecutionContext(
        investigation_id=uuid.UUID(int=3),
        scope=SCOPE,
        connection=ConnectionRef(name=name, connector_type=kind),
        timeout=timedelta(seconds=5),
        max_results=100,
    )


def _range(minutes: int = 30, end_offset: timedelta = timedelta(0)) -> TimeRange:
    return TimeRange(start=NOW - timedelta(minutes=minutes), end=NOW + end_offset)


def test_in_scope_passes() -> None:
    validator = ScopeValidator(CLOCK)
    validator.validate(
        MetricsRangeQuery(
            data_source="prom",
            promql='sum by (pod) (rate(http_requests_total{namespace="shop"}[5m]))',
            range=_range(),
        ),
        _ctx(),
    )
    validator.validate(
        LogsSearch(
            data_source="es", index_pattern="logs-checkout-*", query="error", range=_range()
        ),
        _ctx("es", "elasticsearch"),
    )


@pytest.mark.parametrize(
    ("query", "ctx"),
    [
        (MetricsRangeQuery(data_source="prom", promql="up", range=_range()), _ctx()),
        (
            MetricsRangeQuery(data_source="prom", promql='up{namespace="other"}', range=_range()),
            _ctx(),
        ),
        (
            MetricsRangeQuery(
                data_source="prom", promql='up{namespace="shop"} or up', range=_range()
            ),
            _ctx(),
        ),
        (
            MetricsRangeQuery(data_source="prom2", promql='up{namespace="shop"}', range=_range()),
            _ctx("prom2"),
        ),
        (
            MetricsRangeQuery(data_source="prom", promql='up{namespace="shop"}', range=_range(61)),
            _ctx(),
        ),
        (
            MetricsRangeQuery(
                data_source="prom",
                promql='up{namespace="shop"}',
                range=_range(10, timedelta(minutes=6)),
            ),
            _ctx(),
        ),
        (
            LogsSearch(data_source="es", index_pattern="logs-*", query="x", range=_range()),
            _ctx("es", "elasticsearch"),
        ),
        (
            LogsSearch(data_source="es", index_pattern="_all", query="x", range=_range()),
            _ctx("es", "elasticsearch"),
        ),
    ],
)
def test_out_of_scope_rejected(
    query: MetricsRangeQuery | LogsSearch, ctx: ExecutionContext
) -> None:
    with pytest.raises(ScopeViolation):
        ScopeValidator(CLOCK).validate(query, ctx)


async def test_rejected_before_network_and_recorded() -> None:
    state = KillSwitchState(CLOCK)
    state.apply_snapshot({})
    writer = InMemoryTraceWriter(PipelineRedactor(HmacPseudonymiser(b"v" * 32)), now=CLOCK.now)
    inner = FixtureConnector(
        [], capabilities=frozenset({Capability.METRICS_RANGE_QUERY}), clock=CLOCK.now
    )
    connector = PolicyEnforcingConnector(
        inner,
        service_id=uuid.uuid4(),
        scope_validator=ScopeValidator(CLOCK),
        budget=BudgetLedger(
            BudgetLimits(wall_clock_s=480, max_tokens=50_000, max_tool_calls=5, max_rounds=3),
            BudgetSettings(),
            CLOCK,
        ),
        kill_switch=KillSwitchGuard(state),
        writer=writer,
    )
    with pytest.raises(ScopeViolation):
        await connector.execute(
            MetricsRangeQuery(data_source="prom", promql="up", range=_range()), _ctx()
        )
    assert inner.executed == []
    (step,) = writer.steps(uuid.UUID(int=3))
    assert step.type is TraceStepType.POLICY_DECISION
    assert step.content["decision"] == "deny"
    assert writer.audit_events == []
