"""Alert deduplication (R4, FR-004 part 1; T077, hardened by T158).

`alert_key` (`correlation.alert_key`) identifies an alert. The canonical dedup scope of a key
(data-model.md `Alert.alert_key`): at most one alert row per key among alerts whose investigation
is `QUEUED`, `RUNNING` or `REPORTING`, or ended less than `Service.correlation_window_s` ago (the
partial unique index `alert (alert_key) WHERE dedup_open`). A notification whose key has a row in
that scope updates the row and never inserts one or opens an investigation, so Alertmanager's
repeat notifications (every `repeat_interval`) do not duplicate work:

- firing: `notification_count + 1`, `last_seen_at`, `status = FIRING` (a re-fire after the
  investigation completed stays on its row, it is not a new late member);
- resolved: `status = RESOLVED` and `ends_at`; the scope does not close on a resolve (it follows
  the investigation), so a flapping alert is still one alert.

Before the lookup the scope is closed if it has passed (`AlertStore.close_expired`: the
investigation ended more than the window ago, or, for an alert without an investigation such as
`NOT_ONBOARDED`, `last_seen_at` is older than the window; default 600 s without a service). A later
notification is then a new alert row and opens or joins a new group (a recurrence). A resolved
notification for a key without an open row updates the key's latest row (a resolve that arrives
after its scope closed, or a re-sent resolve) instead of creating a resolved alert.

Runs in `roottrail-api` inside the intake transaction, under the service's grouping lock, so
concurrent deliveries of the same key are serialised and never insert twice.
"""

from dataclasses import dataclass
from datetime import datetime

from roottrail_domain.model import AlertStatus
from roottrail_investigation.correlation.alert_key import alert_key
from roottrail_investigation.correlation.alert_store import AlertStore, OpenAlert

__all__ = ["Deduplicator", "Repeat", "alert_key"]


@dataclass(frozen=True, slots=True)
class Repeat:
    """What a deduplicated notification carries."""

    status: AlertStatus
    ends_at: datetime | None
    received_at: datetime


class Deduplicator:
    async def deduplicate(self, store: AlertStore, key: str, repeat: Repeat) -> OpenAlert | None:
        """Update and return the known alert of `key`, or `None` when the key is new."""
        await store.close_expired(key, repeat.received_at)
        existing = await store.find_open_alert(key)
        if existing is None:
            if repeat.status is AlertStatus.RESOLVED:
                closed = await store.find_closed_alert(key)
                if closed is not None:
                    if closed.status is not AlertStatus.RESOLVED:
                        await store.record_repeat(
                            closed.id,
                            status=AlertStatus.RESOLVED,
                            ends_at=repeat.ends_at,
                            seen_at=None,
                            count=False,
                        )
                    return closed
            return None
        if repeat.status is AlertStatus.RESOLVED:
            await store.record_repeat(
                existing.id,
                status=AlertStatus.RESOLVED,
                ends_at=repeat.ends_at,
                seen_at=None,
                count=False,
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
