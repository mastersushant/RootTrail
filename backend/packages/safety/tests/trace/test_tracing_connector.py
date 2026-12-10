"""``TracingConnector`` writes TOOL_CALL/TOOL_RESULT steps and EXTERNAL_CALL READ events."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import AnyUrl

from roottrail_connectors.spi import (
    ConnectionRef,
    ConnectorResult,
    ExecutionContext,
    LogLine,
    LogsScope,
    LogsSearch,
    ResultStatus,
    ScopeViolation,
    ServiceScope,
    SourceUnavailable,
    TimeRange,
)
from roottrail_connectors.testing.fixture_connector import (
    FixtureConnector,
    FixtureError,
    FixtureErrorKind,
    FixtureRecording,
)
from roottrail_domain.model import (
    AuditAction,
    AuditClassification,
    TracePhase,
    TraceStepType,
)
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import (
    ChainVerifier,
    InMemoryTraceWriter,
    TracingConnector,
    phase_scope,
)

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
WINDOW = TimeRange(start=NOW - timedelta(minutes=5), end=NOW)
OK_QUERY = LogsSearch(data_source="es", index_pattern="logs-a-*", query="ok", range=WINDOW)
BAD_QUERY = LogsSearch(data_source="es", index_pattern="logs-a-*", query="down", range=WINDOW)
CTX = ExecutionContext(
    investigation_id=uuid.uuid4(),
    scope=ServiceScope(
        service_key="svc", logs=(LogsScope(data_source="es", index_patterns=("logs-a-*",)),)
    ),
    connection=ConnectionRef(name="es", connector_type="elasticsearch"),
    timeout=timedelta(seconds=5),
    max_results=10,
)


def _connector() -> FixtureConnector:
    result = ConnectorResult(
        status=ResultStatus.OK,
        executed_query='{"q":"ok"}',
        range=WINDOW,
        records=(LogLine(timestamp=NOW, message="boom", index="logs-a-1"),),
        next_page_token=None,
        source_link=AnyUrl("https://kibana.example/x"),
        metadata={},
    )
    return FixtureConnector(
        (
            FixtureRecording(query=OK_QUERY, result=result),
            FixtureRecording(
                query=BAD_QUERY, error=FixtureError(kind=FixtureErrorKind.SOURCE_UNAVAILABLE)
            ),
        ),
        connector_type="elasticsearch",
        clock=lambda: NOW,
    )


@pytest.fixture
def writer() -> InMemoryTraceWriter:
    return InMemoryTraceWriter(PipelineRedactor(HmacPseudonymiser(b"x" * 32)))


async def test_success_records_call_result_and_read_audit(writer: InMemoryTraceWriter) -> None:
    traced = TracingConnector(_connector(), writer)
    with phase_scope(TracePhase.REFINE):
        await traced.execute(OK_QUERY, CTX)
    steps = writer.steps(CTX.investigation_id)
    assert [s.type for s in steps] == [TraceStepType.TOOL_CALL, TraceStepType.TOOL_RESULT]
    assert {s.phase for s in steps} == {TracePhase.REFINE}
    assert steps[0].tool_calls == 1
    assert steps[1].content["record_count"] == 1
    assert "boom" not in str(steps[1].content)  # records live in the evidence item
    assert ChainVerifier.verify_steps(steps).ok
    (event,) = writer.audit_events
    assert event.action is AuditAction.EXTERNAL_CALL
    assert event.classification is AuditClassification.READ
    assert event.investigation_id == CTX.investigation_id


async def test_source_error_is_traced_and_audited(writer: InMemoryTraceWriter) -> None:
    with pytest.raises(SourceUnavailable):
        await TracingConnector(_connector(), writer).execute(BAD_QUERY, CTX)
    steps = writer.steps(CTX.investigation_id)
    assert steps[-1].content["error"] == "SourceUnavailable"
    assert len(writer.audit_events) == 1


async def test_refusal_before_the_wire_is_not_an_external_call(
    writer: InMemoryTraceWriter,
) -> None:
    outside = LogsSearch(data_source="es", index_pattern="secrets-*", query="", range=WINDOW)
    with pytest.raises(ScopeViolation):
        await TracingConnector(_connector(), writer).execute(outside, CTX)
    assert writer.steps(CTX.investigation_id)[-1].content["reached_source"] is False
    assert writer.audit_events == []
