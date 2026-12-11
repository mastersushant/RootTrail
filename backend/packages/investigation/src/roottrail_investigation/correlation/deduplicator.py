"""Minimal alert deduplication (R4, FR-004 part 1; hardened in US5 by T158).

`alert_key = sha256(source_type ":" source_instance ":" source_fingerprint)`. A notification whose
key has an alert row inside its dedup scope (`dedup_open`) updates that row and never inserts a row
or opens an investigation, so Alertmanager's repeat notifications (every `repeat_interval`) do not
duplicate work:

- firing: `notification_count + 1`, `last_seen_at`, `status = FIRING`;
- resolved: `status = RESOLVED` and `ends_at`, and the dedup scope of the key closes
  (`dedup_open = false`), so the key is not deduplicated forever: a later firing notification with
  the same key is a new alert and opens a new investigation. A resolved notification for a key
  whose scope is already closed (a re-sent resolve) is deduplicated against that latest row and
  changes nothing.

Runs in `roottrail-api` inside the intake transaction, under the service's grouping lock.
"""

import hashlib
from dataclasses import dataclass
from datetime import datetime

from roottrail_domain.model import AlertSourceType, AlertStatus
from roottrail_investigation.correlation.alert_store import AlertStore, OpenAlert


def alert_key(source_type: AlertSourceType, source_instance: str, source_fingerprint: str) -> str:
    """data-model.md `Alert.alert_key` (64 hex characters)."""
    raw = f"{source_type.value}:{source_instance}:{source_fingerprint}"
    return hashlib.sha256(raw.encode()).hexdigest()


@dataclass(frozen=True, slots=True)
class Repeat:
    """What a deduplicated notification carries."""

    status: AlertStatus
    ends_at: datetime | None
    received_at: datetime


class Deduplicator:
    async def deduplicate(self, store: AlertStore, key: str, repeat: Repeat) -> OpenAlert | None:
        """Update and return the known alert of `key`, or `None` when the key is new."""
        existing = await store.find_open_alert(key)
        if existing is None:
            if repeat.status is AlertStatus.RESOLVED:
                closed = await store.find_closed_alert(key)
                if closed is not None and closed.status is AlertStatus.RESOLVED:
                    return closed  # a re-sent resolve of an alert already closed
            return None
        if repeat.status is AlertStatus.RESOLVED:
            await store.record_repeat(
                existing.id,
                status=AlertStatus.RESOLVED,
                ends_at=repeat.ends_at,
                seen_at=None,
                count=False,
                close=True,
            )
        else:
            await store.record_repeat(
                existing.id,
                status=AlertStatus.FIRING,
                ends_at=None,
                seen_at=repeat.received_at,
                count=True,
            )
        return existing
