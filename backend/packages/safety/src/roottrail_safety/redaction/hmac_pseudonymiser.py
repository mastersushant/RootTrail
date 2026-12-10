"""Consistent pseudonymisation with keyed HMAC-SHA256 (research R3).

The same value maps to the same token within one redaction scope (an investigation, an import run),
so correlation still works, but it cannot be reversed without the key, which lives in a Kubernetes
Secret and is never stored with the data. Tokens differ between scopes.
"""

import hashlib
import hmac

from roottrail_safety.redaction.detection import SensitiveKind

__all__ = ["MIN_KEY_BYTES", "HmacPseudonymiser"]

MIN_KEY_BYTES = 32
_TOKEN_HEX = 10


class HmacPseudonymiser:
    def __init__(self, key: bytes) -> None:
        if len(key) < MIN_KEY_BYTES:
            msg = f"the pseudonymisation key must be at least {MIN_KEY_BYTES} bytes"
            raise ValueError(msg)
        self._key = key

    def token(self, kind: SensitiveKind, value: str, scope: str) -> str:
        """``<KIND:hex>`` for ``value`` within ``scope``."""
        message = b"\x1f".join((scope.encode(), kind.value.encode(), value.encode()))
        digest = hmac.new(self._key, message, hashlib.sha256).hexdigest()
        return f"<{kind.value}:{digest[:_TOKEN_HEX]}>"

    def __repr__(self) -> str:  # never show the key
        return "HmacPseudonymiser(key=<withheld>)"
