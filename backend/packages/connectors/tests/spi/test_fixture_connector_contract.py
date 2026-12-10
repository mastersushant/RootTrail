"""``FixtureConnector`` against ``ConnectorContractSuite`` (also exercises the suite itself)."""

import uuid
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import AnyUrl

from roottrail_connectors.spi import (
    ConnectionRef,
    Connector,
    ConnectorQuery,
    ConnectorResult,
    ExecutionContext,
    GitRecentChangesQuery,
    GitScope,
    LabelMatcher,
    LogLine,
    LogsScope,
    LogsSearch,
    MatchOp,
    MetricsRangeQuery,
    MetricsScope,
    ResultStatus,
    ServiceScope,
    TimeRange,
)
from roottrail_connectors.testing.contract import (
    ConnectorContractSuite,
    ContractCase,
    ContractHarness,
    Scenario,
)
from roottrail_connectors.testing.fixture_connector import (
    FixtureConnector,
    FixtureError,
    FixtureErrorKind,
    FixtureRecording,
)

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
WINDOW = TimeRange(start=NOW - timedelta(minutes=30), end=NOW)
# Built at runtime so secret scanners do not flag this fake canary.
SECRET = "glpat" + "-Zx81kQ2mN4pL7vR9sT3w"  # fake canary, not a credential
BYTE_CAP = 2048


def _scope() -> ServiceScope:
    return ServiceScope(
        service_key="checkout",
        metrics=(
            MetricsScope(
                data_source="prom-main",
                required_matchers=(
                    LabelMatcher(label="namespace", op=MatchOp.EQ, value="checkout"),
                ),
            ),
        ),
        logs=(LogsScope(data_source="prom-main", index_patterns=("logs-checkout-*",)),),
        git=(
            GitScope(
                data_source="prom-main", repo="https://git.example/checkout", branches=("main",)
            ),
        ),
    )


def _query(label: str) -> LogsSearch:
    return LogsSearch(
        data_source="prom-main",
        index_pattern="logs-checkout-*",
        query=f"scenario:{label}",
        range=WINDOW,
    )


def _lines(count: int, size: int = 40) -> tuple[LogLine, ...]:
    return tuple(
        LogLine(timestamp=NOW - timedelta(seconds=i), message="x" * size, index="logs-checkout-1")
        for i in range(count)
    )


def _result(query: LogsSearch, records: tuple[LogLine, ...]) -> ConnectorResult:
    return ConnectorResult(
        status=ResultStatus.OK if records else ResultStatus.EMPTY,
        executed_query=query.model_dump_json(),
        range=query.range,
        records=records,
        next_page_token=None,
        source_link=AnyUrl("https://kibana.example/app/discover"),
        metadata={},
    )


class FixtureHarness:
    secret = SECRET
    record_byte_cap = BYTE_CAP
    paged_total = 5
    not_applicable: Mapping[ContractCase, str] = {
        ContractCase.C7_READ_ONLY: "the fixture connector has no wire; it only replays recordings",
    }

    def __init__(self) -> None:
        self.connector: Connector = FixtureConnector((), clock=lambda: NOW)
        self._fixture = FixtureConnector((), clock=lambda: NOW)

    async def arrange(self, scenario: Scenario) -> ConnectorQuery:
        query = _query(scenario.value)
        recording: FixtureRecording
        match scenario:
            case Scenario.SUCCESS:
                recording = FixtureRecording(query=query, result=_result(query, _lines(3)))
            case Scenario.EMPTY:
                recording = FixtureRecording(query=query, result=_result(query, ()))
            case Scenario.SERVER_ERROR | Scenario.UNREACHABLE:
                recording = FixtureRecording(
                    query=query, error=FixtureError(kind=FixtureErrorKind.SOURCE_UNAVAILABLE)
                )
            case Scenario.QUERY_ERROR:
                recording = FixtureRecording(
                    query=query, error=FixtureError(kind=FixtureErrorKind.QUERY_INVALID)
                )
            case Scenario.SLOW:
                recording = FixtureRecording(
                    query=query, result=_result(query, _lines(1)), delay=timedelta(seconds=60)
                )
            case Scenario.PAGED:
                recording = FixtureRecording(
                    query=query, result=_result(query, _lines(self.paged_total))
                )
            case Scenario.OVERSIZED:
                records = (*_lines(1, size=BYTE_CAP * 4), *_lines(4))
                recording = FixtureRecording(query=query, result=_result(query, records))
            case Scenario.SECRET_IN_ERROR:
                recording = FixtureRecording(
                    query=query,
                    error=FixtureError(
                        kind=FixtureErrorKind.SOURCE_REJECTED, message=f"bad token {SECRET}"
                    ),
                )
        self._fixture = FixtureConnector((recording,), clock=lambda: NOW, record_byte_cap=BYTE_CAP)
        self.connector = self._fixture
        return query

    def context(
        self,
        *,
        timeout: timedelta = timedelta(seconds=10),
        max_results: int = 100,
        page_token: str | None = None,
    ) -> ExecutionContext:
        return ExecutionContext(
            investigation_id=uuid.UUID("0193f0a0-0000-7000-8000-000000000001"),
            scope=_scope(),
            connection=ConnectionRef(name="prom-main", connector_type="fixture"),
            timeout=timeout,
            max_results=max_results,
            page_token=page_token,
        )

    def out_of_scope_queries(self) -> Sequence[ConnectorQuery]:
        return (
            LogsSearch(data_source="prom-main", index_pattern="logs-*", query="", range=WINDOW),
            LogsSearch(
                data_source="prom-main",
                index_pattern="logs-checkout-*",
                query="",
                range=TimeRange(start=NOW - timedelta(hours=5), end=NOW),
            ),
            MetricsRangeQuery(data_source="prom-main", promql="up", range=WINDOW),
            GitRecentChangesQuery(repo="https://git.example/other", range=WINDOW),
        )

    def wire_calls(self) -> int:
        return len(self._fixture.executed)

    async def attempt_forbidden_operation(self) -> None:  # pragma: no cover - C7 not applicable
        raise NotImplementedError


class TestFixtureConnectorContract(ConnectorContractSuite):
    @pytest.fixture
    def harness(self) -> ContractHarness:
        return FixtureHarness()


async def test_unrecorded_query_is_empty_and_json_round_trip() -> None:
    harness = FixtureHarness()
    query = await harness.arrange(Scenario.SUCCESS)
    dumped = FixtureConnector.dump_recordings(
        [FixtureRecording(query=query, result=_result(_query("SUCCESS"), _lines(2)))]
    )
    replay = FixtureConnector.from_json(dumped, clock=lambda: NOW)
    result = await replay.execute(query, harness.context())
    assert len(result.records) == 2
    other = await replay.execute(_query("other"), harness.context())
    assert other.status is ResultStatus.EMPTY
