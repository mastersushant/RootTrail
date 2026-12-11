"""Error-signature clustering of log lines (research R4 GATHER step, R15).

A signature is the message with its variable parts masked (UUIDs, hex ids, IP addresses, numbers,
quoted strings, URLs' query strings), so ``timeout after 3021ms calling 10.0.4.7`` and
``timeout after 15ms calling 10.0.4.9`` cluster together. Clusters are reported in
``ConnectorResult.metadata["signature_clusters"]`` (redacted by ``RedactingConnector`` like every
other result field), largest first, so the evidence summary stays bounded.
"""

import json
import re
from collections import Counter
from collections.abc import Iterable
from typing import Final

from roottrail_connectors.spi import LogLine

__all__ = ["MAX_CLUSTERS", "cluster_signatures", "signature"]

MAX_CLUSTERS: Final = 10
_MAX_SIGNATURE: Final = 200

_MASKS: Final = (
    (re.compile(r"\b[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}\b"), "<uuid>"),  # noqa: E501
    (re.compile(r"\b\d{4}-\d{2}-\d{2}[T ][0-9:.]+(?:Z|[+-]\d{2}:?\d{2})?"), "<ts>"),
    (re.compile(r"\b(?:\d{1,3}\.){3}\d{1,3}(?::\d+)?\b"), "<ip>"),
    (re.compile(r"\?[^\s\"']*"), "?<qs>"),
    (re.compile(r"\"(?:[^\"\\]|\\.)*\"|'(?:[^'\\]|\\.)*'"), "<str>"),
    (re.compile(r"\b(?=[0-9a-fA-F]*\d)[0-9a-fA-F]{8,}\b"), "<hex>"),
    (re.compile(r"\b\d+(?:\.\d+)?(?:ms|s|m|h|b|kb|mb|gb|%)?\b", re.IGNORECASE), "<n>"),
    (re.compile(r"\s+"), " "),
)  # fmt: skip


def signature(message: str) -> str:
    """The message with variable parts masked, trimmed to a bounded length."""
    text = message[:2000]
    for pattern, replacement in _MASKS:
        text = pattern.sub(replacement, text)
    return text.strip()[:_MAX_SIGNATURE]


def cluster_signatures(lines: Iterable[LogLine], *, limit: int = MAX_CLUSTERS) -> str:
    """JSON list of ``{"signature", "count"}`` for the ``limit`` largest clusters."""
    counts = Counter(signature(line.message) for line in lines)
    ranked = sorted(counts.items(), key=lambda item: (-item[1], item[0]))[:limit]
    return json.dumps(
        [{"signature": sig, "count": count} for sig, count in ranked], ensure_ascii=False
    )
