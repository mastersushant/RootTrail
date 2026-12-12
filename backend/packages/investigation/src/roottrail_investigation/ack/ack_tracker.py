"""``AckTracker``: Alertmanager / Grafana silences as alert acknowledgements (FR-036, research R20).

Scheduled every 30 s in ``roottrail-worker``. Each tick, per configured alert source:

1. the alerts of that source received in the last 24 h without a silence are loaded (index
   ``alert_unsilenced_idx``); with none, the source is not read at all;
2. the source's silences are read through the ``SilenceSource`` port (the read-only
   ``SilencesReader``, audited ``EXTERNAL_CALL``); a failing source is logged and skipped;
3. an alert is covered by a silence whose matchers all match its labels (Alertmanager semantics:
   ``=``, ``!=``, ``=~``, ``!~``; regexes fully anchored; a missing label is the empty string), that
   has started (``startsAt <= now``, not ``pending``) and that was in force while the alert fired
   (``endsAt > alert.starts_at``, and ``startsAt < alert.ends_at`` once resolved). Expired silences
   count. The earliest covering silence wins, and
   ``silenced_at = max(silence.startsAt, alert.starts_at)``;
4. ``SqlAckTrackerStore.record_silence`` sets ``Alert.silenced_at``/``silence_ref``
   (``<source_instance>:<silenceId>``) once, moves ``Alert.acknowledged_at`` to
   ``least(silenced_at, investigation.human_action_at)`` (only ever earlier;
   ``ack_source=ALERTMANAGER_SILENCE``, ``acknowledged_by`` = the redacted ``createdBy``), and
   recomputes the investigation's acknowledgement with the Phase 4
   ``recompute_investigation_acknowledgement`` (earliest member alert; ``resolver`` only from an SSO
   or Mattermost identity, never from a silence ``createdBy``).

Alert labels are stored redacted (intake scope ``alert-source:<name>``). Equality matcher values
are redacted the same way before matching, so a silence on a sensitive value still matches its
pseudonymised label; ``createdBy`` (free text, may be an e-mail) is redacted before it is stored.
"""

import asyncio
import logging
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Protocol, cast
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_connectors.spi import ConnectorError
from roottrail_domain.clock import Clock
from roottrail_domain.model import Silence, SilenceMatcher
from roottrail_domain.ports import SilenceSource
from roottrail_investigation.ack.acknowledgement_service import (
    recompute_investigation_acknowledgement,
)
from roottrail_investigation.intake.normalising import intake_scope
from roottrail_safety.redaction import Redactor

__all__ = [
    "ACK_TRACKER_INTERVAL",
    "ACK_WINDOW",
    "AckTracker",
    "AckTrackerStore",
    "SilenceMatch",
    "SqlAckTrackerStore",
    "UnsilencedAlert",
    "covering_silence",
    "matcher_matches",
    "silence_matches",
]

ACK_TRACKER_INTERVAL: Final = timedelta(seconds=30)
ACK_WINDOW: Final = timedelta(hours=24)
DEFAULT_BATCH_LIMIT: Final = 2000
_log = logging.getLogger(__name__)


@dataclass(frozen=True, slots=True)
class UnsilencedAlert:
    """An alert row without a silence (labels as stored: redacted)."""

    id: UUID
    investigation_id: UUID | None
    labels: Mapping[str, str]
    starts_at: datetime
    ends_at: datetime | None = None


@dataclass(frozen=True, slots=True)
class SilenceMatch:
    silenced_at: datetime
    silence_ref: str
    created_by: str


class AckTrackerStore(Protocol):
    async def unsilenced_alerts(
        self, source_instance: str, since: datetime, limit: int
    ) -> Sequence[UnsilencedAlert]:
        """Alerts of ``source_instance`` first received at or after ``since`` with no silence."""
        ...

    async def record_silence(
        self, alert_id: UUID, *, silenced_at: datetime, silence_ref: str, created_by: str
    ) -> bool:
        """Record the alert's silence (once) and its acknowledgement; ``False`` if the alert
        already had a silence."""
        ...


# --- matcher semantics ----------------------------------------------------------------------------


def _regex_matches(pattern: str, value: str) -> bool | None:
    try:
        return re.fullmatch(f"(?:{pattern})", value) is not None
    except re.error:
        return None


def matcher_matches(matcher: SilenceMatcher, labels: Mapping[str, str]) -> bool:
    """Alertmanager matcher semantics; an invalid regex never matches (either polarity)."""
    value = labels.get(matcher.name, "")
    if matcher.is_regex:
        hit = _regex_matches(matcher.value, value)
        if hit is None:
            return False
    else:
        hit = value == matcher.value
    return hit if matcher.is_equal else not hit


def silence_matches(silence: Silence, labels: Mapping[str, str]) -> bool:
    """All matchers match; a silence without matchers matches nothing."""
    return bool(silence.matchers) and all(matcher_matches(m, labels) for m in silence.matchers)


def covering_silence(
    alert: UnsilencedAlert, silences: Sequence[Silence], now: datetime
) -> SilenceMatch | None:
    """The earliest silence covering ``alert`` (``silenced_at`` = max(startsAt, alert start))."""
    best: tuple[datetime, str, Silence] | None = None
    for silence in silences:
        if silence.state == "pending" or silence.starts_at > now:
            continue
        if silence.ends_at <= alert.starts_at:
            continue  # ended before the alert fired
        if alert.ends_at is not None and silence.starts_at >= alert.ends_at:
            continue  # started after the alert resolved
        if not silence_matches(silence, alert.labels):
            continue
        silenced_at = max(silence.starts_at, alert.starts_at)
        key = (silenced_at, silence.id, silence)
        if best is None or key[:2] < best[:2]:
            best = key
    if best is None:
        return None
    silenced_at, _, silence = best
    return SilenceMatch(
        silenced_at=silenced_at,
        silence_ref=f"{silence.source_instance}:{silence.id}",
        created_by=silence.created_by,
    )


# --- the tracker ----------------------------------------------------------------------------------


class AckTracker:
    """The periodic silences poll (``tick`` never raises; ``run_once`` returns the count)."""

    def __init__(
        self,
        source: SilenceSource,
        store: AckTrackerStore,
        redactor: Redactor,
        clock: Clock,
        source_instances: Sequence[str],
        *,
        window: timedelta = ACK_WINDOW,
        batch_limit: int = DEFAULT_BATCH_LIMIT,
    ) -> None:
        self._source = source
        self._store = store
        self._redactor = redactor
        self._clock = clock
        self._sources = tuple(source_instances)
        self._window = window
        self._limit = batch_limit

    async def tick(self) -> None:
        """Scheduler entry point: an exception would stop the worker, so it is logged."""
        try:
            await self.run_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the next tick tries again
            _log.warning("silences poll failed", extra={"error": type(exc).__name__})

    async def run_once(self) -> int:
        """Poll every configured source once; the number of alerts newly marked silenced."""
        recorded = 0
        for source_instance in self._sources:
            recorded += await self._poll(source_instance)
        return recorded

    async def _poll(self, source_instance: str) -> int:
        now = self._clock.now()
        alerts = await self._store.unsilenced_alerts(
            source_instance, now - self._window, self._limit
        )
        if not alerts:
            return 0
        try:
            snapshot = await self._source.silences(source_instance)
        except ConnectorError as exc:
            _log.warning(
                "silences of an alert source not readable",
                extra={"source": source_instance, "error": type(exc).__name__},
            )
            return 0
        if snapshot.truncated:
            _log.warning("silences list truncated", extra={"source": source_instance})
        scope = intake_scope(source_instance)
        silences = [self._comparable(s, scope) for s in snapshot.silences]
        recorded = 0
        for alert in alerts:
            match = covering_silence(alert, silences, now)
            if match is None:
                continue
            created_by = self._redactor.redact_text(match.created_by, scope).value
            if await self._store.record_silence(
                alert.id,
                silenced_at=match.silenced_at,
                silence_ref=match.silence_ref,
                created_by=created_by,
            ):
                recorded += 1
        return recorded

    def _comparable(self, silence: Silence, scope: str) -> Silence:
        """Equality matcher values redacted exactly like the stored labels (``redact_json`` of
        ``{name: value}`` in the intake scope); regex matchers are kept as written."""
        matchers: list[SilenceMatcher] = []
        for matcher in silence.matchers:
            if matcher.is_regex:
                matchers.append(matcher)
                continue
            redacted = self._redactor.redact_json({matcher.name: matcher.value}, scope).value
            item = cast("dict[str, object]", redacted).get(matcher.name, matcher.value)
            value = item if isinstance(item, str) else str(item)
            matchers.append(matcher.model_copy(update={"value": value}))
        return silence.model_copy(update={"matchers": tuple(matchers)})


# --- SQL store ------------------------------------------------------------------------------------

_UNSILENCED: Final = text(
    "SELECT id, investigation_id, labels, starts_at, ends_at FROM roottrail.alert "
    "WHERE source_instance = :source AND silenced_at IS NULL AND first_received_at >= :since "
    "ORDER BY first_received_at DESC LIMIT :limit"
)
_SET_SILENCE: Final = text(
    "UPDATE roottrail.alert SET silenced_at = :at, silence_ref = :ref "
    "WHERE id = :id AND silenced_at IS NULL RETURNING investigation_id"
)
_ACK_FROM_SILENCE: Final = text(
    "UPDATE roottrail.alert SET acknowledged_at = :at, ack_source = 'ALERTMANAGER_SILENCE', "
    "acknowledged_by = :by WHERE id = :id AND (acknowledged_at IS NULL OR acknowledged_at > :at)"
)
# least(silenced_at, human_action_at): an earlier investigation-level human action wins.
_ACK_FROM_HUMAN_ACTION: Final = text(
    "UPDATE roottrail.alert AS a SET acknowledged_at = i.human_action_at, "
    "ack_source = i.human_action_source, acknowledged_by = i.human_action_by "
    "FROM roottrail.investigation AS i "
    "WHERE a.id = :id AND i.id = a.investigation_id AND i.human_action_at IS NOT NULL "
    "AND (a.acknowledged_at IS NULL OR a.acknowledged_at > i.human_action_at)"
)


class SqlAckTrackerStore:
    """``AckTrackerStore`` over the ``roottrail_app`` engine (one transaction per alert)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def unsilenced_alerts(
        self, source_instance: str, since: datetime, limit: int
    ) -> Sequence[UnsilencedAlert]:
        params = {"source": source_instance, "since": since, "limit": limit}
        async with self._engine.connect() as conn:
            rows = (await conn.execute(_UNSILENCED, params)).mappings().all()
        return [
            UnsilencedAlert(
                id=row["id"],
                investigation_id=row["investigation_id"],
                labels=_labels(row["labels"]),
                starts_at=row["starts_at"],
                ends_at=row["ends_at"],
            )
            for row in rows
        ]

    async def record_silence(
        self, alert_id: UUID, *, silenced_at: datetime, silence_ref: str, created_by: str
    ) -> bool:
        async with self._engine.begin() as conn:
            row = (
                await conn.execute(
                    _SET_SILENCE, {"id": alert_id, "at": silenced_at, "ref": silence_ref}
                )
            ).first()
            if row is None:
                return False
            params = {"id": alert_id, "at": silenced_at, "by": created_by or None}
            await conn.execute(_ACK_FROM_SILENCE, params)
            await conn.execute(_ACK_FROM_HUMAN_ACTION, {"id": alert_id})
            investigation_id = cast("UUID | None", row[0])
            if investigation_id is not None:
                await recompute_investigation_acknowledgement(conn, investigation_id)
        return True


def _labels(value: Any) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    return {str(k): str(v) for k, v in cast("dict[object, object]", value).items()}
