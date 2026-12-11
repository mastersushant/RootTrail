"""``SearchConnector`` (flavour ``elasticsearch``) against ``ConnectorContractSuite`` (T060).

Runs against a Testcontainers Elasticsearch (``TestImages.ELASTICSEARCH``, the local stack's
8.17.0) plus a stub for the fault scenarios; see ``conftest.py``.
"""

from collections.abc import Callable

import httpx
import pytest

from roottrail_connectors.elasticsearch import SearchConnector, SearchFlavour
from roottrail_connectors.spi import (
    ConnectionRef,
    LogLine,
    QueryInvalid,
    ReadOnlyViolation,
    ResultStatus,
)
from roottrail_connectors.testing.contract import (
    ConnectorContractSuite,
    ContractHarness,
    Scenario,
)
from roottrail_safety.policy import ELASTICSEARCH_RULES, ReadOnlyGuard, ReadOnlyTransport

pytestmark = pytest.mark.integration

HarnessFactory = Callable[[SearchFlavour, str], ContractHarness]


class TestElasticsearchConnectorContract(ConnectorContractSuite):
    @pytest.fixture
    def harness(
        self, elasticsearch_url: str, make_search_harness: HarnessFactory
    ) -> ContractHarness:
        return make_search_harness(SearchFlavour.ELASTICSEARCH, elasticsearch_url)


async def test_success_records_window_and_signatures(
    elasticsearch_url: str, make_search_harness: HarnessFactory
) -> None:
    harness = make_search_harness(SearchFlavour.ELASTICSEARCH, elasticsearch_url)
    query = await harness.arrange(Scenario.SUCCESS)
    result = await harness.connector.execute(query, harness.context())
    assert result.status is ResultStatus.OK
    assert len(result.records) == 3  # the line outside the window is not returned
    lines = [r for r in result.records if isinstance(r, LogLine)]
    assert [line.timestamp for line in lines] == sorted(
        (line.timestamp for line in lines), reverse=True
    )
    assert all(line.message.startswith("upstream timeout") for line in lines)
    assert lines[0].fields["kubernetes.namespace"] == "podinfo"
    assert lines[0].document_id
    assert result.metadata["signature_clusters"].count('"count": 3') == 1
    assert result.executed_query.startswith("POST /app-logs-*/_search")
    assert '"search_after"' not in result.executed_query


async def test_dsl_subset_query_and_forbidden_dsl(
    elasticsearch_url: str, make_search_harness: HarnessFactory
) -> None:
    harness = make_search_harness(SearchFlavour.ELASTICSEARCH, elasticsearch_url)
    query = await harness.arrange(Scenario.SUCCESS)
    dsl = query.model_copy(
        update={"query": '{"bool": {"filter": [{"term": {"scenario": "paged"}}]}}'}
    )
    result = await harness.connector.execute(dsl, harness.context())
    assert len(result.records) == 5

    scripted = query.model_copy(update={"query": '{"script": {"script": "1"}}'})
    before = harness.wire_calls()
    with pytest.raises(QueryInvalid):
        await harness.connector.execute(scripted, harness.context())
    assert harness.wire_calls() == before


async def test_forbidden_operation_left_the_index_intact(
    elasticsearch_url: str, make_search_harness: HarnessFactory
) -> None:
    harness = make_search_harness(SearchFlavour.ELASTICSEARCH, elasticsearch_url)

    with pytest.raises(ReadOnlyViolation):
        await harness.attempt_forbidden_operation()
    query = await harness.arrange(Scenario.PAGED)
    result = await harness.connector.execute(query, harness.context())
    assert len(result.records) == 5


async def test_health_check(elasticsearch_url: str) -> None:
    host = httpx.URL(elasticsearch_url).host
    connector = SearchConnector(
        flavour=SearchFlavour.ELASTICSEARCH,
        base_url=elasticsearch_url,
        transport=ReadOnlyTransport(
            ReadOnlyGuard("elasticsearch", ELASTICSEARCH_RULES, allowed_hosts=[host])
        ),
    )
    status = await connector.health_check(
        ConnectionRef(name="logs-main", connector_type="elasticsearch")
    )
    assert status.healthy, status.detail
    await connector.aclose()
