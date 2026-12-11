"""Elasticsearch / OpenSearch log-search connector (elasticsearch-py 8.x and opensearch-py)."""

from roottrail_connectors.elasticsearch.search_connector import (
    DEFAULT_MESSAGE_FIELDS,
    DEFAULT_RECORD_BYTE_CAP,
    SearchConnector,
    SearchFlavour,
)
from roottrail_connectors.elasticsearch.signatures import cluster_signatures, signature

__all__ = [
    "DEFAULT_MESSAGE_FIELDS",
    "DEFAULT_RECORD_BYTE_CAP",
    "SearchConnector",
    "SearchFlavour",
    "cluster_signatures",
    "signature",
]
