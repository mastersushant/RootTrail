"""``PrometheusConnector`` against ``ConnectorContractSuite`` (T059).

The backend is a pytest-httpserver Prometheus stub (threaded, one per test) with fault injection;
the connector gets the real ``ReadOnlyTransport`` of ``roottrail_safety.policy``, as wiring does.
"""

import json
import socket
import threading
import uuid
from collections.abc import AsyncIterator, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pytest_httpserver import HTTPServer
from werkzeug import Request, Response

from roottrail_connectors.prometheus import PrometheusConnector, auto_step
from roottrail_connectors.spi import (
    ConnectionRef,
    ConnectorQuery,
    ExecutionContext,
    LabelMatcher,
    LogsSearch,
    MatchOp,
    MetricsInstantQuery,
    MetricsRangeQuery,
    MetricsScope,
    QueryInvalid,
    ReadOnlyViolation,
    ResultStatus,
    Series,
    ServiceScope,
    TimeRange,
)
from roottrail_connectors.testing.contract import (
    ConnectorContractSuite,
    ContractCase,
    ContractHarness,
    Scenario,
)
from roottrail_safety.policy import PROMETHEUS_RULES, ReadOnlyGuard, ReadOnlyTransport

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
WINDOW = TimeRange(start=NOW - timedelta(minutes=30), end=NOW)
SECRET = "glpat" + "-Pr0m3th3usT0k3nXyZ12"  # fake canary, built at runtime for secret scanners
BYTE_CAP = 4096
PROMQL = 'sum by (pod) (rate(http_requests_total{namespace="podinfo",code=~"5.."}[5m]))'


def _scope() -> ServiceScope:
    return ServiceScope(
        service_key="podinfo",
        metrics=(
            MetricsScope(
                data_source="prom-main",
                required_matchers=(
                    LabelMatcher(label="namespace", op=MatchOp.EQ, value="podinfo"),
                ),
            ),
        ),
    )


def _matrix(count: int, points: int = 5) -> dict[str, Any]:
    start = WINDOW.start.timestamp()
    return {
        "status": "success",
        "data": {
            "resultType": "matrix",
            "result": [
                {
                    "metric": {"pod": f"podinfo-{i}", "namespace": "podinfo"},
                    "values": [[start + 15 * j, str(0.5 * j)] for j in range(points)],
                }
                for i in range(count)
            ],
        },
    }


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("localhost", 0))
        return int(sock.getsockname()[1])


_CREATED: list[PrometheusConnector] = []


def _connector(base_url: str, **kwargs: Any) -> PrometheusConnector:
    guard = ReadOnlyGuard("prometheus", PROMETHEUS_RULES, allowed_hosts=["localhost"])
    connector = PrometheusConnector(
        base_url=base_url,
        transport=ReadOnlyTransport(guard),
        headers={"Authorization": f"Bearer {SECRET}"},
        record_byte_cap=BYTE_CAP,
        clock=lambda: NOW,
        **kwargs,
    )
    _CREATED.append(connector)
    return connector


@pytest.fixture(autouse=True)
async def _close_connectors() -> AsyncIterator[None]:
    yield
    while _CREATED:
        await _CREATED.pop().aclose()


class PrometheusHarness:
    secret = SECRET
    record_byte_cap = BYTE_CAP
    paged_total = 5
    not_applicable: Mapping[ContractCase, str] = {}

    def __init__(self, server: HTTPServer, release: threading.Event) -> None:
        self._server = server
        self._release = release
        self.connector = _connector(server.url_for("/"))

    def _query(self) -> MetricsRangeQuery:
        return MetricsRangeQuery(data_source="prom-main", promql=PROMQL, range=WINDOW)

    async def arrange(self, scenario: Scenario) -> ConnectorQuery:
        server = self._server
        server.clear()
        self.connector = _connector(server.url_for("/"))
        endpoint = server.expect_request("/api/v1/query_range", method="GET")
        match scenario:
            case Scenario.SUCCESS:
                endpoint.respond_with_json(_matrix(3))
            case Scenario.EMPTY:
                endpoint.respond_with_json(
                    {"status": "success", "data": {"resultType": "matrix", "result": []}}
                )
            case Scenario.SERVER_ERROR:
                endpoint.respond_with_data("upstream down", status=503)
            case Scenario.UNREACHABLE:
                self.connector = _connector(f"http://localhost:{_closed_port()}")
            case Scenario.QUERY_ERROR:
                endpoint.respond_with_json(
                    {"status": "error", "errorType": "bad_data", "error": "parse error"},
                    status=400,
                )
            case Scenario.SLOW:

                def slow(_: Request) -> Response:
                    self._release.wait(timeout=10)
                    return Response(json.dumps(_matrix(1)), content_type="application/json")

                endpoint.respond_with_handler(slow)
            case Scenario.PAGED:
                endpoint.respond_with_json(_matrix(self.paged_total))
            case Scenario.OVERSIZED:
                body = _matrix(4)
                body["data"]["result"][0]["values"] = [
                    [WINDOW.start.timestamp() + i, str(i * 1.5)] for i in range(1800)
                ]
                endpoint.respond_with_json(body)
            case Scenario.SECRET_IN_ERROR:
                endpoint.respond_with_json(
                    {
                        "status": "error",
                        "errorType": f"bad_data {SECRET}",
                        "error": f"invalid bearer {SECRET}",
                    },
                    status=400,
                )
        return self._query()

    def context(
        self,
        *,
        timeout: timedelta = timedelta(seconds=10),
        max_results: int = 100,
        page_token: str | None = None,
    ) -> ExecutionContext:
        return ExecutionContext(
            investigation_id=uuid.UUID("0193f0a0-0000-7000-8000-000000000059"),
            scope=_scope(),
            connection=ConnectionRef(name="prom-main", connector_type="prometheus"),
            timeout=timeout,
            max_results=max_results,
            page_token=page_token,
        )

    def out_of_scope_queries(self) -> Sequence[ConnectorQuery]:
        return (
            # selector without the required namespace matcher
            MetricsRangeQuery(data_source="prom-main", promql="up", range=WINDOW),
            # another namespace
            MetricsRangeQuery(
                data_source="prom-main", promql='up{namespace="payments"}', range=WINDOW
            ),
            # a second selector escaping the scope
            MetricsInstantQuery(
                data_source="prom-main",
                promql='up{namespace="podinfo"} + on() group_left node_load1',
                range=WINDOW,
            ),
            # another data source
            MetricsRangeQuery(
                data_source="prom-other", promql='up{namespace="podinfo"}', range=WINDOW
            ),
            # beyond the look-back cap
            MetricsRangeQuery(
                data_source="prom-main",
                promql='up{namespace="podinfo"}',
                range=TimeRange(start=NOW - timedelta(hours=6), end=NOW),
            ),
        )

    def wire_calls(self) -> int:
        return len(self._server.log)

    async def attempt_forbidden_operation(self) -> None:
        await self.connector._raw_request("POST", "/api/v1/admin/tsdb/delete_series")


@pytest.fixture
def release() -> Iterator[threading.Event]:
    event = threading.Event()
    yield event
    event.set()


@pytest.fixture
def prom_server(release: threading.Event) -> Iterator[HTTPServer]:
    server = HTTPServer(host="localhost", threaded=True)
    server.start()
    yield server
    release.set()
    server.clear()
    server.stop()


class TestPrometheusConnectorContract(ConnectorContractSuite):
    @pytest.fixture
    def harness(self, prom_server: HTTPServer, release: threading.Event) -> ContractHarness:
        return PrometheusHarness(prom_server, release)


# -- implementation-specific behaviour -----------------------------------------------------------


def test_auto_step_caps_points_and_rounds_to_nice_values() -> None:
    hour = TimeRange(start=NOW - timedelta(hours=1), end=NOW)
    assert auto_step(hour, None, 500) == timedelta(seconds=10)  # 3600/499 = 7.2 s -> 10 s
    assert auto_step(hour, timedelta(seconds=1), 500) == timedelta(seconds=10)
    assert auto_step(hour, timedelta(seconds=30), 500) == timedelta(seconds=30)
    day = TimeRange(start=NOW - timedelta(days=1), end=NOW)
    assert auto_step(day, None, 500) == timedelta(minutes=5)
    tiny = TimeRange(start=NOW, end=NOW)
    assert auto_step(tiny, None, 500) == timedelta(seconds=1)


async def test_range_query_request_executed_query_and_metadata(
    prom_server: HTTPServer, release: threading.Event
) -> None:
    harness = PrometheusHarness(prom_server, release)
    query = await harness.arrange(Scenario.SUCCESS)
    result = await harness.connector.execute(query, harness.context())
    assert result.status is ResultStatus.OK
    assert len(result.records) == 3
    assert all(isinstance(r, Series) for r in result.records)
    request, _ = prom_server.log[-1]
    assert request.args["query"] == PROMQL
    assert request.args["step"] == "5"  # 1800 s / 499 -> 3.6 s -> 5 s
    assert request.headers["Authorization"] == f"Bearer {SECRET}"
    assert result.executed_query.startswith("GET /api/v1/query_range?query=")
    assert PROMQL in result.executed_query
    assert result.metadata["step_s"] == "5"
    assert str(result.source_link).startswith(prom_server.url_for("/graph"))


async def test_instant_query_vector(prom_server: HTTPServer, release: threading.Event) -> None:
    harness = PrometheusHarness(prom_server, release)
    prom_server.expect_request("/api/v1/query").respond_with_json(
        {
            "status": "success",
            "data": {
                "resultType": "vector",
                "result": [
                    {"metric": {"pod": "a"}, "value": [NOW.timestamp(), "0.25"]},
                    {"metric": {"pod": "b"}, "value": [NOW.timestamp(), "NaN"]},
                    {"metric": {"pod": "c"}, "value": [NOW.timestamp(), "+Inf"]},
                ],
            },
        }
    )
    query = MetricsInstantQuery(
        data_source="prom-main", promql='up{namespace="podinfo"}', range=WINDOW
    )
    result = await harness.connector.execute(query, harness.context())
    assert result.status is ResultStatus.OK
    series = [r for r in result.records if isinstance(r, Series)]
    assert [len(s.points) for s in series] == [1, 0, 0]  # non-finite samples are dropped (T098)
    assert series[0].points[0].value == 0.25
    assert prom_server.log[-1][0].args["time"] == "2026-12-10T12:00:00.000Z"


async def test_page_token_of_another_query_is_rejected(
    prom_server: HTTPServer, release: threading.Event
) -> None:
    harness = PrometheusHarness(prom_server, release)
    query = await harness.arrange(Scenario.PAGED)
    first = await harness.connector.execute(query, harness.context(max_results=2))
    assert first.next_page_token is not None
    other = query.model_copy(update={"promql": 'up{namespace="podinfo"}'})
    with pytest.raises(QueryInvalid):
        await harness.connector.execute(
            other, harness.context(max_results=2, page_token=first.next_page_token)
        )


async def test_link_template_placeholders(prom_server: HTTPServer) -> None:
    template = (
        "https://grafana.example/explore?left=%7B%22queries%22:%5B%7B%22expr%22:{expr_json}%7D%5D,"
        "%22range%22:%7B%22from%22:%22{start_ms}%22,%22to%22:%22{end_ms}%22%7D%7D"
    )
    prom_server.expect_request("/api/v1/query_range").respond_with_json(_matrix(1))
    connector = _connector(prom_server.url_for("/"), link_template=template)
    harness = PrometheusHarness(prom_server, threading.Event())
    query = MetricsRangeQuery(data_source="prom-main", promql=PROMQL, range=WINDOW)
    result = await connector.execute(query, harness.context())
    link = str(result.source_link)
    assert link.startswith("https://grafana.example/explore?left=")
    assert str(int(WINDOW.start.timestamp() * 1000)) in link
    assert "{expr_json}" not in link
    assert "%22sum%20by" in link


async def test_redirect_is_refused(prom_server: HTTPServer) -> None:
    prom_server.expect_request("/api/v1/query_range").respond_with_data(
        "", status=302, headers={"Location": "http://elsewhere.invalid/api/v1/query_range"}
    )
    connector = _connector(prom_server.url_for("/"))
    harness = PrometheusHarness(prom_server, threading.Event())
    query = MetricsRangeQuery(data_source="prom-main", promql=PROMQL, range=WINDOW)
    with pytest.raises(ReadOnlyViolation):
        await connector.execute(query, harness.context())


async def test_health_check(prom_server: HTTPServer) -> None:
    prom_server.expect_request("/api/v1/series").respond_with_json(
        {"status": "success", "data": [{"__name__": "up", "job": "prometheus"}]}
    )
    ref = ConnectionRef(name="prom-main", connector_type="prometheus")
    healthy = await _connector(prom_server.url_for("/")).health_check(ref)
    assert healthy.healthy
    down = await _connector(f"http://localhost:{_closed_port()}").health_check(ref)
    assert not down.healthy
    assert SECRET not in down.detail


async def test_other_capability_is_query_invalid(prom_server: HTTPServer) -> None:
    harness = PrometheusHarness(prom_server, threading.Event())
    query = LogsSearch(data_source="prom-main", index_pattern="logs-*", query="", range=WINDOW)
    with pytest.raises(QueryInvalid):
        await harness.connector.execute(query, harness.context())
    assert not prom_server.log


def test_repr_hides_credentials() -> None:
    connector = _connector("http://localhost:9090")
    assert SECRET not in repr(connector)
    assert isinstance(connector._client, httpx.AsyncClient)
