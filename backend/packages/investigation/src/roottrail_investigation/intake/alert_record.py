"""The common alert record every source normaliser produces (FR-002, data-model.md `Alert`).

`labels`, `annotations`, `name` and `source_url` are redacted at intake and are what gets stored.
`match_labels` are the raw source labels, kept in memory only for routing (FR-003) and the
fingerprint fallback; they are never persisted, logged or shown (`repr=False`).
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Final

from roottrail_domain.model import AlertSourceType, AlertStatus, Severity

MAX_ALERTS_PER_NOTIFICATION: Final = 1000
"""contracts/openapi.yaml `maxItems` of a webhook's `alerts`; more is a malformed payload (400)."""


class InvalidAlertPayloadError(ValueError):
    """The webhook payload is malformed (invalid JSON, schema violation, too many alerts).

    The message names the rule only, never payload content.
    """


@dataclass(frozen=True, slots=True)
class NormalisedAlert:
    """One alert of a webhook notification in the common form."""

    source_type: AlertSourceType
    source_instance: str
    """The configured source name (`roottrail.alert-sources.<name>`)."""
    source_fingerprint: str
    """From the payload, or computed from the labels when the payload has none."""
    fingerprint_computed: bool
    name: str
    status: AlertStatus
    severity: Severity
    starts_at: datetime
    ends_at: datetime | None
    """Set for resolved alerts only (a firing alert's `endsAt` is a source-side estimate)."""
    labels: Mapping[str, str]
    annotations: Mapping[str, str]
    source_url: str | None
    match_labels: Mapping[str, str] = field(repr=False, compare=False)

    @property
    def severity_rank(self) -> int:
        return self.severity.rank
