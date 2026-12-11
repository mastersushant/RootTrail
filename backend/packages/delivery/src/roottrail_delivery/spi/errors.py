"""Delivery errors: the closed set ``Retryable`` / ``Permanent`` (contracts/chat-delivery-spi.md).

Messages carry metadata only (operation, HTTP status); never a credential, a request body or a
response body (guarantee D4).
"""

from typing import override

__all__ = ["DeliveryError", "Permanent", "Retryable"]


class DeliveryError(Exception):
    """Base of the delivery errors; every ``ChatDelivery`` method raises only its subclasses."""

    def __init__(self, message: str) -> None:
        super().__init__(message[:300])

    @property
    def message(self) -> str:
        return str(self.args[0])


class Retryable(DeliveryError):  # noqa: N818 - names fixed by chat-delivery-spi.md
    """5xx, timeouts, transport failures and 429; retried with backoff (FR-023)."""

    def __init__(self, message: str, *, retry_after: float | None = None) -> None:
        super().__init__(message)
        self.retry_after = retry_after if retry_after is None else max(0.0, retry_after)
        """Seconds the platform asked to wait (429 ``Retry-After``), if it said so."""

    @override
    def __repr__(self) -> str:
        return f"Retryable({self.message!r}, retry_after={self.retry_after!r})"


class Permanent(DeliveryError):  # noqa: N818 - names fixed by chat-delivery-spi.md
    """403 (bot not in channel), 404 (channel), other 4xx and write-guard refusals: not retried."""
