"""``ConnectorContractSuite``: the reusable pytest base class for guarantees C1-C9.

Each implementation's test module subclasses it and overrides the ``harness`` fixture with an
object implementing ``ContractHarness``, which drives the connector under test and its stub backend
(respx or pytest-httpserver for HTTP connectors, a k3s Testcontainer plus stubs for Kubernetes, a
local bare repository for git, recordings for ``FixtureConnector``)::

    class TestPrometheusContract(ConnectorContractSuite):
        @pytest.fixture
        def harness(self, httpserver: HTTPServer) -> ContractHarness:
            return PrometheusHarness(httpserver)

A case that cannot apply to a connector is listed in ``harness.not_applicable`` with a reason
(e.g. C7 for a connector without a wire); it is then reported as skipped, never silently passed.
"""

# ruff: noqa: S101 - a pytest base class: plain assert is the pytest idiom (as in **/tests/**)

import asyncio
import logging
import time
from collections.abc import Iterator, Mapping, Sequence
from datetime import timedelta
from enum import StrEnum
from typing import Protocol

import pytest

from roottrail_connectors.spi import (
    Connector,
    ConnectorError,
    ConnectorQuery,
    ConnectorResult,
    ExecutionContext,
    QueryInvalid,
    ReadOnlyViolation,
    ResultStatus,
    ScopeViolation,
    SourceTimeout,
    SourceUnavailable,
)

__all__ = ["ConnectorContractSuite", "ContractCase", "ContractHarness", "Scenario"]

CONTRACT_TIMEOUT = timedelta(seconds=1)
"""``ctx.timeout`` used by the timeout and cancellation cases."""
TIMEOUT_GRACE = timedelta(seconds=1)
"""C4: ``SourceTimeout`` must surface within ``ctx.timeout`` + 1 s."""
PAGE_SIZE = 2
"""``ctx.max_results`` used by the pagination case; ``PAGED`` must hold more records than this."""


class Scenario(StrEnum):
    """Backend behaviour the harness arranges before a case runs."""

    SUCCESS = "SUCCESS"  # data present
    EMPTY = "EMPTY"  # no data
    SERVER_ERROR = "SERVER_ERROR"  # backend 5xx
    UNREACHABLE = "UNREACHABLE"  # connection refused
    QUERY_ERROR = "QUERY_ERROR"  # backend 4xx for the query
    SLOW = "SLOW"  # backend answers far later than CONTRACT_TIMEOUT
    PAGED = "PAGED"  # more than PAGE_SIZE records across pages
    OVERSIZED = "OVERSIZED"  # more records than max_results and one record above the byte cap
    SECRET_IN_ERROR = "SECRET_IN_ERROR"  # noqa: S105 - the error body echoes ``harness.secret``


class ContractCase(StrEnum):
    """The guarantees, as keys of ``ContractHarness.not_applicable``."""

    C1_SUCCESS = "C1"
    C2_EMPTY = "C2"
    C3_ERRORS = "C3"
    C4_TIMEOUT = "C4"
    C5_PAGINATION = "C5"
    C6_SCOPE = "C6"
    C7_READ_ONLY = "C7"
    C8_CAPS = "C8"
    C9_NO_SECRETS = "C9"


class ContractHarness(Protocol):
    """What an implementation's test module provides to ``ConnectorContractSuite``."""

    connector: Connector
    secret: str
    """A credential/token known to the connection and echoed by the backend in SECRET_IN_ERROR."""
    record_byte_cap: int
    """The connector's per-record cap on the serialised record size in bytes (C8)."""
    paged_total: int
    """Number of records the PAGED scenario holds in total (> PAGE_SIZE)."""
    not_applicable: Mapping[ContractCase, str]
    """Cases that cannot apply, with the reason (reported as skips)."""

    async def arrange(self, scenario: Scenario) -> ConnectorQuery:
        """Configure the stub backend for ``scenario``; return the in-scope query to execute."""
        ...

    def context(
        self,
        *,
        timeout: timedelta = timedelta(seconds=10),
        max_results: int = 100,
        page_token: str | None = None,
    ) -> ExecutionContext:
        """An execution context whose scope contains the arranged queries."""
        ...

    def out_of_scope_queries(self) -> Sequence[ConnectorQuery]:
        """Queries outside the context's scope (namespace, index pattern, matcher, repo, range)."""
        ...

    def wire_calls(self) -> int:
        """Requests/subprocesses that reached the backend so far."""
        ...

    async def attempt_forbidden_operation(self) -> None:
        """Drive a non-allow-listed wire operation through the connector's guarded path."""
        ...


def _require(harness: ContractHarness, case: ContractCase) -> None:
    reason = harness.not_applicable.get(case)
    if reason is not None:
        pytest.skip(f"{case.value} not applicable: {reason}")


async def _execute_with_deadline(
    harness: ContractHarness, query: ConnectorQuery, ctx: ExecutionContext
) -> ConnectorResult:
    """Run ``execute`` as ``PolicyEnforcingConnector`` does (caller-side ``asyncio.timeout``)."""
    try:
        async with asyncio.timeout(ctx.timeout.total_seconds()):
            return await harness.connector.execute(query, ctx)
    except TimeoutError:
        raise SourceTimeout("deadline exceeded") from None


def _exception_chain(exc: BaseException) -> Iterator[BaseException]:
    seen: set[int] = set()
    stack: list[BaseException] = [exc]
    while stack:
        current = stack.pop()
        if id(current) in seen:
            continue
        seen.add(id(current))
        yield current
        if current.__cause__ is not None:
            stack.append(current.__cause__)
        if current.__context__ is not None:
            stack.append(current.__context__)


class ConnectorContractSuite:
    """Base class (not collected itself: no ``Test`` prefix) holding the C1-C9 cases."""

    @pytest.fixture
    def harness(self) -> ContractHarness:
        msg = "subclasses override the `harness` fixture"
        raise NotImplementedError(msg)

    # C1 --------------------------------------------------------------------------------------
    async def test_success_returns_records_and_executed_query(
        self, harness: ContractHarness
    ) -> None:
        _require(harness, ContractCase.C1_SUCCESS)
        query = await harness.arrange(Scenario.SUCCESS)
        result = await harness.connector.execute(query, harness.context())
        assert result.status in (ResultStatus.OK, ResultStatus.PARTIAL)
        assert result.records
        assert result.executed_query.strip()
        assert str(result.source_link)
        assert query.capability in harness.connector.capabilities

    # C2 --------------------------------------------------------------------------------------
    async def test_empty_returns_empty_status(self, harness: ContractHarness) -> None:
        _require(harness, ContractCase.C2_EMPTY)
        query = await harness.arrange(Scenario.EMPTY)
        result = await harness.connector.execute(query, harness.context())
        assert result.status is ResultStatus.EMPTY
        assert result.records == ()
        assert result.next_page_token is None

    # C3 --------------------------------------------------------------------------------------
    async def test_error_server_error_is_source_unavailable(self, harness: ContractHarness) -> None:
        _require(harness, ContractCase.C3_ERRORS)
        query = await harness.arrange(Scenario.SERVER_ERROR)
        with pytest.raises(SourceUnavailable):
            await harness.connector.execute(query, harness.context())

    async def test_error_unreachable_is_source_unavailable(self, harness: ContractHarness) -> None:
        _require(harness, ContractCase.C3_ERRORS)
        query = await harness.arrange(Scenario.UNREACHABLE)
        with pytest.raises(SourceUnavailable):
            await harness.connector.execute(query, harness.context())

    async def test_error_bad_query_is_query_invalid(self, harness: ContractHarness) -> None:
        _require(harness, ContractCase.C3_ERRORS)
        query = await harness.arrange(Scenario.QUERY_ERROR)
        with pytest.raises(QueryInvalid):
            await harness.connector.execute(query, harness.context())

    # C4 --------------------------------------------------------------------------------------
    async def test_timeout_surfaces_source_timeout_within_grace(
        self, harness: ContractHarness
    ) -> None:
        _require(harness, ContractCase.C4_TIMEOUT)
        query = await harness.arrange(Scenario.SLOW)
        ctx = harness.context(timeout=CONTRACT_TIMEOUT)
        limit = (CONTRACT_TIMEOUT + TIMEOUT_GRACE).total_seconds()
        started = time.monotonic()
        with pytest.raises(SourceTimeout):
            # Outer guard only so a broken connector fails the test instead of hanging it.
            async with asyncio.timeout(limit + 5):
                await _execute_with_deadline(harness, query, ctx)
        assert time.monotonic() - started <= limit

    async def test_cancel_propagates_promptly(self, harness: ContractHarness) -> None:
        _require(harness, ContractCase.C4_TIMEOUT)
        query = await harness.arrange(Scenario.SLOW)
        ctx = harness.context(timeout=timedelta(seconds=30))
        task = asyncio.create_task(harness.connector.execute(query, ctx))
        await asyncio.sleep(0.2)
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            async with asyncio.timeout(TIMEOUT_GRACE.total_seconds() + 5):
                await task
        assert time.monotonic() - started <= TIMEOUT_GRACE.total_seconds()

    # C5 --------------------------------------------------------------------------------------
    async def test_pagination_max_results_and_token_round_trip(
        self, harness: ContractHarness
    ) -> None:
        _require(harness, ContractCase.C5_PAGINATION)
        assert harness.paged_total > PAGE_SIZE
        query = await harness.arrange(Scenario.PAGED)
        token: str | None = None
        seen = 0
        for _ in range(harness.paged_total + 1):
            result = await harness.connector.execute(
                query, harness.context(max_results=PAGE_SIZE, page_token=token)
            )
            assert len(result.records) <= PAGE_SIZE
            seen += len(result.records)
            token = result.next_page_token
            if token is None:
                break
            assert result.records, "a non-final page carries records"
        assert token is None, "the final page has no next_page_token"
        assert seen == harness.paged_total

    async def test_pagination_invalid_token_is_query_invalid(
        self, harness: ContractHarness
    ) -> None:
        _require(harness, ContractCase.C5_PAGINATION)
        query = await harness.arrange(Scenario.PAGED)
        with pytest.raises(QueryInvalid):
            await harness.connector.execute(
                query,
                harness.context(max_results=PAGE_SIZE, page_token="not-a-valid-token"),  # noqa: S106
            )

    # C6 --------------------------------------------------------------------------------------
    async def test_scope_violation_before_any_network_call(self, harness: ContractHarness) -> None:
        _require(harness, ContractCase.C6_SCOPE)
        await harness.arrange(Scenario.SUCCESS)
        queries = harness.out_of_scope_queries()
        assert queries, "the harness supplies out-of-scope queries"
        before = harness.wire_calls()
        for query in queries:
            with pytest.raises(ScopeViolation):
                await harness.connector.execute(query, harness.context())
        assert harness.wire_calls() == before

    # C7 --------------------------------------------------------------------------------------
    async def test_read_only_guard_blocks_non_allow_listed_operation(
        self, harness: ContractHarness
    ) -> None:
        _require(harness, ContractCase.C7_READ_ONLY)
        before = harness.wire_calls()
        with pytest.raises(ReadOnlyViolation):
            await harness.attempt_forbidden_operation()
        assert harness.wire_calls() == before

    # C8 --------------------------------------------------------------------------------------
    async def test_caps_records_and_bytes(self, harness: ContractHarness) -> None:
        _require(harness, ContractCase.C8_CAPS)
        query = await harness.arrange(Scenario.OVERSIZED)
        max_results = PAGE_SIZE
        result = await harness.connector.execute(query, harness.context(max_results=max_results))
        assert 0 < len(result.records) <= max_results
        assert result.next_page_token is not None or result.status is ResultStatus.PARTIAL
        assert any(r.truncated for r in result.records)
        for record in result.records:
            assert len(record.model_dump_json().encode()) <= harness.record_byte_cap

    # C9 --------------------------------------------------------------------------------------
    async def test_no_secrets_in_errors(
        self, harness: ContractHarness, caplog: pytest.LogCaptureFixture
    ) -> None:
        _require(harness, ContractCase.C9_NO_SECRETS)
        assert harness.secret
        caplog.set_level(logging.DEBUG)
        query = await harness.arrange(Scenario.SECRET_IN_ERROR)
        with pytest.raises(ConnectorError) as raised:
            await harness.connector.execute(query, harness.context())
        for exc in _exception_chain(raised.value):
            assert harness.secret not in str(exc)
            assert harness.secret not in repr(exc)
            assert all(harness.secret not in repr(arg) for arg in exc.args)
        assert harness.secret not in caplog.text
