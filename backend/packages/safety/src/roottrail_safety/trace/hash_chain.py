"""Hash chain for ``trace_step`` and ``audit_event`` (research R10).

``hash = sha256(prev_hash || canonical_json(row))`` where ``row`` holds every column except
``prev_hash`` and ``hash``; the first row of a chain stores ``prev_hash = NULL`` and hashes against
``GENESIS_HASH``. Canonical JSON: sorted keys, no whitespace, UTF-8, UUIDs as strings, datetimes in
UTC ISO 8601 with microseconds, decimals in plain notation without trailing zeros, no NaN/Infinity,
NUL characters replaced (``jsonb`` rejects them). Values are normalised once before both hashing and
storing, so a row read back from ``jsonb`` re-hashes to the same value.
"""

import hashlib
import json
import math
import uuid
from collections.abc import Mapping
from datetime import UTC, datetime
from decimal import Decimal
from enum import Enum
from typing import Final

__all__ = [
    "GENESIS_HASH",
    "canonical_json",
    "chain_hash",
    "normalise",
    "sha256_hex",
]

GENESIS_HASH: Final = "0" * 64

type Canonical = bool | int | str | list[Canonical] | dict[str, Canonical] | None


def _datetime(value: datetime) -> str:
    if value.tzinfo is None:
        msg = "naive datetimes cannot be hashed"
        raise ValueError(msg)
    return value.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%S.%fZ")


def _decimal(value: Decimal) -> str:
    if not value.is_finite():
        msg = "non-finite decimals cannot be hashed"
        raise ValueError(msg)
    text = format(value.normalize(), "f")
    return "0" if text in ("-0", "") else text


def normalise(value: object) -> Canonical:
    """Map ``value`` onto the JSON subset that survives a ``jsonb`` round trip unchanged.

    Floats become their shortest decimal string: ``jsonb`` numerics do not preserve float
    formatting, so hashed content never carries floats.
    """
    match value:
        case None | bool():
            return value
        case int():
            return value
        case float():
            if not math.isfinite(value):
                msg = "non-finite floats cannot be hashed"
                raise ValueError(msg)
            return repr(value)
        case str():
            return value.replace("\x00", "\ufffd")
        case Decimal():
            return _decimal(value)
        case datetime():
            return _datetime(value)
        case uuid.UUID():
            return str(value)
        case Enum():
            return normalise(value.value)
        case Mapping():
            out: dict[str, Canonical] = {}
            items: list[tuple[object, object]] = list(value.items())  # pyright: ignore[reportUnknownArgumentType]
            for key, item in items:
                name = key if isinstance(key, str) else str(key)
                out[name.replace("\x00", "\ufffd")] = normalise(item)
            return out
        case list() | tuple():
            elements: list[object] = list(value)  # pyright: ignore[reportUnknownArgumentType]
            return [normalise(item) for item in elements]
        case _:
            msg = f"cannot hash a value of type {type(value).__name__}"
            raise TypeError(msg)


def canonical_json(value: object) -> str:
    return json.dumps(
        normalise(value), sort_keys=True, separators=(",", ":"), ensure_ascii=False, allow_nan=False
    )


def sha256_hex(data: str | bytes) -> str:
    return hashlib.sha256(data.encode() if isinstance(data, str) else data).hexdigest()


def chain_hash(prev_hash: str | None, row: Mapping[str, object]) -> str:
    """``sha256(prev_hash || canonical_json(row))``, with ``GENESIS_HASH`` for the first row."""
    prefix = prev_hash if prev_hash is not None else GENESIS_HASH
    return sha256_hex(prefix + canonical_json(row))
