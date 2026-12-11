"""The ``ChatDelivery`` protocol (Chat Delivery SPI v1, FR-020)."""

from typing import Protocol

from roottrail_delivery.spi.models import ChannelRef, DeliveryReceipt, RcaMessage, UserRef

__all__ = ["SPI_VERSION", "ChatDelivery"]

SPI_VERSION = "1.0"


class ChatDelivery(Protocol):
    """One chat platform. Every method raises only ``Retryable`` or ``Permanent``; cancellation
    (``asyncio.CancelledError``) propagates unchanged (D8)."""

    @property
    def platform(self) -> str: ...

    async def post(self, channel: ChannelRef, message: RcaMessage) -> DeliveryReceipt:
        """Post a new RCA message (D1)."""
        ...

    async def update(self, original: DeliveryReceipt, message: RcaMessage) -> DeliveryReceipt:
        """Replace the posted RCA with a newer version (D2)."""
        ...

    async def reply(self, root: DeliveryReceipt, markdown: str) -> DeliveryReceipt:
        """Reply in the posted RCA's thread: late alerts, auto-resolved note (D2)."""
        ...

    async def send_direct(self, user: UserRef, markdown: str) -> None:
        """Direct message to exactly ``user`` (grade reminder, FR-029, D3)."""
        ...
