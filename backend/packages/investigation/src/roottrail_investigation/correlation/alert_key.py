"""data-model.md `Alert.alert_key` and the label-hash fingerprint fallback (R4, T157).

`alert_key = sha256(source_type ":" source_instance ":" source_fingerprint)` (64 hex characters).
`source_fingerprint` comes from the payload when it is usable (`normalising.payload_fingerprint`);
otherwise it is `label_fingerprint`: SHA-256 (16 hex) of the sorted label set without the volatile
labels, so the same alert re-fired from another pod or scrape target deduplicates. Volatile labels
are configurable (`roottrail.intake.volatile-labels`): exact names, or a prefix ending in `*`;
the default excludes `pod`, `instance`, `container_id` and every `__*` label. If every label is
volatile, the full label set is hashed (rather than collapsing every such alert into one key).
"""

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from roottrail_domain.model import AlertSourceType

__all__ = [
    "DEFAULT_VOLATILE_LABELS",
    "FINGERPRINT_HEX_CHARS",
    "VolatileLabels",
    "alert_key",
    "label_fingerprint",
]

DEFAULT_VOLATILE_LABELS: Final = ("pod", "instance", "container_id", "__*")
FINGERPRINT_HEX_CHARS: Final = 16
_PATTERN: Final = re.compile(r"[A-Za-z_][A-Za-z0-9_]*\*?")
"""A label name (Prometheus label name syntax), optionally ending in one `*` (prefix match)."""


def alert_key(source_type: AlertSourceType, source_instance: str, source_fingerprint: str) -> str:
    """data-model.md `Alert.alert_key` (64 hex characters)."""
    raw = f"{source_type.value}:{source_instance}:{source_fingerprint}"
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class VolatileLabels:
    """Labels left out of the fallback fingerprint: exact names, or prefixes ending in `*`."""

    patterns: tuple[str, ...] = DEFAULT_VOLATILE_LABELS

    def __post_init__(self) -> None:
        for pattern in self.patterns:
            if not _PATTERN.fullmatch(pattern):
                msg = f"invalid volatile label pattern {pattern!r} (a label name, may end in *)"
                raise ValueError(msg)

    def is_volatile(self, name: str) -> bool:
        for pattern in self.patterns:
            if pattern.endswith("*"):
                if name.startswith(pattern[:-1]):
                    return True
            elif name == pattern:
                return True
        return False


_DEFAULT: Final = VolatileLabels()


def label_fingerprint(labels: Mapping[str, str], volatile: VolatileLabels = _DEFAULT) -> str:
    """The fallback `source_fingerprint`: SHA-256 (16 hex) of the sorted stable label set."""
    stable = {k: v for k, v in labels.items() if not volatile.is_volatile(k)} or dict(labels)
    canonical = json.dumps(dict(sorted(stable.items())), separators=(",", ":"), ensure_ascii=False)
    return hashlib.sha256(canonical.encode()).hexdigest()[:FINGERPRINT_HEX_CHARS]
