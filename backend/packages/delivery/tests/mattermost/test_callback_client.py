"""T114: `MattermostCallbackClient` runs only with the `CALLBACK_ONLY` guard profile (plan P18)."""

from datetime import UTC, datetime

import httpx
import pytest

from roottrail_delivery.mattermost.callback_client import MattermostCallbackClient
from roottrail_domain.clock import FixedClock
from roottrail_safety.killswitch import KillSwitchGuard, KillSwitchState
from roottrail_safety.policy import ChatWriteGuard, ChatWriteProfile
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import InMemoryTraceWriter


def guard(profile: ChatWriteProfile) -> ChatWriteGuard:
    state = KillSwitchState(FixedClock(datetime(2026, 12, 10, tzinfo=UTC)))
    writer = InMemoryTraceWriter(PipelineRedactor(HmacPseudonymiser(b"k" * 32)))
    return ChatWriteGuard(profile, KillSwitchGuard(state), writer)


def test_full_profile_is_refused() -> None:
    with pytest.raises(ValueError, match="CALLBACK_ONLY"):
        MattermostCallbackClient("http://mm", "token", guard(ChatWriteProfile.FULL))


async def test_callback_only_profile_builds_and_hides_the_token() -> None:
    client = MattermostCallbackClient(
        "http://mm",
        "secret-token-0123456789",
        guard(ChatWriteProfile.CALLBACK_ONLY),
        transport=httpx.MockTransport(lambda _: httpx.Response(500)),
    )
    try:
        assert "secret-token" not in repr(client)
        assert repr(client).startswith("MattermostCallbackClient(")
    finally:
        await client.aclose()
