"""Time-ordered identifiers: UUIDv7 (RFC 9562), as data-model.md prescribes for all ids."""

import secrets
import uuid
from datetime import datetime
from time import time_ns

_VERSION_7: int = 0x7
_VARIANT_RFC: int = 0b10


def new_id(at: datetime | None = None) -> uuid.UUID:
    """A new UUIDv7: 48-bit Unix milliseconds, then 74 random bits.

    `at` (timezone-aware) fixes the timestamp part, e.g. from an injected `Clock`; otherwise the
    current time is used.
    """
    if at is None:
        millis = time_ns() // 1_000_000
    else:
        if at.tzinfo is None:
            msg = "naive datetimes are rejected; pass a timezone-aware UTC datetime"
            raise ValueError(msg)
        millis = int(at.timestamp() * 1000)
    if not 0 <= millis < 1 << 48:
        msg = "timestamp out of the UUIDv7 range"
        raise ValueError(msg)
    rand_a = secrets.randbits(12)
    rand_b = secrets.randbits(62)
    value = (millis << 80) | (_VERSION_7 << 76) | (rand_a << 64) | (_VARIANT_RFC << 62) | rand_b
    return uuid.UUID(int=value)


def id_timestamp_ms(value: uuid.UUID) -> int:
    """The Unix millisecond timestamp encoded in a UUIDv7."""
    if value.version != _VERSION_7:
        msg = f"not a UUIDv7: {value}"
        raise ValueError(msg)
    return value.int >> 80
