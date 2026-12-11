"""Signed opener context for the buttons on the channel post (FR-039, research R13).

``{investigationId, action, exp, sig}`` with ``sig`` = unpadded base64url HMAC-SHA256 over
``roottrail-opener-v1|investigationId|action|exp`` and ``exp`` = posted time + 30 days (epoch
seconds). The ``roottrail-opener-v1|`` domain separator keeps an opener signature from ever
verifying as another message signed with the same callback key (the user-bound second step, T113,
uses its own separator). Openers carry
no nonce and no user: they change nothing by themselves (D6). Verification, key rotation and the
user-bound state-changing context are T113 (``callback_signer``), which must accept these.
"""

import base64
import hashlib
import hmac
import uuid
from datetime import datetime, timedelta
from typing import Final, Protocol

from roottrail_delivery.spi import InteractiveAction

__all__ = [
    "OPENER_DOMAIN",
    "OPENER_TTL",
    "HmacOpenerSigner",
    "OpenerSigner",
    "opener_expiry",
    "opener_signature_input",
]

OPENER_TTL: Final = timedelta(days=30)
OPENER_DOMAIN: Final = "roottrail-opener-v1|"
"""Domain separator prefixed to the signed opener input (research R13)."""
_MIN_KEY_BYTES: Final = 32


def opener_signature_input(
    investigation_id: uuid.UUID, action: InteractiveAction, exp: int
) -> bytes:
    return f"{OPENER_DOMAIN}{investigation_id}|{action.value}|{exp}".encode()


class OpenerSigner(Protocol):
    def sign(self, investigation_id: uuid.UUID, action: InteractiveAction, exp: int) -> str:
        """The ``sig`` of an opener context."""
        ...


class HmacOpenerSigner:
    """HMAC-SHA256 with the current callback key (Secret ``roottrail-callback-hmac``)."""

    def __init__(self, key: bytes) -> None:
        if len(key) < _MIN_KEY_BYTES:
            msg = f"the callback HMAC key must have at least {_MIN_KEY_BYTES} bytes"
            raise ValueError(msg)
        self._key = key

    def sign(self, investigation_id: uuid.UUID, action: InteractiveAction, exp: int) -> str:
        digest = hmac.new(
            self._key, opener_signature_input(investigation_id, action, exp), hashlib.sha256
        ).digest()
        return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")

    def __repr__(self) -> str:
        return "HmacOpenerSigner(<key>)"


def opener_expiry(posted_at: datetime) -> int:
    return int((posted_at + OPENER_TTL).timestamp())
