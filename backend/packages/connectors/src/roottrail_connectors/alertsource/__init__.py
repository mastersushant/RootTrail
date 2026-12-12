"""Alert-source silences reader (httpx): read-only, for acknowledgement tracking (FR-036, R20).

Not an evidence ``Connector``: it implements the ``roottrail_domain.ports`` protocol
``SilenceSource`` and uses the same read-only guard (connector-spi.md).
"""

from roottrail_connectors.alertsource.silences_reader import (
    DEFAULT_MAX_SILENCES,
    DEFAULT_TIMEOUT,
    SILENCES_PATHS,
    SilenceEndpoint,
    SilenceRead,
    SilencesReader,
)

__all__ = [
    "DEFAULT_MAX_SILENCES",
    "DEFAULT_TIMEOUT",
    "SILENCES_PATHS",
    "SilenceEndpoint",
    "SilenceRead",
    "SilencesReader",
]
