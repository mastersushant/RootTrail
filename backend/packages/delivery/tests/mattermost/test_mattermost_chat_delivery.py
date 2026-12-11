"""Mattermost Chat Delivery (T067, T092): the reusable SPI suite D1-D8 against a respx stub of the
Mattermost REST v4 API, plus the Mattermost wire payloads, error mapping and guard profiles."""

import asyncio
import base64
import hashlib
import hmac
import json
import uuid
from collections.abc import Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, cast

import httpx
import pytest
import respx

from roottrail_delivery.mattermost import (
    OPENER_TTL,
    HmacOpenerSigner,
    MattermostChatDelivery,
    MattermostClient,
    read_bot_token,
)
from roottrail_delivery.spi import (
    ChannelRef,
    DeliveryReceipt,
    InteractiveAction,
    Permanent,
    Retryable,
    UserRef,
)
from roottrail_delivery.testing.contract import (
    ChatDeliveryContractSuite,
    DeliveryCase,
    Scenario,
    WireCall,
    WireKind,
    sample_message,
)
from roottrail_delivery.testing.fakes import StaticServiceCatalog
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import AuditAction, AuditClassification, BudgetLimits, ServiceSnapshot
from roottrail_safety.killswitch import KillSwitchGuard, KillSwitchState, service_scope
from roottrail_safety.policy import ChatTarget, ChatWriteGuard, ChatWriteProfile
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import InMemoryTraceWriter

BASE = "https://mm.example"
TOKEN = "tok-" + "z" * 22
NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
SHADOW = "s" * 26
INCIDENT = "i" * 26
OTHER = "o" * 26
DM = "d" * 26
BOT = "b" * 26
RESOLVER = "r" * 26
POST_ID = "p" * 26
REPLY_ID = "q" * 26
SERVICE_ID = uuid.UUID(int=7)
INVESTIGATION_ID = uuid.UUID("0b9a4a52-5d1c-4c4f-9a43-6f0f6d1d2e01")
ACTIONS_URL = "https://roottrail.example/api/v1/integrations/mattermost/actions"
HMAC_KEY = b"k" * 32
RETRY_AFTER = 7.0


def _service() -> ServiceSnapshot:
    return ServiceSnapshot(
        id=SERVICE_ID,
        key="checkout",
        display_name="Checkout",
        shadow_channel_ref=SHADOW,
        incident_channel_ref=INCIDENT,
        budget=BudgetLimits(wall_clock_s=600, max_tokens=100_000, max_tool_calls=40, max_rounds=4),
    )


class MattermostHarness:
    """``ChatDeliveryHarness`` over a respx router standing in for Mattermost."""

    secret = TOKEN
    bot_id = BOT
    stub_post_id = POST_ID
    retry_after = RETRY_AFTER
    channel = ChannelRef(id=SHADOW, service_id=SERVICE_ID, investigation_id=INVESTIGATION_ID)
    unconfigured_channel = ChannelRef(
        id=OTHER, service_id=SERVICE_ID, investigation_id=INVESTIGATION_ID
    )
    user = UserRef(id=RESOLVER, service_id=SERVICE_ID, investigation_id=INVESTIGATION_ID)
    not_applicable: Mapping[DeliveryCase, str] = {}

    def __init__(self, router: respx.MockRouter, profile: ChatWriteProfile) -> None:
        self.router = router
        self.scenario = Scenario.SUCCESS
        self.clock = FixedClock(NOW)
        self.kill_switch = KillSwitchState(self.clock)
        self.kill_switch.apply_snapshot({})
        self.writer = InMemoryTraceWriter(
            PipelineRedactor(HmacPseudonymiser(b"c" * 32)), now=self.clock.now
        )
        guard = ChatWriteGuard(profile, KillSwitchGuard(self.kill_switch), self.writer)
        self.client = MattermostClient(BASE, TOKEN, guard)
        self.delivery = MattermostChatDelivery(
            self.client,
            StaticServiceCatalog([_service()]),
            bot_user_id=BOT,
            actions_url=ACTIONS_URL,
            signer=HmacOpenerSigner(HMAC_KEY),
            clock=self.clock,
        )
        router.route(method="POST", path="/api/v4/posts").mock(side_effect=self._respond)
        router.route(method="PUT", path__regex=r"^/api/v4/posts/[a-z0-9]{26}/patch$").mock(
            side_effect=self._respond
        )
        router.route(method="POST", path="/api/v4/channels/direct").mock(side_effect=self._respond)
        router.route(method="GET", path__regex=r"^/api/v4/users/[a-z0-9]{26}$").mock(
            side_effect=self._respond
        )

    def arrange(self, scenario: Scenario) -> None:
        self.scenario = scenario

    async def _respond(self, request: httpx.Request) -> httpx.Response:
        match self.scenario:
            case Scenario.SERVER_ERROR:
                return httpx.Response(503, json={"message": "unavailable"})
            case Scenario.SECRET_IN_ERROR:
                return httpx.Response(500, text=f"bad token {TOKEN}")
            case Scenario.TIMEOUT:
                raise httpx.ReadTimeout("timed out", request=request)
            case Scenario.RATE_LIMITED:
                return httpx.Response(429, headers={"Retry-After": "7"}, json={})
            case Scenario.FORBIDDEN:
                return httpx.Response(403, json={"id": "api.context.permissions.app_error"})
            case Scenario.NOT_FOUND:
                return httpx.Response(404, json={"id": "app.channel.get.existing.app_error"})
            case Scenario.SLOW:
                await asyncio.sleep(30)
                return httpx.Response(504)
            case Scenario.SUCCESS:
                return self._success(request)

    @staticmethod
    def _success(request: httpx.Request) -> httpx.Response:
        path = request.url.path
        if request.method == "GET":
            return httpx.Response(200, json={"id": path.rsplit("/", 1)[1], "username": "alice"})
        body = cast("Any", json.loads(request.content))
        if path == "/api/v4/channels/direct":
            return httpx.Response(201, json={"id": DM, "type": "D"})
        if path.endswith("/patch"):
            return httpx.Response(200, json={"id": path.split("/")[4], **body})
        post_id = REPLY_ID if body.get("root_id") else POST_ID
        return httpx.Response(201, json={"id": post_id, **body})

    def wire_calls(self) -> Sequence[WireCall]:
        return [_describe(call.request) for call in self.router.calls]

    def guarded_calls(self) -> int:
        return sum(1 for e in self.writer.audit_events if e.action is AuditAction.EXTERNAL_CALL)

    def refused_calls(self) -> int:
        return sum(
            1 for e in self.writer.audit_events if e.action is AuditAction.EXTERNAL_CALL_BLOCKED
        )


def _describe(request: httpx.Request) -> WireCall:
    path = request.url.path
    body: Any = json.loads(request.content) if request.content else None
    if path == "/api/v4/channels/direct":
        return WireCall(kind=WireKind.OPEN_DIRECT, members=tuple(body))
    if not isinstance(body, dict):
        return WireCall(kind=WireKind.OTHER)
    post = cast("dict[str, Any]", body)
    attachments = cast("list[dict[str, Any]]", post.get("props", {}).get("attachments", []))
    actions = [a for att in attachments for a in att.get("actions", [])]
    text = "\n".join([str(post.get("message", "")), *(str(a.get("name", "")) for a in actions)])
    contexts = tuple(cast("Mapping[str, Any]", a["integration"]["context"]) for a in actions)
    if path.endswith("/patch"):
        return WireCall(
            kind=WireKind.UPDATE, post_id=path.split("/")[4], text=text, action_contexts=contexts
        )
    root = post.get("root_id")
    return WireCall(
        kind=WireKind.REPLY if root else WireKind.POST,
        channel=post.get("channel_id"),
        root_id=root,
        text=text,
        action_contexts=contexts,
    )


@pytest.fixture
def mm() -> Iterator[MattermostHarness]:
    with respx.mock(base_url=BASE, assert_all_called=False, assert_all_mocked=True) as router:
        yield MattermostHarness(router, ChatWriteProfile.FULL)


class TestMattermostChatDeliveryContract(ChatDeliveryContractSuite):
    @pytest.fixture
    def harness(self, mm: MattermostHarness) -> MattermostHarness:
        return mm


# --- Mattermost wire payloads ----------------------------------------------------------------


def _body(mm: MattermostHarness, index: int = -1) -> dict[str, Any]:
    return cast("dict[str, Any]", json.loads(mm.router.calls[index].request.content))


async def test_post_payload_and_bearer_token(mm: MattermostHarness) -> None:
    receipt = await mm.delivery.post(mm.channel, sample_message())
    assert receipt == DeliveryReceipt(platform="mattermost", channel=mm.channel, post_id=POST_ID)
    request = mm.router.calls[0].request
    assert request.headers["Authorization"] == f"Bearer {TOKEN}"
    body = _body(mm)
    assert set(body) == {"channel_id", "message", "props"}
    assert body["channel_id"] == SHADOW
    assert body["message"].startswith(
        "#### :mag: RootTrail RCA - checkout - HighErrorRate (critical)   [SHADOW]"
    )
    assert (
        "1. Deploy abc123 introduced a null-pointer in the cart handler - HIGH 0.82 - "
        in (body["message"])
    )
    assert "verifier: supported  [E3] [E7]" in body["message"]
    (attachment,) = body["props"]["attachments"]
    names = [a["name"] for a in attachment["actions"]]
    assert names == ["Acknowledge", "Correct", "Partially correct", "Wrong", "Useful", "Not useful"]
    for action in attachment["actions"]:
        assert action["type"] == "button"
        assert action["id"].isalnum()
        assert action["integration"]["url"] == ACTIONS_URL


async def test_opener_signature_verifies_with_the_callback_key(mm: MattermostHarness) -> None:
    await mm.delivery.post(mm.channel, sample_message())
    (attachment,) = _body(mm)["props"]["attachments"]
    expected_exp = int((NOW + OPENER_TTL).timestamp())
    for action in attachment["actions"]:
        context = action["integration"]["context"]
        assert context["exp"] == expected_exp
        signed = (
            f"roottrail-opener-v1|{context['investigationId']}|{context['action']}|{context['exp']}"
        ).encode()
        digest = hmac.new(HMAC_KEY, signed, hashlib.sha256).digest()
        assert context["sig"] == base64.urlsafe_b64encode(digest).rstrip(b"=").decode()
        assert InteractiveAction(context["action"])


async def test_patch_and_reply_payloads(mm: MattermostHarness) -> None:
    receipt = await mm.delivery.post(mm.channel, sample_message())
    await mm.delivery.update(receipt, sample_message(limitations=("late alert joined",)))
    patch = mm.router.calls[1].request
    assert patch.method == "PUT"
    assert patch.url.path == f"/api/v4/posts/{POST_ID}/patch"
    patch_body = _body(mm, 1)
    assert set(patch_body) == {"message", "props"}
    assert "late alert joined" in patch_body["message"]
    reply = await mm.delivery.reply(receipt, "Auto-resolved at 10:40")
    assert reply == DeliveryReceipt(
        platform="mattermost", channel=mm.channel, post_id=REPLY_ID, root_id=POST_ID
    )
    assert _body(mm) == {
        "channel_id": SHADOW,
        "root_id": POST_ID,
        "message": "Auto-resolved at 10:40",
    }
    # A reply to a reply stays in the original thread.
    await mm.delivery.reply(reply, "again")
    assert _body(mm)["root_id"] == POST_ID


async def test_direct_message_payloads(mm: MattermostHarness) -> None:
    await mm.delivery.send_direct(mm.user, "Please grade")
    opened, posted = mm.router.calls
    assert json.loads(opened.request.content) == [BOT, RESOLVER]
    assert json.loads(posted.request.content) == {"channel_id": DM, "message": "Please grade"}


async def test_mentions_and_broadcasts_are_neutralised(mm: MattermostHarness) -> None:
    message = sample_message(next_steps=("ping @channel and @alice <!here>",))
    await mm.delivery.post(mm.channel, message)
    text = _body(mm)["message"]
    assert "@channel" not in text
    assert "@alice" not in text
    assert "<!here>" not in text
    await mm.delivery.reply(
        DeliveryReceipt(platform="mattermost", channel=mm.channel, post_id=POST_ID), "@all done"
    )
    assert "@all" not in _body(mm)["message"]


async def test_long_messages_are_capped(mm: MattermostHarness) -> None:
    steps = tuple("x" * 390 for _ in range(100))
    await mm.delivery.post(mm.channel, sample_message(next_steps=steps))
    text = _body(mm)["message"]
    assert len(text) <= 16_000
    assert text.rstrip().endswith(f"({sample_message().investigation_url})")


@pytest.mark.parametrize(
    ("status", "expected"),
    [(403, Permanent), (404, Permanent), (400, Permanent), (500, Retryable), (502, Retryable)],
)
async def test_update_and_reply_error_mapping(
    mm: MattermostHarness, status: int, expected: type[Exception]
) -> None:
    receipt = DeliveryReceipt(platform="mattermost", channel=mm.channel, post_id=POST_ID)
    mm.router.routes.clear()
    mm.router.route().mock(return_value=httpx.Response(status, json={}))
    with pytest.raises(expected):
        await mm.delivery.update(receipt, sample_message())
    with pytest.raises(expected):
        await mm.delivery.reply(receipt, "x")


async def test_retry_after_http_date(mm: MattermostHarness) -> None:
    when = datetime.now(UTC) + timedelta(seconds=120)
    mm.router.routes.clear()
    mm.router.route().mock(
        return_value=httpx.Response(
            429, headers={"Retry-After": when.strftime("%a, %d %b %Y %H:%M:%S GMT")}
        )
    )
    with pytest.raises(Retryable) as caught:
        await mm.delivery.post(mm.channel, sample_message())
    assert caught.value.retry_after is not None
    assert 100 <= caught.value.retry_after <= 121


async def test_connection_refused_is_retryable(mm: MattermostHarness) -> None:
    mm.router.routes.clear()
    mm.router.route().mock(side_effect=httpx.ConnectError("refused"))
    with pytest.raises(Retryable):
        await mm.delivery.post(mm.channel, sample_message())


async def test_redirect_is_not_followed(mm: MattermostHarness) -> None:
    mm.router.routes.clear()
    mm.router.route().mock(
        return_value=httpx.Response(302, headers={"Location": "https://evil.example/"})
    )
    with pytest.raises(Permanent):
        await mm.delivery.post(mm.channel, sample_message())
    assert len(mm.router.calls) == 1


async def test_kill_switch_blocks_posting(mm: MattermostHarness) -> None:
    mm.kill_switch.apply_snapshot({service_scope(SERVICE_ID): True})
    with pytest.raises(Permanent):
        await mm.delivery.post(mm.channel, sample_message())
    assert not mm.router.calls


async def test_unknown_service_is_permanent(mm: MattermostHarness) -> None:
    channel = ChannelRef(id=SHADOW, service_id=uuid.UUID(int=99))
    with pytest.raises(Permanent):
        await mm.delivery.post(channel, sample_message())
    assert not mm.router.calls


async def test_incident_channel_is_allowed(mm: MattermostHarness) -> None:
    channel = ChannelRef(id=INCIDENT, service_id=SERVICE_ID, investigation_id=INVESTIGATION_ID)
    await mm.delivery.post(channel, sample_message())
    assert _body(mm)["channel_id"] == INCIDENT


async def test_writes_are_audited_as_approved_writes(mm: MattermostHarness) -> None:
    await mm.delivery.post(mm.channel, sample_message())
    (event,) = mm.writer.audit_events
    assert event.action is AuditAction.EXTERNAL_CALL
    assert event.classification is AuditClassification.WRITE
    assert event.approved is True
    assert event.investigation_id == INVESTIGATION_ID


async def test_user_lookup_is_audited_as_read(mm: MattermostHarness) -> None:
    target = ChatTarget(service_id=SERVICE_ID, shadow_channel=SHADOW, bot_user_id=BOT)
    user = await mm.client.get_user(target, RESOLVER)
    assert user["id"] == RESOLVER
    (event,) = mm.writer.audit_events
    assert event.classification is AuditClassification.READ


async def test_callback_only_profile_refuses_posts_before_sending() -> None:
    with respx.mock(base_url=BASE, assert_all_called=False) as router:
        harness = MattermostHarness(router, ChatWriteProfile.CALLBACK_ONLY)
        with pytest.raises(Permanent):
            await harness.delivery.post(harness.channel, sample_message())
        assert not router.calls
        assert harness.refused_calls() == 1
        target = ChatTarget(service_id=SERVICE_ID, shadow_channel=SHADOW, bot_user_id=BOT)
        await harness.client.get_user(target, RESOLVER)
        assert len(router.calls) == 1


def test_read_bot_token(tmp_path: Path) -> None:
    token_file = tmp_path / "token"
    token_file.write_text(f"{TOKEN}\n", encoding="utf-8")
    assert read_bot_token(token_file) == TOKEN
    token_file.write_text("  \n", encoding="utf-8")
    with pytest.raises(RuntimeError, match="empty"):
        read_bot_token(token_file)
    with pytest.raises(RuntimeError, match="not readable"):
        read_bot_token(tmp_path / "missing")


def test_reprs_hide_secrets(mm: MattermostHarness) -> None:
    assert TOKEN not in repr(mm.client)
    assert TOKEN not in repr(mm.delivery)
    assert "k" * 32 not in repr(HmacOpenerSigner(HMAC_KEY))


def test_signer_rejects_short_keys() -> None:
    with pytest.raises(ValueError, match="at least 32 bytes"):
        HmacOpenerSigner(b"short")
