"""Chat Delivery SPI v1 (contracts/chat-delivery-spi.md): the core produces a channel-agnostic
``RcaMessage``; a ``ChatDelivery`` implementation posts it (Mattermost at MVP, FR-020)."""

from roottrail_delivery.spi.chat_delivery import SPI_VERSION, ChatDelivery
from roottrail_delivery.spi.errors import DeliveryError, Permanent, Retryable
from roottrail_delivery.spi.models import (
    AlertLine,
    ChannelRef,
    DeliveryReceipt,
    EvidenceLink,
    FrozenModel,
    HypothesisLine,
    InteractiveAction,
    RcaMessage,
    SimilarIncidentLine,
    UserRef,
)

__all__ = [
    "SPI_VERSION",
    "AlertLine",
    "ChannelRef",
    "ChatDelivery",
    "DeliveryError",
    "DeliveryReceipt",
    "EvidenceLink",
    "FrozenModel",
    "HypothesisLine",
    "InteractiveAction",
    "Permanent",
    "RcaMessage",
    "Retryable",
    "SimilarIncidentLine",
    "UserRef",
]
