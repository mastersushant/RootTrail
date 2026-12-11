"""``DeliveryService``: the ``RcaPublisher`` of ``roottrail-worker`` (FR-020, FR-022, FR-023, R13).

Each try to deliver an RCA version is one ``DeliveryAttempt`` row; the investigation's delivery
status is its latest row. The channel is chosen from the service's posting mode **at delivery
time** (shadow channel in ``SHADOW``, incident channel in ``ASSIST``, FR-022).

Attempt lifecycle::

    PENDING (in flight; next_attempt_at = now + lease, so a crashed worker's try is picked up again)
      -> DELIVERED  (external_post_id, delivered_at)
      -> FAILED     (Retryable: next_attempt_at = now + backoff, honouring Retry-After)
      -> GAVE_UP    (Permanent, or the 12th try of a series failed)

Backoff 5 s doubling to at most 5 min; 12 tries per series. ``attempt_no`` keeps increasing across
series (it is part of the row key); a series is a block of 12 numbers, so an operator re-delivery
(``RedeliveryRequests``) starts the next block (13, 25, ...) with a full set of tries.

The persistence and the RCA content are ports implemented by ``roottrail_app`` (SQLAlchemy over
``delivery_attempt`` and ``rca_report``): ``DeliveryAttemptStore`` and ``RcaMessageSource``.
"""

import asyncio
import logging
import uuid
from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Final, Protocol

from pydantic import AwareDatetime, Field

from roottrail_delivery.spi import (
    ChannelRef,
    ChatDelivery,
    DeliveryReceipt,
    FrozenModel,
    Permanent,
    RcaMessage,
    Retryable,
)
from roottrail_domain.clock import Clock
from roottrail_domain.model import (
    DeliveryChannelType,
    DeliveryStatus,
    HumanActionSource,
    PostingMode,
    ServiceSnapshot,
)
from roottrail_domain.ports import (
    AcknowledgementRecorder,
    InvestigationRepository,
    NoOpAcknowledgementRecorder,
    ServiceCatalog,
)

__all__ = [
    "BACKOFF_BASE",
    "BACKOFF_CAP",
    "IN_FLIGHT_LEASE",
    "MAX_ATTEMPTS",
    "DeliveryAttemptRecord",
    "DeliveryAttemptStore",
    "DeliveryService",
    "RcaMessageSource",
    "RedeliveryRequests",
    "backoff",
    "series_position",
]

MAX_ATTEMPTS: Final = 12
BACKOFF_BASE: Final = timedelta(seconds=5)
BACKOFF_CAP: Final = timedelta(minutes=5)
IN_FLIGHT_LEASE: Final = timedelta(minutes=2)
"""A ``PENDING`` try not finished within this time is picked up again (worker crash)."""
_ERROR_MAX: Final = 300
_log = logging.getLogger(__name__)


def series_position(attempt_no: int) -> int:
    """1..``MAX_ATTEMPTS``: the try's place in its series."""
    return (attempt_no - 1) % MAX_ATTEMPTS + 1


def next_series_start(attempt_no: int) -> int:
    """The first ``attempt_no`` of the series after the one ``attempt_no`` belongs to."""
    return ((attempt_no - 1) // MAX_ATTEMPTS + 1) * MAX_ATTEMPTS + 1


def backoff(position: int) -> timedelta:
    """Delay after the failed try at ``position``: 5 s, 10 s, 20 s, ... capped at 5 min."""
    return min(BACKOFF_BASE * (2 ** max(0, min(position - 1, 16))), BACKOFF_CAP)


class DeliveryAttemptRecord(FrozenModel):
    """One ``delivery_attempt`` row (data-model.md ``DeliveryAttempt``)."""

    id: uuid.UUID
    investigation_id: uuid.UUID
    rca_version: int = Field(ge=1)
    channel_type: DeliveryChannelType = DeliveryChannelType.MATTERMOST
    channel_ref: str = Field(min_length=1)
    posting_mode_at_delivery: PostingMode
    attempt_no: int = Field(ge=1)
    status: DeliveryStatus
    external_post_id: str | None = None
    error: str | None = None
    next_attempt_at: AwareDatetime | None = None
    delivered_at: AwareDatetime | None = None


class DeliveryAttemptStore(Protocol):
    """Persistence of ``delivery_attempt`` rows."""

    async def add(self, attempt: DeliveryAttemptRecord) -> None:
        """Insert a new row."""
        ...

    async def save(self, attempt: DeliveryAttemptRecord) -> None:
        """Update the row with ``attempt.id`` (status, post id, error, times)."""
        ...

    async def latest(self, investigation_id: uuid.UUID) -> DeliveryAttemptRecord | None:
        """The investigation's most recent row (its delivery status, FR-023)."""
        ...

    async def last_delivered(self, investigation_id: uuid.UUID) -> DeliveryAttemptRecord | None:
        """The investigation's most recent ``DELIVERED`` row (the post amendments address)."""
        ...

    async def claim_due(self, now: datetime, limit: int) -> Sequence[DeliveryAttemptRecord]:
        """Rows in ``PENDING`` or ``FAILED`` with ``next_attempt_at <= now``, oldest first, at
        most ``limit``; each is claimed for this worker by clearing its ``next_attempt_at`` (SQL:
        ``FOR UPDATE SKIP LOCKED`` in the same statement), so one row is handled once."""
        ...


class RcaMessageSource(Protocol):
    """Builds the channel-agnostic message of a stored RCA version (``rca_report``)."""

    async def load(
        self, investigation_id: uuid.UUID, rca_version: int, mode: PostingMode
    ) -> RcaMessage:
        """The message for ``rca_version``, rendered for posting ``mode``. Raises ``LookupError``
        if that version does not exist."""
        ...


class DeliveryService:
    """Implements ``roottrail_domain.ports.RcaPublisher``; never raises for a delivery failure
    (only ``asyncio.CancelledError`` propagates; the in-flight try is then retried later)."""

    def __init__(
        self,
        chat: ChatDelivery,
        attempts: DeliveryAttemptStore,
        messages: RcaMessageSource,
        investigations: InvestigationRepository,
        catalog: ServiceCatalog,
        clock: Clock,
    ) -> None:
        self._chat = chat
        self._attempts = attempts
        self._messages = messages
        self._investigations = investigations
        self._catalog = catalog
        self._clock = clock

    # --- RcaPublisher ------------------------------------------------------------------------

    async def publish(self, investigation_id: uuid.UUID, rca_version: int) -> None:
        await self._deliver(investigation_id, rca_version, claimed=None)

    async def amend(self, investigation_id: uuid.UUID, rca_version: int) -> None:
        # Same path: an earlier DELIVERED post in the same channel is updated, otherwise posted.
        await self._deliver(investigation_id, rca_version, claimed=None)

    async def reply(self, investigation_id: uuid.UUID, message: str) -> None:
        delivered = await self._attempts.last_delivered(investigation_id)
        if delivered is None or delivered.external_post_id is None:
            _log.info(
                "no delivered RCA to reply to", extra={"investigation_id": str(investigation_id)}
            )
            return
        service_id = await self._service_id(investigation_id)
        if service_id is None:
            return
        try:
            await self._chat.reply(_receipt(delivered, service_id), message)
        except (Retryable, Permanent) as exc:
            _log.warning(
                "thread reply failed",
                extra={"investigation_id": str(investigation_id), "error": exc.message},
            )

    # --- worker retry loop -------------------------------------------------------------------

    async def retry_due(self, limit: int = 20) -> int:
        """Deliver the claimed due rows (retries and operator re-deliveries); returns how many."""
        claimed = await self._attempts.claim_due(self._clock.now(), limit)
        for row in claimed:
            await self._deliver(row.investigation_id, row.rca_version, claimed=row)
        return len(claimed)

    # --- internals ---------------------------------------------------------------------------

    async def _deliver(
        self,
        investigation_id: uuid.UUID,
        rca_version: int,
        *,
        claimed: DeliveryAttemptRecord | None,
    ) -> None:
        investigation = await self._investigations.get(investigation_id)
        service = (
            await self._catalog.get(investigation.service_id) if investigation is not None else None
        )
        if investigation is None or service is None:
            _log.error(
                "delivery skipped: investigation or service not found",
                extra={"investigation_id": str(investigation_id)},
            )
            return
        mode = service.posting_mode
        channel_ref = _channel_for(service)
        attempt = await self._open_attempt(
            investigation_id, rca_version, channel_ref or service.shadow_channel_ref, mode, claimed
        )
        if attempt is None:
            return
        if channel_ref is None:
            await self._close(attempt, Permanent("assist mode without an incident channel"))
            return
        channel = ChannelRef(
            id=channel_ref, service_id=service.id, investigation_id=investigation_id
        )
        try:
            message = await self._messages.load(investigation_id, rca_version, mode)
        except asyncio.CancelledError:
            raise
        except LookupError:
            await self._close(attempt, Permanent(f"RCA version {rca_version} not found"))
            return
        except Exception as exc:  # noqa: BLE001 - storage unavailable: retry with backoff
            await self._close(attempt, Retryable(f"RCA not loadable ({type(exc).__name__})"))
            return
        try:
            receipt = await self._send(investigation_id, channel, rca_version, message)
        except (Retryable, Permanent) as exc:
            await self._close(attempt, exc)
            return
        now = self._clock.now()
        await self._attempts.save(
            attempt.model_copy(
                update={
                    "status": DeliveryStatus.DELIVERED,
                    "external_post_id": receipt.post_id,
                    "delivered_at": now,
                    "next_attempt_at": None,
                    "error": None,
                }
            )
        )

    async def _send(
        self,
        investigation_id: uuid.UUID,
        channel: ChannelRef,
        rca_version: int,
        message: RcaMessage,
    ) -> DeliveryReceipt:
        delivered = await self._attempts.last_delivered(investigation_id)
        if (
            delivered is not None
            and delivered.external_post_id is not None
            and delivered.channel_ref == channel.id
            and delivered.rca_version < rca_version
        ):
            return await self._chat.update(_receipt(delivered, channel.service_id), message)
        return await self._chat.post(channel, message)

    async def _open_attempt(
        self,
        investigation_id: uuid.UUID,
        rca_version: int,
        channel_ref: str,
        mode: PostingMode,
        claimed: DeliveryAttemptRecord | None,
    ) -> DeliveryAttemptRecord | None:
        lease = self._clock.now() + IN_FLIGHT_LEASE
        if claimed is not None and claimed.status is DeliveryStatus.PENDING:
            # An operator re-delivery request or a crashed in-flight try: run it as this try.
            attempt = claimed.model_copy(
                update={
                    "channel_ref": channel_ref,
                    "posting_mode_at_delivery": mode,
                    "next_attempt_at": lease,
                }
            )
            await self._attempts.save(attempt)
            return attempt
        if claimed is not None:
            attempt_no = claimed.attempt_no + 1
        else:
            latest = await self._attempts.latest(investigation_id)
            if latest is not None and latest.rca_version == rca_version:
                if latest.status is DeliveryStatus.DELIVERED and latest.channel_ref == channel_ref:
                    return None  # already delivered there
                attempt_no = next_series_start(latest.attempt_no)
            else:
                attempt_no = 1
        attempt = DeliveryAttemptRecord(
            id=uuid.uuid4(),
            investigation_id=investigation_id,
            rca_version=rca_version,
            channel_ref=channel_ref,
            posting_mode_at_delivery=mode,
            attempt_no=attempt_no,
            status=DeliveryStatus.PENDING,
            next_attempt_at=lease,
        )
        await self._attempts.add(attempt)
        return attempt

    async def _close(self, attempt: DeliveryAttemptRecord, error: Retryable | Permanent) -> None:
        position = series_position(attempt.attempt_no)
        if isinstance(error, Retryable) and position < MAX_ATTEMPTS:
            delay = backoff(position)
            if error.retry_after is not None:
                delay = max(delay, timedelta(seconds=error.retry_after))
            status, next_at = DeliveryStatus.FAILED, self._clock.now() + delay
        else:
            status, next_at = DeliveryStatus.GAVE_UP, None
        _log.warning(
            "RCA delivery failed",
            extra={
                "investigation_id": str(attempt.investigation_id),
                "attempt_no": attempt.attempt_no,
                "status": status.value,
                "error": error.message,
            },
        )
        await self._attempts.save(
            attempt.model_copy(
                update={
                    "status": status,
                    "error": error.message[:_ERROR_MAX],
                    "next_attempt_at": next_at,
                }
            )
        )

    async def _service_id(self, investigation_id: uuid.UUID) -> uuid.UUID | None:
        investigation = await self._investigations.get(investigation_id)
        return investigation.service_id if investigation is not None else None


class RedeliveryRequests:
    """``POST /api/v1/investigations/{id}/delivery/retry`` (in ``roottrail-api``): enqueues a
    re-delivery that the worker's ``DeliveryService.retry_due`` performs, and records the request
    as a ``ROOTTRAIL_ACTION`` human acknowledgement (FR-023, FR-036)."""

    def __init__(
        self,
        attempts: DeliveryAttemptStore,
        clock: Clock,
        acknowledgements: AcknowledgementRecorder | None = None,
    ) -> None:
        self._attempts = attempts
        self._clock = clock
        self._acks: AcknowledgementRecorder = (
            acknowledgements if acknowledgements is not None else NoOpAcknowledgementRecorder()
        )

    async def request(self, investigation_id: uuid.UUID, actor: str) -> bool:
        """``True`` if a re-delivery was enqueued; ``False`` if there is nothing to re-deliver
        (no attempt yet, already delivered, or a try is in flight)."""
        latest = await self._attempts.latest(investigation_id)
        if latest is None or latest.status in {DeliveryStatus.DELIVERED, DeliveryStatus.PENDING}:
            return False
        now = self._clock.now()
        if latest.next_attempt_at is not None:
            # Replace the scheduled automatic retry: one try at a time.
            await self._attempts.save(latest.model_copy(update={"next_attempt_at": None}))
        await self._attempts.add(
            DeliveryAttemptRecord(
                id=uuid.uuid4(),
                investigation_id=investigation_id,
                rca_version=latest.rca_version,
                channel_type=latest.channel_type,
                channel_ref=latest.channel_ref,
                posting_mode_at_delivery=latest.posting_mode_at_delivery,
                attempt_no=next_series_start(latest.attempt_no),
                status=DeliveryStatus.PENDING,
                next_attempt_at=now,
            )
        )
        await self._acks.record(investigation_id, HumanActionSource.ROOTTRAIL_ACTION, actor, now)
        return True


def _channel_for(service: ServiceSnapshot) -> str | None:
    if service.posting_mode is PostingMode.ASSIST:
        return service.incident_channel_ref
    return service.shadow_channel_ref


def _receipt(row: DeliveryAttemptRecord, service_id: uuid.UUID) -> DeliveryReceipt:
    if row.external_post_id is None:
        msg = "a delivered attempt without a post id"
        raise ValueError(msg)
    return DeliveryReceipt(
        platform=row.channel_type.value.lower(),
        channel=ChannelRef(
            id=row.channel_ref, service_id=service_id, investigation_id=row.investigation_id
        ),
        post_id=row.external_post_id,
    )
