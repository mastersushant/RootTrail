"""Signed Mattermost callback contexts (FR-039, research R13, contracts/chat-delivery-spi.md).

Two kinds of context, each signed with HMAC-SHA256 (stdlib ``hmac``) over an input that starts with
its own domain separator, so one kind can never verify as the other:

* **opener** (buttons on the channel post): ``{investigationId, action, exp, sig}`` over
  ``roottrail-opener-v1|investigationId|action|exp``; ``exp`` = posted time + 30 days; no nonce, no
  user; changes nothing by itself (``opener_context`` signs these in the worker);
* **state-changing** (the ephemeral **Confirm** button, the grade dialog ``state``):
  ``{investigationId, action, mattermostUserId, nonce, exp, sig}`` over
  ``roottrail-callback-v1|investigationId|action|mattermostUserId|nonce|exp``; ``exp`` = issued
  time + 10 minutes; single use through ``nonce_store``.

``sig`` is unpadded base64url. Two keys are accepted during a rotation: new contexts are signed
with the current key, and contexts signed with either key verify. The previous key must be removed
within 30 days of the rotation (research R13); ``previous_not_after``
(``roottrail.mattermost.callback-hmac-previous-key-not-after``) enforces that: after it, contexts
signed with the previous key no longer verify. A malformed context or a wrong
signature is ``SIGNATURE_INVALID``; an authentic context past ``exp`` is ``SIGNATURE_EXPIRED``.
"""

import base64
import hashlib
import hmac
import re
import secrets
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Any, Final

from roottrail_delivery.mattermost.opener_context import (
    OPENER_DOMAIN,
    OPENER_TTL,
    opener_signature_input,
)
from roottrail_delivery.spi import InteractiveAction
from roottrail_safety.trace import CallbackRejectReason

__all__ = [
    "CALLBACK_DOMAIN",
    "DIALOG_ACTION",
    "OPENER_DOMAIN",
    "OPENER_TTL",
    "STATE_ACTIONS",
    "STATE_TTL",
    "CallbackRejectedError",
    "CallbackSigner",
    "OpenerContext",
    "StateContext",
    "dialog_state",
    "new_nonce",
    "parse_context",
    "parse_dialog_state",
    "state_signature_input",
]

CALLBACK_DOMAIN: Final = "roottrail-callback-v1|"
"""Domain separator of the state-changing (user-bound, single-use) context."""
STATE_TTL: Final = timedelta(minutes=10)
DIALOG_ACTION: Final = "DIALOG"
"""``CallbackNonce.action`` of a grade dialog's ``state`` (T140)."""
STATE_ACTIONS: Final = frozenset({a.value for a in InteractiveAction} | {DIALOG_ACTION})
_MIN_KEY_BYTES: Final = 32
_USER_ID: Final = re.compile(r"^[a-z0-9]{26}$")
_NONCE: Final = re.compile(r"^[0-9a-f]{32}$")
_SIG: Final = re.compile(r"^[A-Za-z0-9_-]{43}$")  # 32 bytes, unpadded base64url
_MAX_EXP: Final = 2**40


class CallbackRejectedError(Exception):
    """A callback context failed verification; ``reason`` is the audited reason."""

    def __init__(self, reason: CallbackRejectReason) -> None:
        super().__init__(reason.value)
        self.reason = reason


@dataclass(frozen=True, slots=True)
class OpenerContext:
    investigation_id: uuid.UUID
    action: InteractiveAction
    exp: int
    sig: str


@dataclass(frozen=True, slots=True)
class StateContext:
    investigation_id: uuid.UUID
    action: str
    mattermost_user_id: str
    nonce: str
    exp: int
    sig: str

    @property
    def expires_at(self) -> datetime:
        return datetime.fromtimestamp(self.exp, UTC)

    def as_payload(self) -> dict[str, Any]:
        """The ``integration.context`` of the Confirm button (contract field names)."""
        return {
            "investigationId": str(self.investigation_id),
            "action": self.action,
            "mattermostUserId": self.mattermost_user_id,
            "nonce": self.nonce,
            "exp": self.exp,
            "sig": self.sig,
        }


def state_signature_input(
    investigation_id: uuid.UUID, action: str, mattermost_user_id: str, nonce: str, exp: int
) -> bytes:
    return (
        f"{CALLBACK_DOMAIN}{investigation_id}|{action}|{mattermost_user_id}|{nonce}|{exp}".encode()
    )


def new_nonce() -> str:
    """128-bit random, 32 lowercase hex characters (``CallbackNonce.nonce``)."""
    return secrets.token_hex(16)


def parse_context(raw: object) -> OpenerContext | StateContext:
    """The context of a button callback; ``SIGNATURE_INVALID`` when it is malformed.

    A context carrying ``nonce`` or ``mattermostUserId`` is a state-changing context and must
    carry both; anything else is an opener context.
    """
    if not isinstance(raw, Mapping):
        raise CallbackRejectedError(CallbackRejectReason.SIGNATURE_INVALID)
    items: list[tuple[object, object]] = list(raw.items())  # pyright: ignore[reportUnknownArgumentType]
    ctx: dict[str, object] = {k: v for k, v in items if isinstance(k, str)}
    try:
        investigation_id = uuid.UUID(_text(ctx.get("investigationId")))
        action = _text(ctx.get("action"))
        exp = ctx.get("exp")
        sig = _text(ctx.get("sig"))
        if not isinstance(exp, int) or isinstance(exp, bool) or not 0 < exp < _MAX_EXP:
            raise ValueError
        if not _SIG.fullmatch(sig):
            raise ValueError
        if "nonce" in ctx or "mattermostUserId" in ctx:
            user_id = _text(ctx.get("mattermostUserId"))
            nonce = _text(ctx.get("nonce"))
            if action not in STATE_ACTIONS or not _USER_ID.fullmatch(user_id):
                raise ValueError
            if not _NONCE.fullmatch(nonce):
                raise ValueError
            return StateContext(investigation_id, action, user_id, nonce, exp, sig)
        return OpenerContext(investigation_id, InteractiveAction(action), exp, sig)
    except ValueError:
        raise CallbackRejectedError(CallbackRejectReason.SIGNATURE_INVALID) from None


def _text(value: object) -> str:
    if not isinstance(value, str):
        raise ValueError  # mapped to SIGNATURE_INVALID by the caller
    return value


class CallbackSigner:
    """Signs and verifies both context kinds; ``previous`` is the key being rotated out."""

    def __init__(
        self,
        current: bytes,
        previous: bytes | None = None,
        *,
        previous_not_after: datetime | None = None,
    ) -> None:
        keys = [current] if previous is None else [current, previous]
        for key in keys:
            if len(key) < _MIN_KEY_BYTES:
                msg = f"the callback HMAC key must have at least {_MIN_KEY_BYTES} bytes"
                raise ValueError(msg)
        if previous_not_after is not None and previous_not_after.tzinfo is None:
            msg = "previous_not_after must be timezone-aware"
            raise ValueError(msg)
        self._keys: tuple[bytes, ...] = tuple(keys)
        self._previous_not_after = previous_not_after

    def __repr__(self) -> str:
        return f"CallbackSigner(<{len(self._keys)} key(s)>)"

    # --- opener (OpenerSigner protocol) ------------------------------------------------------

    def sign(self, investigation_id: uuid.UUID, action: InteractiveAction, exp: int) -> str:
        """The ``sig`` of an opener context, with the current key."""
        return _sign(self._keys[0], opener_signature_input(investigation_id, action, exp))

    def verify_opener(self, ctx: OpenerContext, now: datetime) -> None:
        self._verify(
            opener_signature_input(ctx.investigation_id, ctx.action, ctx.exp), ctx.sig, now
        )
        _check_expiry(ctx.exp, now)

    # --- state-changing step -----------------------------------------------------------------

    def issue(
        self,
        investigation_id: uuid.UUID,
        action: str,
        mattermost_user_id: str,
        nonce: str,
        issued_at: datetime,
    ) -> StateContext:
        """A user-bound context valid for ``STATE_TTL`` from ``issued_at``."""
        if action not in STATE_ACTIONS:
            msg = f"not a callback action: {action}"
            raise ValueError(msg)
        exp = int((issued_at + STATE_TTL).timestamp())
        sig = _sign(
            self._keys[0],
            state_signature_input(investigation_id, action, mattermost_user_id, nonce, exp),
        )
        return StateContext(investigation_id, action, mattermost_user_id, nonce, exp, sig)

    def verify_state(self, ctx: StateContext, now: datetime) -> None:
        self._verify(
            state_signature_input(
                ctx.investigation_id, ctx.action, ctx.mattermost_user_id, ctx.nonce, ctx.exp
            ),
            ctx.sig,
            now,
        )
        _check_expiry(ctx.exp, now)

    def _verify(self, message: bytes, sig: str, now: datetime) -> None:
        presented = sig.encode("ascii", errors="replace")
        previous_retired = self._previous_not_after is not None and now > self._previous_not_after
        valid = False
        for index, key in enumerate(self._keys):  # every key, no early exit
            matches = hmac.compare_digest(_sign(key, message).encode("ascii"), presented)
            valid |= matches and not (index > 0 and previous_retired)
        if not valid:
            raise CallbackRejectedError(CallbackRejectReason.SIGNATURE_INVALID)


def _sign(key: bytes, message: bytes) -> str:
    digest = hmac.new(key, message, hashlib.sha256).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def _check_expiry(exp: int, now: datetime) -> None:
    if now.timestamp() >= exp:
        raise CallbackRejectedError(CallbackRejectReason.SIGNATURE_EXPIRED)


_DIALOG_STATE_FIELDS: Final = (
    "investigationId",
    "action",
    "mattermostUserId",
    "nonce",
    "exp",
    "sig",
)
_DIALOG_STATE_MAX: Final = 256


def dialog_state(ctx: StateContext) -> str:
    """The grade dialog's ``state`` string (Mattermost carries it back verbatim):
    ``investigationId|action|mattermostUserId|nonce|exp|sig`` (contracts/openapi.yaml)."""
    fields = (ctx.investigation_id, ctx.action, ctx.mattermost_user_id, ctx.nonce, ctx.exp, ctx.sig)
    return "|".join(str(f) for f in fields)


def parse_dialog_state(raw: object) -> StateContext:
    """The ``state`` of a dialog submission; ``SIGNATURE_INVALID`` when malformed or not a
    dialog state (a Confirm context can never be submitted as a dialog)."""
    if not isinstance(raw, str) or len(raw) > _DIALOG_STATE_MAX:
        raise CallbackRejectedError(CallbackRejectReason.SIGNATURE_INVALID)
    parts = raw.split("|")
    if len(parts) != len(_DIALOG_STATE_FIELDS) or not parts[4].isdigit():
        raise CallbackRejectedError(CallbackRejectReason.SIGNATURE_INVALID)
    values: dict[str, object] = dict(zip(_DIALOG_STATE_FIELDS, parts, strict=True))
    values["exp"] = int(parts[4])
    ctx = parse_context(values)
    if not isinstance(ctx, StateContext) or ctx.action != DIALOG_ACTION:
        raise CallbackRejectedError(CallbackRejectReason.SIGNATURE_INVALID)
    return ctx
