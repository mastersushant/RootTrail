"""``ChatDeliveryContractSuite``: the reusable pytest base class for guarantees D1-D8 of
contracts/chat-delivery-spi.md (FR-020, ES-Testing).

Every ``ChatDelivery`` implementation's test module subclasses it and overrides the ``harness``
fixture with an object implementing ``ChatDeliveryHarness``, which drives the implementation and
its stub platform (respx for Mattermost, T067; a future Slack or Teams adapter brings its own
stub)::

    class TestMattermostContract(ChatDeliveryContractSuite):
        @pytest.fixture
        def harness(self) -> Iterator[ChatDeliveryHarness]:
            with respx.mock(...) as router:
                yield MattermostHarness(router)

The harness describes each request the stub received as a platform-neutral ``WireCall`` so the
suite can check addressing and rendering without knowing the wire format. A case that cannot
apply is listed in ``harness.not_applicable`` with a reason and reported as skipped.

D6 here covers the channel post: every button carries an opener context only (no nonce, no
user). The user-bound, single-use state-changing step is issued by the callback handler (T113,
T114) and tested there; D7's ``CALLBACK_ONLY`` profile is tested with ``MattermostCallbackClient``.
"""

# ruff: noqa: S101 - a pytest base class: plain assert is the pytest idiom (as in **/tests/**)

import asyncio
import time
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any, Final, Protocol

import pytest
from pydantic import AnyUrl

from roottrail_delivery.spi import (
    AlertLine,
    ChannelRef,
    ChatDelivery,
    DeliveryError,
    DeliveryReceipt,
    EvidenceLink,
    HypothesisLine,
    InteractiveAction,
    Permanent,
    RcaMessage,
    Retryable,
    SimilarIncidentLine,
    UserRef,
)
from roottrail_domain.model import (
    ConfidenceBand,
    ExhaustedLimit,
    Outcome,
    PostingMode,
    VerificationStatus,
    VerifierVerdict,
)

__all__ = [
    "CANCEL_GRACE_S",
    "ChatDeliveryContractSuite",
    "ChatDeliveryHarness",
    "DeliveryCase",
    "Scenario",
    "WireCall",
    "WireKind",
    "sample_message",
]

CANCEL_GRACE_S: Final = 2.0
"""D8: a cancelled or timed-out call must return within this many seconds."""
OPENER_KEYS: Final = frozenset({"investigationId", "action", "exp", "sig"})


class Scenario(StrEnum):
    """Stub platform behaviour the harness arranges before a case runs (for every request)."""

    SUCCESS = "SUCCESS"
    SERVER_ERROR = "SERVER_ERROR"  # 5xx
    TIMEOUT = "TIMEOUT"  # the request times out
    RATE_LIMITED = "RATE_LIMITED"  # 429 with Retry-After = harness.retry_after
    FORBIDDEN = "FORBIDDEN"  # 403 (bot not in channel)
    NOT_FOUND = "NOT_FOUND"  # 404 (channel)
    SLOW = "SLOW"  # answers far later than CANCEL_GRACE_S
    SECRET_IN_ERROR = "SECRET_IN_ERROR"  # noqa: S105 - 5xx whose body echoes harness.secret


class DeliveryCase(StrEnum):
    """The guarantees, as keys of ``ChatDeliveryHarness.not_applicable``."""

    D1_POST = "D1"
    D2_ADDRESSING = "D2"
    D3_DIRECT = "D3"
    D4_ERRORS = "D4"
    D5_RENDERING = "D5"
    D6_ACTIONS = "D6"
    D7_GUARD = "D7"
    D8_CANCELLATION = "D8"


class WireKind(StrEnum):
    POST = "POST"  # a new top-level post
    UPDATE = "UPDATE"  # an edit of an existing post
    REPLY = "REPLY"  # a post in a thread
    OPEN_DIRECT = "OPEN_DIRECT"  # opening a direct channel
    OTHER = "OTHER"


@dataclass(frozen=True, slots=True)
class WireCall:
    """One request the stub platform received, described platform-neutrally."""

    kind: WireKind
    channel: str | None = None
    """The channel the post/reply/update goes to."""
    post_id: str | None = None
    """UPDATE: the post being edited."""
    root_id: str | None = None
    """REPLY: the thread root."""
    text: str = ""
    """Every user-visible text of the request (message, attachments, button labels)."""
    action_contexts: tuple[Mapping[str, Any], ...] = ()
    """The callback context of every interactive button in the request."""
    members: tuple[str, ...] = field(default=())
    """OPEN_DIRECT: the users of the direct channel."""


class ChatDeliveryHarness(Protocol):
    """What an implementation's test module provides to ``ChatDeliveryContractSuite``."""

    delivery: ChatDelivery
    secret: str
    """The bot credential; SECRET_IN_ERROR echoes it in the error body (D4)."""
    channel: ChannelRef
    """A channel configured for the service (the write guard allows it)."""
    unconfigured_channel: ChannelRef
    """A channel not configured for the service (the write guard refuses it, D7)."""
    user: UserRef
    """The investigation's resolver (D3)."""
    bot_id: str
    """The bot's own platform user id (the only other member of a direct channel)."""
    stub_post_id: str
    """The post id the stub returns for new posts."""
    retry_after: float
    """The ``Retry-After`` seconds the RATE_LIMITED scenario sends."""
    not_applicable: Mapping[DeliveryCase, str]

    def arrange(self, scenario: Scenario) -> None:
        """Configure the stub platform for every following request."""
        ...

    def wire_calls(self) -> Sequence[WireCall]:
        """Requests that reached the stub so far, in order."""
        ...

    def guarded_calls(self) -> int:
        """Calls the injected write guard allowed (audited ``EXTERNAL_CALL``) so far."""
        ...

    def refused_calls(self) -> int:
        """Calls the injected write guard refused (audited ``EXTERNAL_CALL_BLOCKED``) so far."""
        ...


def sample_message(**overrides: Any) -> RcaMessage:
    """A complete RCA message (all FR-021 sections); ``overrides`` replace fields."""
    values: dict[str, Any] = {
        "investigation_id": uuid.UUID("0b9a4a52-5d1c-4c4f-9a43-6f0f6d1d2e01"),
        "service_key": "checkout",
        "mode": PostingMode.SHADOW,
        "alerts": (AlertLine(name="HighErrorRate", severity="critical"),),
        "outcome": Outcome.RCA,
        "top_hypotheses": (
            HypothesisLine(
                rank=1,
                claim="Deploy abc123 introduced a null-pointer in the cart handler",
                confidence_band=ConfidenceBand.HIGH,
                score=0.82,
                verifier_verdict=VerifierVerdict.SUPPORTED,
                evidence_labels=("E3", "E7"),
            ),
            HypothesisLine(
                rank=2,
                claim="Database connection pool exhausted",
                confidence_band=ConfidenceBand.MEDIUM,
                score=0.55,
                verifier_verdict=VerifierVerdict.WEAKENED,
                evidence_labels=("E2",),
            ),
        ),
        "key_evidence": (
            EvidenceLink(
                label="E3", title="deploy abc123 at 10:02", url=AnyUrl("https://git.example/c/1")
            ),
            EvidenceLink(label="E7", title="5xx rate", url=AnyUrl("https://grafana.example/d/abc")),
        ),
        "next_steps": ("Roll back deploy abc123",),
        "similar": (
            SimilarIncidentLine(
                reference="INC-1234",
                provenance="imported",
                occurred="2026-03",
                matched=("alertname", "category=deploy"),
                postmortem_url=AnyUrl("https://wiki.example/pm/1234"),
            ),
        ),
        "limitations": ("logs source timed out after 20 s",),
        "verification": VerificationStatus.VERIFIED,
        "investigation_url": AnyUrl(
            "https://roottrail.example/investigations/0b9a4a52-5d1c-4c4f-9a43-6f0f6d1d2e01"
        ),
        "actions": tuple(InteractiveAction),
    }
    values.update(overrides)
    return RcaMessage(**values)


class ChatDeliveryContractSuite:
    """Guarantees D1-D8. Subclasses provide the ``harness`` fixture."""

    @pytest.fixture
    def harness(self) -> ChatDeliveryHarness:
        raise NotImplementedError("override the harness fixture in the implementation's test")

    @staticmethod
    def _applies(harness: ChatDeliveryHarness, case: DeliveryCase) -> None:
        reason = harness.not_applicable.get(case)
        if reason is not None:
            pytest.skip(f"{case.value} not applicable: {reason}")

    async def _posted(self, harness: ChatDeliveryHarness) -> DeliveryReceipt:
        harness.arrange(Scenario.SUCCESS)
        return await harness.delivery.post(harness.channel, sample_message())

    # --- D1 ----------------------------------------------------------------------------------

    async def test_d1_post_returns_receipt_with_platform_post_id(
        self, harness: ChatDeliveryHarness
    ) -> None:
        self._applies(harness, DeliveryCase.D1_POST)
        receipt = await self._posted(harness)
        assert receipt.platform == harness.delivery.platform
        assert receipt.post_id == harness.stub_post_id
        assert receipt.channel == harness.channel
        (call,) = harness.wire_calls()
        assert call.kind is WireKind.POST
        assert call.channel == harness.channel.id

    async def test_d1_post_carries_every_fr021_section(self, harness: ChatDeliveryHarness) -> None:
        self._applies(harness, DeliveryCase.D1_POST)
        message = sample_message()
        await self._posted(harness)
        text = harness.wire_calls()[0].text
        expected = [
            "HighErrorRate",
            "Likely root cause (HIGH 0.82)",
            message.top_hypotheses[0].claim,
            "MEDIUM 0.55",
            "[E3]",
            "https://git.example/c/1",
            "https://grafana.example/d/abc",
            "Roll back deploy abc123",
            "INC-1234",
            "https://wiki.example/pm/1234",
            "logs source timed out after 20 s",
            str(message.investigation_url),
        ]
        missing = [item for item in expected if item not in text]
        assert not missing, f"missing from the posted message: {missing}"

    # --- D2 ----------------------------------------------------------------------------------

    async def test_d2_update_addresses_the_original_post(
        self, harness: ChatDeliveryHarness
    ) -> None:
        self._applies(harness, DeliveryCase.D2_ADDRESSING)
        receipt = await self._posted(harness)
        amended = sample_message(next_steps=("Check the cart handler logs",))
        updated = await harness.delivery.update(receipt, amended)
        assert updated.post_id == receipt.post_id
        call = harness.wire_calls()[-1]
        assert call.kind is WireKind.UPDATE
        assert call.post_id == receipt.post_id
        assert "Check the cart handler logs" in call.text

    async def test_d2_reply_addresses_the_thread(self, harness: ChatDeliveryHarness) -> None:
        self._applies(harness, DeliveryCase.D2_ADDRESSING)
        receipt = await self._posted(harness)
        reply = await harness.delivery.reply(receipt, "Late alert: HighLatency joined")
        assert reply.root_id == receipt.post_id
        call = harness.wire_calls()[-1]
        assert call.kind is WireKind.REPLY
        assert call.root_id == receipt.post_id
        assert call.channel == harness.channel.id
        assert "Late alert: HighLatency joined" in call.text

    # --- D3 ----------------------------------------------------------------------------------

    async def test_d3_send_direct_reaches_only_the_given_user(
        self, harness: ChatDeliveryHarness
    ) -> None:
        self._applies(harness, DeliveryCase.D3_DIRECT)
        harness.arrange(Scenario.SUCCESS)
        await harness.delivery.send_direct(harness.user, "Please grade the RCA")
        calls = harness.wire_calls()
        opened = [c for c in calls if c.kind is WireKind.OPEN_DIRECT]
        posts = [c for c in calls if c.kind in {WireKind.POST, WireKind.REPLY}]
        for call in opened:
            assert set(call.members) <= {harness.user.id, harness.bot_id}
            assert harness.user.id in call.members
        assert len(posts) == 1
        assert posts[0].channel not in {harness.channel.id, harness.unconfigured_channel.id}
        assert "Please grade the RCA" in posts[0].text

    # --- D4 ----------------------------------------------------------------------------------

    @pytest.mark.parametrize(
        ("scenario", "expected"),
        [
            (Scenario.SERVER_ERROR, Retryable),
            (Scenario.TIMEOUT, Retryable),
            (Scenario.RATE_LIMITED, Retryable),
            (Scenario.FORBIDDEN, Permanent),
            (Scenario.NOT_FOUND, Permanent),
        ],
    )
    async def test_d4_error_mapping(
        self,
        harness: ChatDeliveryHarness,
        scenario: Scenario,
        expected: type[DeliveryError],
    ) -> None:
        self._applies(harness, DeliveryCase.D4_ERRORS)
        harness.arrange(scenario)
        with pytest.raises(DeliveryError) as caught:
            await harness.delivery.post(harness.channel, sample_message())
        assert type(caught.value) is expected
        if scenario is Scenario.RATE_LIMITED:
            assert isinstance(caught.value, Retryable)
            assert caught.value.retry_after == pytest.approx(harness.retry_after)

    async def test_d4_errors_never_carry_the_secret(self, harness: ChatDeliveryHarness) -> None:
        self._applies(harness, DeliveryCase.D4_ERRORS)
        harness.arrange(Scenario.SECRET_IN_ERROR)
        with pytest.raises(DeliveryError) as caught:
            await harness.delivery.post(harness.channel, sample_message())
        exc = caught.value
        rendered = [str(exc), repr(exc), *map(str, exc.args)]
        assert all(harness.secret not in r for r in rendered)
        assert exc.__cause__ is None or harness.secret not in str(exc.__cause__)

    # --- D5 ----------------------------------------------------------------------------------

    async def test_d5_shadow_tag_only_in_shadow_mode(self, harness: ChatDeliveryHarness) -> None:
        self._applies(harness, DeliveryCase.D5_RENDERING)
        harness.arrange(Scenario.SUCCESS)
        await harness.delivery.post(harness.channel, sample_message(mode=PostingMode.SHADOW))
        await harness.delivery.post(harness.channel, sample_message(mode=PostingMode.ASSIST))
        shadow, assist = harness.wire_calls()
        assert "[SHADOW]" in shadow.text
        assert "[SHADOW]" not in assist.text

    @pytest.mark.parametrize(
        "status",
        [VerificationStatus.UNVERIFIED_DEADLINE, VerificationStatus.UNVERIFIED_KILL_SWITCH],
    )
    async def test_d5_unverified_label(
        self, harness: ChatDeliveryHarness, status: VerificationStatus
    ) -> None:
        self._applies(harness, DeliveryCase.D5_RENDERING)
        harness.arrange(Scenario.SUCCESS)
        await harness.delivery.post(harness.channel, sample_message(verification=status))
        assert "UNVERIFIED - partial" in harness.wire_calls()[0].text

    async def test_d5_verified_has_no_unverified_label(self, harness: ChatDeliveryHarness) -> None:
        self._applies(harness, DeliveryCase.D5_RENDERING)
        await self._posted(harness)
        assert "UNVERIFIED" not in harness.wire_calls()[0].text

    async def test_d5_insufficient_evidence_and_partial_budget_layouts(
        self, harness: ChatDeliveryHarness
    ) -> None:
        self._applies(harness, DeliveryCase.D5_RENDERING)
        harness.arrange(Scenario.SUCCESS)
        await harness.delivery.post(
            harness.channel,
            sample_message(outcome=Outcome.INSUFFICIENT_EVIDENCE, top_hypotheses=()),
        )
        await harness.delivery.post(
            harness.channel,
            sample_message(outcome=Outcome.PARTIAL_BUDGET, exhausted_limit=ExhaustedLimit.TOKENS),
        )
        insufficient, partial = harness.wire_calls()
        assert "Insufficient evidence" in insufficient.text
        assert "Likely root cause" not in insufficient.text
        assert "Partial (budget: tokens)" in partial.text

    # --- D6 ----------------------------------------------------------------------------------

    async def test_d6_buttons_carry_opener_context_only(self, harness: ChatDeliveryHarness) -> None:
        self._applies(harness, DeliveryCase.D6_ACTIONS)
        message = sample_message()
        await self._posted(harness)
        contexts = harness.wire_calls()[0].action_contexts
        assert {c.get("action") for c in contexts} == {a.value for a in message.actions}
        for context in contexts:
            assert set(context) == OPENER_KEYS, "openers carry no nonce and no user (FR-039)"
            assert context["investigationId"] == str(message.investigation_id)
            assert isinstance(context["exp"], int)
            assert context["exp"] > time.time()
            assert isinstance(context["sig"], str)
            assert context["sig"]

    async def test_d6_no_actions_no_buttons(self, harness: ChatDeliveryHarness) -> None:
        self._applies(harness, DeliveryCase.D6_ACTIONS)
        harness.arrange(Scenario.SUCCESS)
        await harness.delivery.post(harness.channel, sample_message(actions=()))
        assert harness.wire_calls()[0].action_contexts == ()

    # --- D7 ----------------------------------------------------------------------------------

    async def test_d7_every_call_passes_the_write_guard(self, harness: ChatDeliveryHarness) -> None:
        self._applies(harness, DeliveryCase.D7_GUARD)
        receipt = await self._posted(harness)
        await harness.delivery.update(receipt, sample_message())
        await harness.delivery.reply(receipt, "resolved")
        await harness.delivery.send_direct(harness.user, "grade please")
        assert harness.guarded_calls() == len(harness.wire_calls())
        assert harness.refused_calls() == 0

    async def test_d7_refused_call_sends_nothing_and_is_permanent(
        self, harness: ChatDeliveryHarness
    ) -> None:
        self._applies(harness, DeliveryCase.D7_GUARD)
        harness.arrange(Scenario.SUCCESS)
        with pytest.raises(Permanent):
            await harness.delivery.post(harness.unconfigured_channel, sample_message())
        assert harness.wire_calls() == []
        assert harness.refused_calls() == 1

    # --- D8 ----------------------------------------------------------------------------------

    async def test_d8_timeout_expiry_raises_promptly(self, harness: ChatDeliveryHarness) -> None:
        self._applies(harness, DeliveryCase.D8_CANCELLATION)
        harness.arrange(Scenario.SLOW)
        started = time.monotonic()
        receipt: DeliveryReceipt | None = None
        with pytest.raises(TimeoutError):
            async with asyncio.timeout(0.2):
                receipt = await harness.delivery.post(harness.channel, sample_message())
        assert time.monotonic() - started < CANCEL_GRACE_S
        assert receipt is None

    async def test_d8_task_cancellation_propagates(self, harness: ChatDeliveryHarness) -> None:
        self._applies(harness, DeliveryCase.D8_CANCELLATION)
        harness.arrange(Scenario.SLOW)
        task = asyncio.create_task(harness.delivery.post(harness.channel, sample_message()))
        await asyncio.sleep(0.1)
        started = time.monotonic()
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task
        assert time.monotonic() - started < CANCEL_GRACE_S
