"""Shared harness for the Elasticsearch and OpenSearch contract tests (T060).

Data scenarios (success, empty, pagination, caps, query errors) run against a real Testcontainers
cluster seeded here; fault scenarios a real cluster cannot produce on demand (5xx, slow answers,
an error body echoing a credential) run against a threaded pytest-httpserver stub. Both go
through the real ``ReadOnlyTransport`` of ``roottrail_safety.policy``, as wiring builds it.
"""

import json
import socket
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
from pytest_httpserver import HTTPServer
from testcontainers.community.elasticsearch import ElasticSearchContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.wait_strategies import HttpWaitStrategy
from werkzeug import Request, Response

from roottrail_app.testing.images import TestImages
from roottrail_connectors.elasticsearch import SearchConnector, SearchFlavour
from roottrail_connectors.spi import (
    ConnectionRef,
    ConnectorQuery,
    ExecutionContext,
    LogsScope,
    LogsSearch,
    ServiceScope,
    TimeRange,
)
from roottrail_connectors.testing.contract import ContractCase, Scenario
from roottrail_safety.policy import ELASTICSEARCH_RULES, ReadOnlyGuard, ReadOnlyTransport

NOW = datetime.now(UTC).replace(microsecond=0)
WINDOW = TimeRange(start=NOW - timedelta(minutes=30), end=NOW)
INDEX = f"app-logs-{NOW:%Y.%m.%d}"
PATTERN = "app-logs-*"
SECRET = "glpat" + "-S3archB4ck3ndT0k3nQ9"  # fake canary, built at runtime for secret scanners
BYTE_CAP = 4096
PAGED_TOTAL = 5
CONNECTION = "logs-main"


def _docs() -> list[dict[str, Any]]:
    docs: list[dict[str, Any]] = []

    def add(scenario: str, i: int, message: str, **extra: Any) -> None:
        ts = NOW - timedelta(minutes=1, seconds=7 * len(docs))
        docs.append(
            {
                "@timestamp": ts.isoformat().replace("+00:00", "Z"),
                "scenario": scenario,
                "level": "error" if i % 2 == 0 else "warn",
                "message": message,
                "kubernetes": {"namespace": "podinfo", "pod": f"podinfo-{i}"},
                **extra,
            }
        )

    for i in range(3):
        add("success", i, f"upstream timeout after {100 + i}ms calling 10.0.4.{i}")
    for i in range(PAGED_TOTAL):
        add("paged", i, f"request {i} failed with status 503")
    add("oversized", 0, "x" * (BYTE_CAP * 4))
    for i in range(1, 4):
        add("oversized", i, f"small line {i}", extra_field="y" * 2000)
    # Outside the window: never returned.
    docs.append(
        {
            "@timestamp": (NOW - timedelta(hours=3)).isoformat(),
            "scenario": "success",
            "message": "old line",
        }
    )
    return docs


def _seed(url: str) -> None:
    with httpx.Client(base_url=url, timeout=60) as client:
        mapping = {
            "mappings": {
                "properties": {
                    "@timestamp": {"type": "date"},
                    "scenario": {"type": "keyword"},
                    "level": {"type": "keyword"},
                    "message": {"type": "text"},
                }
            },
            "settings": {"number_of_shards": 1, "number_of_replicas": 0},
        }
        client.put(f"/{INDEX}", json=mapping).raise_for_status()
        lines = []
        for doc in _docs():
            lines.append(json.dumps({"index": {"_index": INDEX}}))
            lines.append(json.dumps(doc))
        response = client.post(
            "/_bulk?refresh=true",
            content="\n".join(lines) + "\n",
            headers={"Content-Type": "application/x-ndjson"},
        )
        response.raise_for_status()
        assert response.json()["errors"] is False


@pytest.fixture(scope="session")
def elasticsearch_url() -> Iterator[str]:
    container = ElasticSearchContainer(TestImages.ELASTICSEARCH, mem_limit="1g")
    container.with_env("ES_JAVA_OPTS", "-Xms512m -Xmx512m")
    with container:
        url = f"http://{container.get_container_host_ip()}:{container.get_exposed_port(9200)}"
        _seed(url)
        yield url


@pytest.fixture(scope="session")
def opensearch_url() -> Iterator[str]:
    # Plain DockerContainer: the community OpenSearchContainer uses a deprecated wait decorator
    # (a DeprecationWarning, which ``filterwarnings = error`` turns into a failure).
    container = DockerContainer(
        TestImages.OPENSEARCH,
        env={
            "discovery.type": "single-node",
            "DISABLE_SECURITY_PLUGIN": "true",
            "DISABLE_INSTALL_DEMO_CONFIG": "true",
            "OPENSEARCH_JAVA_OPTS": "-Xms512m -Xmx512m",
        },
        ports=[9200],
        mem_limit="1g",
        _wait_strategy=HttpWaitStrategy(9200, "/_cluster/health"),
    )
    with container:
        url = f"http://{container.get_container_host_ip()}:{container.get_exposed_port(9200)}"
        _seed(url)
        yield url


class CountingTransport(httpx.AsyncBaseTransport):
    """Counts the requests that got past the guard (``wire_calls``)."""

    def __init__(self) -> None:
        self.calls = 0
        self._inner = httpx.AsyncHTTPTransport()

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.calls += 1
        return await self._inner.handle_async_request(request)

    async def aclose(self) -> None:
        await self._inner.aclose()


def _closed_port() -> int:
    with socket.socket() as sock:
        sock.bind(("localhost", 0))
        return int(sock.getsockname()[1])


def _scope() -> ServiceScope:
    return ServiceScope(
        service_key="podinfo",
        logs=(LogsScope(data_source=CONNECTION, index_patterns=(PATTERN,)),),
    )


class SearchHarness:
    secret = SECRET
    record_byte_cap = BYTE_CAP
    paged_total = PAGED_TOTAL
    not_applicable: Mapping[ContractCase, str] = {}

    def __init__(
        self,
        flavour: SearchFlavour,
        cluster_url: str,
        stub: HTTPServer,
        release: threading.Event,
    ) -> None:
        self._flavour = flavour
        self._cluster_url = cluster_url
        self._stub = stub
        self._release = release
        self._counter = CountingTransport()
        self._created: list[SearchConnector] = []
        self.connector = self._connector(cluster_url)

    async def aclose(self) -> None:
        for connector in self._created:
            await connector.aclose()

    def _connector(self, url: str) -> SearchConnector:
        self._counter = CountingTransport()
        host = httpx.URL(url).host
        guard = ReadOnlyGuard(
            self._flavour.value, ELASTICSEARCH_RULES, allowed_hosts=[host, "localhost"]
        )
        connector = SearchConnector(
            flavour=self._flavour,
            base_url=url,
            transport=ReadOnlyTransport(guard, inner=self._counter),
            headers={"Authorization": f"Bearer {SECRET}"},
            record_byte_cap=BYTE_CAP,
            clock=lambda: NOW,
        )
        self._created.append(connector)
        return connector

    def _query(self, scenario: str) -> LogsSearch:
        return LogsSearch(
            data_source=CONNECTION, index_pattern=PATTERN, query=scenario, range=WINDOW
        )

    def _product_headers(self) -> dict[str, str]:
        if self._flavour is SearchFlavour.ELASTICSEARCH:
            return {"X-Elastic-Product": "Elasticsearch"}
        return {}

    async def arrange(self, scenario: Scenario) -> ConnectorQuery:
        stub = self._stub
        stub.clear()
        self.connector = self._connector(self._cluster_url)
        endpoint = stub.expect_request(f"/{PATTERN}/_search")
        match scenario:
            case Scenario.SUCCESS:
                return self._query("scenario:success")
            case Scenario.EMPTY:
                return self._query("scenario:nothing-matches")
            case Scenario.PAGED:
                return self._query("scenario:paged")
            case Scenario.OVERSIZED:
                return self._query("scenario:oversized")
            case Scenario.QUERY_ERROR:
                return self._query("level:(")
            case Scenario.UNREACHABLE:
                self.connector = self._connector(f"http://localhost:{_closed_port()}")
                return self._query("scenario:success")
            case Scenario.SERVER_ERROR:
                endpoint.respond_with_json(
                    {"error": {"type": "node_not_connected_exception"}, "status": 503},
                    status=503,
                    headers=self._product_headers(),
                )
            case Scenario.SLOW:
                headers = self._product_headers()

                def slow(_: Request) -> Response:
                    self._release.wait(timeout=10)
                    return Response(
                        json.dumps({"hits": {"hits": []}}),
                        content_type="application/json",
                        headers=headers,
                    )

                endpoint.respond_with_handler(slow)
            case Scenario.SECRET_IN_ERROR:
                endpoint.respond_with_json(
                    {
                        "error": {
                            "type": "security_exception",
                            "reason": f"unable to authenticate token [{SECRET}]",
                        },
                        "status": 401,
                    },
                    status=401,
                    headers=self._product_headers(),
                )
        self.connector = self._connector(stub.url_for("/").rstrip("/"))
        return self._query("scenario:success")

    def context(
        self,
        *,
        timeout: timedelta = timedelta(seconds=10),
        max_results: int = 100,
        page_token: str | None = None,
    ) -> ExecutionContext:
        return ExecutionContext(
            investigation_id=uuid.UUID("0193f0a0-0000-7000-8000-000000000060"),
            scope=_scope(),
            connection=ConnectionRef(name=CONNECTION, connector_type=self._flavour.value),
            timeout=timeout,
            max_results=max_results,
            page_token=page_token,
        )

    def out_of_scope_queries(self) -> Sequence[ConnectorQuery]:
        def logs(pattern: str, data_source: str = CONNECTION, **kw: Any) -> LogsSearch:
            return LogsSearch(
                data_source=data_source,
                index_pattern=pattern,
                query="",
                range=kw.get("range", WINDOW),
            )

        return (
            logs("other-logs-*"),
            logs("*"),
            logs(".security-7"),
            logs("app-logs-*,other-*"),
            logs(PATTERN, data_source="logs-other"),
            logs(PATTERN, range=TimeRange(start=NOW - timedelta(hours=5), end=NOW)),
        )

    def wire_calls(self) -> int:
        return self._counter.calls + len(self._stub.log)

    async def attempt_forbidden_operation(self) -> None:
        # Through the vendor client that the connector wired to the guarded transport.
        client: Any = self.connector._backend._client
        await client.indices.delete(index=INDEX)


@pytest.fixture
def release() -> Iterator[threading.Event]:
    event = threading.Event()
    yield event
    event.set()


@pytest.fixture
def stub_server(release: threading.Event) -> Iterator[HTTPServer]:
    server = HTTPServer(host="localhost", threaded=True)
    server.start()
    yield server
    release.set()
    server.clear()
    server.stop()


@pytest.fixture
async def make_search_harness(
    stub_server: HTTPServer, release: threading.Event
) -> AsyncIterator[Callable[[SearchFlavour, str], SearchHarness]]:
    made: list[SearchHarness] = []

    def make(flavour: SearchFlavour, url: str) -> SearchHarness:
        harness = SearchHarness(flavour, url, stub_server, release)
        made.append(harness)
        return harness

    yield make
    release.set()
    for harness in made:
        await harness.aclose()
