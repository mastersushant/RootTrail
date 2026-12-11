"""``SearchConnector`` (flavour ``opensearch``) against ``ConnectorContractSuite`` (T060).

Runs against a Testcontainers OpenSearch (``TestImages.OPENSEARCH``, pinned in T004a) plus a stub
for the fault scenarios; see ``conftest.py``.
"""

from collections.abc import Callable

import httpx
import pytest

from roottrail_connectors.elasticsearch import SearchConnector, SearchFlavour
from roottrail_connectors.spi import ConnectionRef, LogLine, ReadOnlyViolation, ResultStatus
from roottrail_connectors.testing.contract import (
    ConnectorContractSuite,
    ContractHarness,
    Scenario,
)
from roottrail_safety.policy import ELASTICSEARCH_RULES, ReadOnlyGuard, ReadOnlyTransport

pytestmark = pytest.mark.integration

HarnessFactory = Callable[[SearchFlavour, str], ContractHarness]


class TestOpenSearchConnectorContract(ConnectorContractSuite):
    @pytest.fixture
    def harness(self, opensearch_url: str, make_search_harness: HarnessFactory) -> ContractHarness:
        return make_search_harness(SearchFlavour.OPENSEARCH, opensearch_url)


async def test_success_records_and_type(
    opensearch_url: str, make_search_harness: HarnessFactory
) -> None:
    harness = make_search_harness(SearchFlavour.OPENSEARCH, opensearch_url)
    assert harness.connector.type == "opensearch"
    query = await harness.arrange(Scenario.SUCCESS)
    result = await harness.connector.execute(query, harness.context())
    assert result.status is ResultStatus.OK
    assert len(result.records) == 3
    assert all(isinstance(r, LogLine) for r in result.records)
    assert result.metadata["flavour"] == "opensearch"


async def test_forbidden_operation_left_the_index_intact(
    opensearch_url: str, make_search_harness: HarnessFactory
) -> None:
    harness = make_search_harness(SearchFlavour.OPENSEARCH, opensearch_url)
    with pytest.raises(ReadOnlyViolation):
        await harness.attempt_forbidden_operation()
    query = await harness.arrange(Scenario.PAGED)
    result = await harness.connector.execute(query, harness.context())
    assert len(result.records) == 5


async def test_health_check(opensearch_url: str) -> None:
    host = httpx.URL(opensearch_url).host
    connector = SearchConnector(
        flavour=SearchFlavour.OPENSEARCH,
        base_url=opensearch_url,
        transport=ReadOnlyTransport(
            ReadOnlyGuard("opensearch", ELASTICSEARCH_RULES, allowed_hosts=[host])
        ),
    )
    status = await connector.health_check(
        ConnectionRef(name="logs-main", connector_type="opensearch")
    )
    assert status.healthy, status.detail
    await connector.aclose()
