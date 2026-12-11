"""T113: signed callback contexts (FR-039, contracts/chat-delivery-spi.md "Callback security")."""

import base64
import hashlib
import hmac
import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import pytest

from roottrail_delivery.mattermost.callback_signer import (
    CALLBACK_DOMAIN,
    STATE_TTL,
    CallbackRejectedError,
    CallbackSigner,
    OpenerContext,
    StateContext,
    new_nonce,
    parse_context,
)
from roottrail_delivery.mattermost.opener_context import (
    OPENER_TTL,
    HmacOpenerSigner,
    opener_expiry,
)
from roottrail_delivery.spi import InteractiveAction
from roottrail_safety.trace import CallbackRejectReason

KEY: Final = b"k" * 32
OLD_KEY: Final = b"o" * 32
OTHER_KEY: Final = b"x" * 32
NOW: Final = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
USER: Final = "abcdefghijklmnopqrstuvwxyz"
INVESTIGATION: Final = uuid.UUID("11111111-2222-3333-4444-555555555555")


def opener_payload(signer_key: bytes = KEY, *, exp: int | None = None) -> dict[str, Any]:
    exp = exp if exp is not None else opener_expiry(NOW)
    return {
        "investigationId": str(INVESTIGATION),
        "action": "ACKNOWLEDGE",
        "exp": exp,
        "sig": HmacOpenerSigner(signer_key).sign(INVESTIGATION, InteractiveAction.ACKNOWLEDGE, exp),
    }


def reason(excinfo: pytest.ExceptionInfo[CallbackRejectedError]) -> CallbackRejectReason:
    return excinfo.value.reason


def test_opener_signed_by_the_worker_verifies() -> None:
    ctx = parse_context(opener_payload())
    assert isinstance(ctx, OpenerContext)
    CallbackSigner(KEY).verify_opener(ctx, NOW)


def test_signer_signs_openers_like_the_worker() -> None:
    exp = opener_expiry(NOW)
    action = InteractiveAction.USEFUL
    assert CallbackSigner(KEY).sign(INVESTIGATION, action, exp) == HmacOpenerSigner(KEY).sign(
        INVESTIGATION, action, exp
    )


def test_opener_expires_after_30_days() -> None:
    ctx = parse_context(opener_payload())
    assert isinstance(ctx, OpenerContext)
    signer = CallbackSigner(KEY)
    signer.verify_opener(ctx, NOW + OPENER_TTL - timedelta(seconds=1))
    with pytest.raises(CallbackRejectedError) as excinfo:
        signer.verify_opener(ctx, NOW + OPENER_TTL)
    assert reason(excinfo) is CallbackRejectReason.SIGNATURE_EXPIRED


@pytest.mark.parametrize(
    "change",
    [
        {"action": "USEFUL"},
        {"investigationId": str(uuid.uuid4())},
        {"exp": opener_expiry(NOW) + 3600},
    ],
)
def test_tampered_opener_is_invalid(change: dict[str, Any]) -> None:
    ctx = parse_context({**opener_payload(), **change})
    assert isinstance(ctx, OpenerContext)
    with pytest.raises(CallbackRejectedError) as excinfo:
        CallbackSigner(KEY).verify_opener(ctx, NOW)
    assert reason(excinfo) is CallbackRejectReason.SIGNATURE_INVALID


def test_rotation_accepts_the_previous_key_and_signs_with_the_current() -> None:
    old = parse_context(opener_payload(OLD_KEY))
    assert isinstance(old, OpenerContext)
    rotating = CallbackSigner(KEY, OLD_KEY)
    rotating.verify_opener(old, NOW)
    issued = rotating.issue(INVESTIGATION, "ACKNOWLEDGE", USER, new_nonce(), NOW)
    CallbackSigner(KEY).verify_state(issued, NOW)  # the current key alone verifies new contexts
    with pytest.raises(CallbackRejectedError):
        CallbackSigner(KEY).verify_opener(old, NOW)  # after the rotation the old key is gone
    with pytest.raises(CallbackRejectedError):
        CallbackSigner(KEY, OTHER_KEY).verify_opener(old, NOW)


def test_state_context_round_trip_and_ten_minute_expiry() -> None:
    signer = CallbackSigner(KEY)
    nonce = new_nonce()
    issued = signer.issue(INVESTIGATION, "USEFUL", USER, nonce, NOW)
    assert issued.exp == int((NOW + STATE_TTL).timestamp())
    assert issued.expires_at == NOW + STATE_TTL
    parsed = parse_context(issued.as_payload())
    assert parsed == issued
    assert isinstance(parsed, StateContext)
    signer.verify_state(parsed, NOW + STATE_TTL - timedelta(seconds=1))
    with pytest.raises(CallbackRejectedError) as excinfo:
        signer.verify_state(parsed, NOW + STATE_TTL)
    assert reason(excinfo) is CallbackRejectReason.SIGNATURE_EXPIRED


@pytest.mark.parametrize(
    "change",
    [
        {"mattermostUserId": "zzzzzzzzzzzzzzzzzzzzzzzzzz"},
        {"nonce": "0" * 32},
        {"action": "NOT_USEFUL"},
    ],
)
def test_tampered_state_context_is_invalid(change: dict[str, Any]) -> None:
    signer = CallbackSigner(KEY)
    payload = {**signer.issue(INVESTIGATION, "USEFUL", USER, new_nonce(), NOW).as_payload()}
    ctx = parse_context({**payload, **change})
    assert isinstance(ctx, StateContext)
    with pytest.raises(CallbackRejectedError) as excinfo:
        signer.verify_state(ctx, NOW)
    assert reason(excinfo) is CallbackRejectReason.SIGNATURE_INVALID


def test_domain_separation_an_opener_signature_never_verifies_as_a_state_context() -> None:
    """An opener sig over the same fields cannot be replayed as a state-changing context."""
    exp = int((NOW + timedelta(minutes=5)).timestamp())
    nonce = new_nonce()
    forged_input = f"roottrail-opener-v1|{INVESTIGATION}|ACKNOWLEDGE|{USER}|{nonce}|{exp}"
    digest = hmac.new(KEY, forged_input.encode(), hashlib.sha256).digest()
    sig = base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
    ctx = StateContext(INVESTIGATION, "ACKNOWLEDGE", USER, nonce, exp, sig)
    with pytest.raises(CallbackRejectedError):
        CallbackSigner(KEY).verify_state(ctx, NOW)
    assert CALLBACK_DOMAIN == "roottrail-callback-v1|"


@pytest.mark.parametrize(
    "raw",
    [
        None,
        "ctx",
        {},
        {"investigationId": "not-a-uuid", "action": "ACKNOWLEDGE", "exp": 1, "sig": "x" * 43},
        {"investigationId": str(INVESTIGATION), "action": "DELETE", "exp": 1, "sig": "x" * 43},
        {"investigationId": str(INVESTIGATION), "action": "ACKNOWLEDGE", "exp": "1", "sig": "x"},
        {"investigationId": str(INVESTIGATION), "action": "ACKNOWLEDGE", "exp": True, "sig": "x"},
        {"investigationId": str(INVESTIGATION), "action": "ACKNOWLEDGE", "exp": 1, "sig": "short"},
        {**opener_payload(), "nonce": new_nonce()},  # a state context needs the bound user too
        {**opener_payload(), "nonce": "XYZ", "mattermostUserId": USER},
        {**opener_payload(), "nonce": new_nonce(), "mattermostUserId": "Bad User"},
    ],
)
def test_malformed_context_is_invalid(raw: object) -> None:
    with pytest.raises(CallbackRejectedError) as excinfo:
        parse_context(raw)
    assert reason(excinfo) is CallbackRejectReason.SIGNATURE_INVALID


def test_keys_must_be_long_enough_and_are_not_shown() -> None:
    with pytest.raises(ValueError, match="at least 32 bytes"):
        CallbackSigner(b"short")
    with pytest.raises(ValueError, match="at least 32 bytes"):
        CallbackSigner(KEY, b"short")
    assert "k" * 8 not in repr(CallbackSigner(KEY, OLD_KEY))


def test_nonces_are_128_bit_hex() -> None:
    nonces = {new_nonce() for _ in range(100)}
    assert len(nonces) == 100
    assert all(len(n) == 32 and int(n, 16) >= 0 for n in nonces)


def test_previous_key_stops_verifying_after_its_not_after() -> None:
    """Security review L9: `callback-hmac-previous-key-not-after` retires the previous key even
    if the Secret still holds it; the current key is unaffected."""
    old = parse_context(opener_payload(OLD_KEY))
    current = parse_context(opener_payload(KEY))
    assert isinstance(old, OpenerContext)
    assert isinstance(current, OpenerContext)
    rotating = CallbackSigner(KEY, OLD_KEY, previous_not_after=NOW)
    rotating.verify_opener(old, NOW)  # until the instant itself
    later = NOW + timedelta(seconds=1)
    with pytest.raises(CallbackRejectedError) as raised:
        rotating.verify_opener(old, later)
    assert reason(raised) is CallbackRejectReason.SIGNATURE_INVALID
    rotating.verify_opener(current, later)
    with pytest.raises(ValueError, match="timezone-aware"):
        CallbackSigner(KEY, OLD_KEY, previous_not_after=datetime(2026, 12, 1))  # noqa: DTZ001
