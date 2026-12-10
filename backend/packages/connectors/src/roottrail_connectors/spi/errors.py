"""Connector SPI v1 exception hierarchy (contracts/connector-spi.md).

The six concrete classes are the closed set an implementation may raise from ``execute``. Messages
never hold credentials, tokens, request or response bodies (guarantee C9); implementations wrap any
other exception with ``raise ... from None`` so nothing leaks through ``__cause__``/``__context__``.
"""

from __future__ import annotations

__all__ = [
    "ConnectorError",
    "PermanentConnectorError",
    "QueryInvalid",
    "ReadOnlyViolation",
    "RetryableConnectorError",
    "ScopeViolation",
    "SourceRejected",
    "SourceTimeout",
    "SourceUnavailable",
]

_MAX_MESSAGE_CHARS = 300


class ConnectorError(Exception):
    """Base of every connector error; the message is a short, secret-free description (C9)."""

    def __init__(self, message: str) -> None:
        # A defensive cap: an error message is a summary, never a body.
        text = message if len(message) <= _MAX_MESSAGE_CHARS else message[:_MAX_MESSAGE_CHARS]
        super().__init__(text)
        self.message = text

    def __str__(self) -> str:
        return self.message


class RetryableConnectorError(ConnectorError):
    """Transient failure: the caller may retry."""


class PermanentConnectorError(ConnectorError):
    """Permanent failure: never retried."""


class SourceUnavailable(RetryableConnectorError):  # noqa: N818 - names fixed by connector-spi.md
    """The backend answered 5xx or could not be reached (C3)."""


class SourceTimeout(RetryableConnectorError):  # noqa: N818 - names fixed by connector-spi.md
    """The call exceeded ``ctx.timeout`` or was cancelled (C4)."""


class SourceRejected(PermanentConnectorError):  # noqa: N818 - names fixed by connector-spi.md
    """The backend refused the request (authentication, authorisation)."""


class QueryInvalid(PermanentConnectorError):  # noqa: N818 - names fixed by connector-spi.md
    """The backend (or the SPI validation) rejected the query itself (C3, 4xx)."""


class ScopeViolation(PermanentConnectorError):  # noqa: N818 - names fixed by connector-spi.md
    """The query is outside the service scope or look-back caps (C6)."""


class ReadOnlyViolation(PermanentConnectorError):  # noqa: N818 - names fixed by connector-spi.md
    """A non-allow-listed wire operation was attempted and blocked (C7).

    ``operation`` names the refused operation as metadata for the ``EXTERNAL_CALL_BLOCKED`` audit
    event (method + path template, k8s verb/resource, or git subcommand), never a body.
    """

    def __init__(self, message: str, *, operation: str | None = None) -> None:
        super().__init__(message)
        self.operation = operation[:200] if operation else None
