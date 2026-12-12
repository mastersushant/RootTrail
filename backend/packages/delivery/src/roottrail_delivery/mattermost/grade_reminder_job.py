"""``GradeReminderJob``: one grade reminder per ungraded investigation (FR-029, research R13/R20).

Scheduled hourly in ``roottrail-worker``. A candidate is an investigation that ended
(``COMPLETED``/``HALTED``/``FAILED``), whose RCA was delivered, resolved at least 24 h ago
(``reminder_delay``; within ``lookback``), that has no grade with a verdict and no
``reminder_sent_at``. Resolution is the KPI rule (SC-008 grading rate): the latest ``ends_at``
of the member alerts, once every member alert is ``RESOLVED``. For each:

1. ``Investigation.reminder_sent_at`` is **claimed first** (``UPDATE ... WHERE reminder_sent_at IS
   NULL``, still ungraded): of two replicas or two ticks only one sends, so a reminder is never
   sent twice. If nothing could be sent the claim is released and a later tick tries again; a crash
   between claim and send loses that reminder rather than duplicating it;
2. with a ``resolver`` (set by T115/T143 from an SSO or Mattermost identity only) whose Mattermost
   user id is known, a direct message through ``ChatDelivery.send_direct``. The id is
   ``Investigation.resolver_chat_user_id`` (revision 0011: stored when the resolver's own
   Mattermost Acknowledge, grade or usefulness click was accepted in ``roottrail-api``), else the
   ``ResolverDirectory`` (by default the resolver itself when it is a Mattermost user id):
   the ``ChatWriteGuard`` resolver-DM rule allows a direct channel only between the bot and that
   user;
3. otherwise (or if the DM is refused or fails) a reply in the RCA's own thread, and only when that
   thread is in the service's **shadow** channel: never the incident channel. Without such a thread
   nothing is sent (the claim is released: a resolver may become known later).
"""

import asyncio
import logging
import re
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Final, Protocol

from pydantic import AwareDatetime
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_delivery.mattermost.mattermost_chat_delivery import PLATFORM
from roottrail_delivery.spi import (
    ChannelRef,
    ChatDelivery,
    DeliveryError,
    DeliveryReceipt,
    FrozenModel,
    UserRef,
)
from roottrail_domain.clock import Clock
from roottrail_domain.model import ServiceSnapshot
from roottrail_domain.ports import ServiceCatalog

__all__ = [
    "DEFAULT_LOOKBACK",
    "DEFAULT_REMINDER_DELAY",
    "GRADE_REMINDER_INTERVAL",
    "GradeReminderJob",
    "GradeReminderStore",
    "MattermostUserIdDirectory",
    "ReminderCandidate",
    "ResolverDirectory",
    "SqlGradeReminderStore",
]

GRADE_REMINDER_INTERVAL: Final = timedelta(hours=1)
DEFAULT_REMINDER_DELAY: Final = timedelta(hours=24)
DEFAULT_LOOKBACK: Final = timedelta(days=7)
"""Investigations resolved longer ago than this are no longer reminded (bounds retries)."""
DEFAULT_BATCH_LIMIT: Final = 100
_MATTERMOST_USER_ID: Final = re.compile(r"^[a-z0-9]{26}$")
_log = logging.getLogger(__name__)


class ReminderCandidate(FrozenModel):
    """An ungraded, resolved investigation owed a reminder."""

    investigation_id: uuid.UUID
    service_id: uuid.UUID
    resolver: str | None = None
    resolved_at: AwareDatetime
    thread_channel_ref: str | None = None
    """Channel of the latest delivered RCA post in the service's shadow channel, if any."""
    thread_post_id: str | None = None
    resolver_chat_user_id: str | None = None
    """The resolver's Mattermost user id, stored from their accepted Mattermost click."""


class GradeReminderStore(Protocol):
    async def due(
        self, now: datetime, delay: timedelta, lookback: timedelta, limit: int
    ) -> Sequence[ReminderCandidate]:
        """Candidates resolved between ``now - lookback`` and ``now - delay``, oldest first."""
        ...

    async def claim(self, investigation_id: uuid.UUID, now: datetime) -> bool:
        """Set ``reminder_sent_at = now`` if unset and still ungraded; ``True`` if this call did."""
        ...

    async def release(self, investigation_id: uuid.UUID, claimed_at: datetime) -> None:
        """Undo this job's own claim (``reminder_sent_at`` still ``claimed_at``)."""
        ...


class ResolverDirectory(Protocol):
    async def mattermost_user_id(self, resolver: str) -> str | None:
        """The Mattermost user id of ``Investigation.resolver``, or ``None`` if unknown."""
        ...


class MattermostUserIdDirectory:
    """Knows a resolver only when it already is a Mattermost user id (26 lower-case
    alphanumerics). An SSO subject is reached through the candidate's
    ``resolver_chat_user_id`` instead; without one it maps to ``None`` (thread reply)."""

    async def mattermost_user_id(self, resolver: str) -> str | None:
        return resolver if _MATTERMOST_USER_ID.fullmatch(resolver) else None


class GradeReminderJob:
    def __init__(
        self,
        chat: ChatDelivery,
        store: GradeReminderStore,
        catalog: ServiceCatalog,
        clock: Clock,
        *,
        investigation_url_template: str,
        directory: ResolverDirectory | None = None,
        delay: timedelta = DEFAULT_REMINDER_DELAY,
        lookback: timedelta = DEFAULT_LOOKBACK,
        batch_limit: int = DEFAULT_BATCH_LIMIT,
    ) -> None:
        """``investigation_url_template``: ``str.format`` template with ``investigation_id``."""
        self._chat = chat
        self._store = store
        self._catalog = catalog
        self._clock = clock
        self._url = investigation_url_template
        self._directory: ResolverDirectory = directory or MattermostUserIdDirectory()
        self._delay = delay
        self._lookback = lookback
        self._limit = batch_limit

    async def tick(self) -> None:
        """Scheduler entry point: an exception would stop the worker, so it is logged."""
        try:
            await self.run_once()
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the next tick tries again
            _log.warning("grade reminder run failed", extra={"error": type(exc).__name__})

    async def run_once(self) -> int:
        """Send the due reminders; returns how many were sent."""
        now = self._clock.now()
        candidates = await self._store.due(now, self._delay, self._lookback, self._limit)
        sent = 0
        for candidate in candidates:
            if not await self._store.claim(candidate.investigation_id, now):
                continue  # sent by another tick or replica, or graded meanwhile
            try:
                delivered = await self._remind(candidate)
            except BaseException:
                await self._store.release(candidate.investigation_id, now)
                raise
            if delivered:
                sent += 1
            else:
                await self._store.release(candidate.investigation_id, now)
        return sent

    async def _remind(self, candidate: ReminderCandidate) -> bool:
        service = await self._catalog.get(candidate.service_id)
        if service is None:
            return False
        message = self._message(candidate, service)
        if candidate.resolver and await self._direct(candidate, candidate.resolver, message):
            return True
        return await self._thread_reply(candidate, service, message)

    async def _direct(self, candidate: ReminderCandidate, resolver: str, message: str) -> bool:
        stored = candidate.resolver_chat_user_id
        if stored is not None and _MATTERMOST_USER_ID.fullmatch(stored):
            user_id: str | None = stored
        else:
            user_id = await self._directory.mattermost_user_id(resolver)
        if user_id is None:
            return False
        user = UserRef(
            id=user_id,
            service_id=candidate.service_id,
            investigation_id=candidate.investigation_id,
        )
        try:
            await self._chat.send_direct(user, message)
        except DeliveryError as exc:
            _log.warning(
                "grade reminder DM failed",
                extra={"investigation_id": str(candidate.investigation_id), "error": exc.message},
            )
            return False
        return True

    async def _thread_reply(
        self, candidate: ReminderCandidate, service: ServiceSnapshot, message: str
    ) -> bool:
        channel = candidate.thread_channel_ref
        if (
            channel is None
            or candidate.thread_post_id is None
            or channel != service.shadow_channel_ref
            or channel == service.incident_channel_ref
        ):
            _log.info(
                "grade reminder has no route (no resolver DM, no shadow-channel thread)",
                extra={"investigation_id": str(candidate.investigation_id)},
            )
            return False
        root = DeliveryReceipt(
            platform=PLATFORM,
            channel=ChannelRef(
                id=channel,
                service_id=candidate.service_id,
                investigation_id=candidate.investigation_id,
            ),
            post_id=candidate.thread_post_id,
        )
        try:
            await self._chat.reply(root, message)
        except DeliveryError as exc:
            _log.warning(
                "grade reminder thread reply failed",
                extra={"investigation_id": str(candidate.investigation_id), "error": exc.message},
            )
            return False
        return True

    def _message(self, candidate: ReminderCandidate, service: ServiceSnapshot) -> str:
        url = self._url.format(investigation_id=candidate.investigation_id)
        return (
            f"Reminder: RootTrail's RCA for **{service.display_name}** is not graded yet "
            f"(alerts resolved {candidate.resolved_at:%Y-%m-%d %H:%M} UTC). Please grade it "
            f"(Correct, Partially correct or Wrong) from the RCA post or at {url}"
        )


# --- SQL store ------------------------------------------------------------------------------------

_DUE: Final = text(
    "SELECT i.id, i.service_id, i.resolver, r.resolved_at, t.channel_ref, t.external_post_id, "
    "i.resolver_chat_user_id "
    "FROM roottrail.investigation AS i "
    "JOIN roottrail.service AS s ON s.id = i.service_id "
    "JOIN LATERAL (SELECT max(a.ends_at) AS resolved_at, "
    "      bool_and(a.status = 'RESOLVED') AS all_resolved "
    "      FROM roottrail.alert AS a WHERE a.investigation_id = i.id) AS r ON r.all_resolved "
    "LEFT JOIN LATERAL (SELECT d.channel_ref, d.external_post_id "
    "      FROM roottrail.delivery_attempt AS d "
    "      WHERE d.investigation_id = i.id AND d.status = 'DELIVERED' "
    "      AND d.external_post_id IS NOT NULL AND d.channel_ref = s.shadow_channel_ref "
    "      AND d.channel_ref IS DISTINCT FROM s.incident_channel_ref "
    "      ORDER BY d.delivered_at DESC LIMIT 1) AS t ON true "
    "WHERE i.reminder_sent_at IS NULL "
    "AND i.status IN ('COMPLETED', 'HALTED', 'FAILED') "
    "AND i.completed_at >= :completed_floor "
    "AND r.resolved_at <= :due_before AND r.resolved_at >= :floor "
    "AND EXISTS (SELECT 1 FROM roottrail.delivery_attempt AS x "
    "      WHERE x.investigation_id = i.id AND x.status = 'DELIVERED') "
    "AND NOT EXISTS (SELECT 1 FROM roottrail.grade AS g "
    "      WHERE g.investigation_id = i.id AND g.verdict IS NOT NULL) "
    "ORDER BY r.resolved_at, i.id LIMIT :limit"
)
_CLAIM: Final = text(
    "UPDATE roottrail.investigation AS i SET reminder_sent_at = :now "
    "WHERE i.id = :id AND i.reminder_sent_at IS NULL "
    "AND NOT EXISTS (SELECT 1 FROM roottrail.grade AS g "
    "      WHERE g.investigation_id = i.id AND g.verdict IS NOT NULL) RETURNING i.id"
)
_RELEASE: Final = text(
    "UPDATE roottrail.investigation SET reminder_sent_at = NULL "
    "WHERE id = :id AND reminder_sent_at = :claimed_at"
)


class SqlGradeReminderStore:
    """``GradeReminderStore`` over the ``roottrail_app`` engine (needs ``roottrail.grade``)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def due(
        self, now: datetime, delay: timedelta, lookback: timedelta, limit: int
    ) -> Sequence[ReminderCandidate]:
        params = {
            "due_before": now - delay,
            "floor": now - lookback,
            # bounds the scan: an investigation ends well before its alerts resolve
            "completed_floor": now - 2 * lookback,
            "limit": limit,
        }
        async with self._engine.connect() as conn:
            rows = (await conn.execute(_DUE, params)).all()
        return [
            ReminderCandidate(
                investigation_id=row[0],
                service_id=row[1],
                resolver=row[2],
                resolved_at=row[3],
                thread_channel_ref=row[4],
                thread_post_id=row[5],
                resolver_chat_user_id=row[6],
            )
            for row in rows
        ]

    async def claim(self, investigation_id: uuid.UUID, now: datetime) -> bool:
        async with self._engine.begin() as conn:
            row = (await conn.execute(_CLAIM, {"id": investigation_id, "now": now})).first()
        return row is not None

    async def release(self, investigation_id: uuid.UUID, claimed_at: datetime) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(_RELEASE, {"id": investigation_id, "claimed_at": claimed_at})
