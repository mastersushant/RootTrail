"""Fail closed: a raising or timing-out redactor yields a placeholder (``REDACTION_FAILED``), a
trace step through the failure sink, and no content anywhere (result, error, logs)."""

import logging
import time
import uuid
from collections.abc import Sequence
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import AnyUrl

from roottrail_connectors.spi import (
    Capability,
    ConnectionRef,
    ConnectorResult,
    ExecutionContext,
    LogLine,
    LogsScope,
    LogsSearch,
    ResultStatus,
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
from roottrail_domain.model import EvidenceStatus
from roottrail_safety.redaction import (
    PLACEHOLDER_LINK,
    WITHHELD_QUERY,
    Finding,
    HmacPseudonymiser,
    JsonValue,
    PipelineRedactor,
    Redacted,
    RedactingConnector,
    redaction_counts,
    redaction_status,
)

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
CANARY = "jane.canary@example.com"
QUERY = LogsSearch(
    data_source="es",
    index_pattern="logs-checkout-*",
    query=f"user:{CANARY}",
    range=TimeRange(start=NOW - timedelta(minutes=10), end=NOW),
)
CTX = ExecutionContext(
    investigation_id=uuid.UUID("0193f0a0-0000-7000-8000-0000000000aa"),
    scope=ServiceScope(
        service_key="checkout",
        logs=(LogsScope(data_source="es", index_patterns=("logs-checkout-*",)),),
    ),
    connection=ConnectionRef(name="es", connector_type="elasticsearch"),
    timeout=timedelta(seconds=10),
    max_results=50,
)


def _fixture(*, error: bool = False) -> FixtureConnector:
    if error:
        rec = FixtureRecording(
            query=QUERY, error=FixtureError(kind=FixtureErrorKind.SOURCE_UNAVAILABLE)
        )
    else:
        rec = FixtureRecording(
            query=QUERY,
            result=ConnectorResult(
                status=ResultStatus.OK,
                executed_query=f'{{"query":"user:{CANARY}"}}',
                range=QUERY.range,
                records=(
                    LogLine(
                        timestamp=NOW,
                        message=f"login failed for {CANARY} password=hunter2hunter2",
                        index="logs-checkout-1",
                    ),
                ),
                next_page_token=None,
                source_link=AnyUrl("https://kibana.example/app/discover"),
                metadata={"took_ms": "3"},
            ),
        )
    return FixtureConnector((rec,), clock=lambda: NOW)


class RecordingSink:
    def __init__(self) -> None:
        self.calls: list[tuple[uuid.UUID, Capability, str]] = []

    async def redaction_failed(
        self, investigation_id: uuid.UUID, capability: Capability, reason: str
    ) -> None:
        self.calls.append((investigation_id, capability, reason))


class RaisingRedactor:
    def redact_text(self, text: str, scope: str) -> Redacted[str]:
        raise RuntimeError(f"boom while handling {text}")

    def redact_json(self, value: JsonValue, scope: str) -> Redacted[JsonValue]:
        raise RuntimeError(f"boom while handling {value}")

    def find(self, text: str) -> Sequence[Finding]:
        return ()


class SlowRedactor(RaisingRedactor):
    def redact_json(self, value: JsonValue, scope: str) -> Redacted[JsonValue]:
        time.sleep(1.0)
        return Redacted(value)

    def redact_text(self, text: str, scope: str) -> Redacted[str]:
        return Redacted(text)


def _assert_placeholder(result: ConnectorResult) -> None:
    assert redaction_status(result) is EvidenceStatus.REDACTION_FAILED
    assert result.records == ()
    assert result.status is ResultStatus.EMPTY
    assert result.executed_query == WITHHELD_QUERY
    assert str(result.source_link) == PLACEHOLDER_LINK
    assert redaction_counts(result) == {}
    assert CANARY not in result.model_dump_json()


@pytest.mark.parametrize(
    ("redactor", "reason"),
    [(RaisingRedactor(), "RuntimeError"), (SlowRedactor(), "timeout")],
    ids=["raising", "timing-out"],
)
async def test_failing_redactor_yields_placeholder_and_trace_step(
    redactor: RaisingRedactor, reason: str, caplog: pytest.LogCaptureFixture
) -> None:
    caplog.set_level(logging.DEBUG)
    sink = RecordingSink()
    connector = RedactingConnector(_fixture(), redactor, sink, timeout=timedelta(milliseconds=200))
    result = await connector.execute(QUERY, CTX)
    _assert_placeholder(result)
    assert sink.calls == [(CTX.investigation_id, Capability.LOGS_SEARCH, reason)]
    assert CANARY not in caplog.text
    assert "hunter2" not in caplog.text


async def test_successful_redaction_counts_and_status() -> None:
    sink = RecordingSink()
    redactor = PipelineRedactor(HmacPseudonymiser(b"r" * 32))
    result = await RedactingConnector(_fixture(), redactor, sink).execute(QUERY, CTX)
    dumped = result.model_dump_json()
    assert CANARY not in dumped
    assert "hunter2hunter2" not in dumped
    assert redaction_status(result) is EvidenceStatus.OK
    assert redaction_counts(result) == {"EMAIL": 2, "SECRET": 1}
    assert sink.calls == []


async def test_connector_errors_are_redacted_and_unchained() -> None:
    redactor = PipelineRedactor(HmacPseudonymiser(b"r" * 32))
    connector = RedactingConnector(_fixture(error=True), redactor, RecordingSink())
    with pytest.raises(SourceUnavailable) as raised:
        await connector.execute(QUERY, CTX)
    assert raised.value.__cause__ is None
    assert raised.value.__suppress_context__
