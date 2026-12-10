"""Chat-write guard (T030a, FR-006, R13): only the allow-listed Mattermost calls to the service's
channels or the resolver DM pass; everything else is refused before sending and audited."""

import uuid
from datetime import UTC, datetime
from typing import Any

import pytest

from roottrail_connectors.spi import ReadOnlyViolation
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import AuditAction, AuditClassification, TraceStepType
from roottrail_safety.killswitch import KillSwitchGuard, KillSwitchState, service_scope
from roottrail_safety.policy import ChatTarget, ChatWriteGuard, ChatWriteProfile
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import InMemoryTraceWriter

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
SHADOW = "s" * 26
INCIDENT = "i" * 26
DM = "d" * 26
OTHER = "o" * 26
BOT = "b" * 26
RESOLVER = "r" * 26
POST_ID = "p" * 26
CALLBACK = "https://roottrail.example/api/v1/integrations/mattermost/dialogs"
DIALOG = {"trigger_id": "t", "url": CALLBACK, "dialog": {"title": "Grade"}}


def _target(**overrides: Any) -> ChatTarget:
    values: dict[str, Any] = {
        "service_id": uuid.UUID(int=7),
        "shadow_channel": SHADOW,
        "incident_channel": INCIDENT,
        "bot_user_id": BOT,
        "investigation_id": uuid.UUID(int=9),
        "resolver_user_id": RESOLVER,
        "resolver_dm_channel": DM,
    }
    values.update(overrides)
    return ChatTarget(**values)


def _guard(
    profile: ChatWriteProfile = ChatWriteProfile.FULL, active: dict[str, bool] | None = None
) -> tuple[ChatWriteGuard, InMemoryTraceWriter, KillSwitchState]:
    clock = FixedClock(NOW)
    state = KillSwitchState(clock)
    state.apply_snapshot(active or {})
    writer = InMemoryTraceWriter(PipelineRedactor(HmacPseudonymiser(b"c" * 32)), now=clock.now)
    guard = ChatWriteGuard(profile, KillSwitchGuard(state), writer, dialog_callback_urls=[CALLBACK])
    return guard, writer, state


@pytest.mark.parametrize(
    ("method", "path", "body", "channel_id", "classification"),
    [
        ("POST", "/api/v4/posts", {"channel_id": SHADOW, "message": "x"}, None, "WRITE"),
        ("POST", "/api/v4/posts", {"channel_id": INCIDENT, "root_id": POST_ID}, None, "WRITE"),
        ("POST", "/api/v4/posts", {"channel_id": DM, "message": "grade"}, None, "WRITE"),
        ("PUT", f"/api/v4/posts/{POST_ID}/patch", {"message": "y"}, SHADOW, "WRITE"),
        (
            "POST",
            "/api/v4/posts/ephemeral",
            {"user_id": RESOLVER, "post": {"channel_id": SHADOW}},
            None,
            "WRITE",
        ),
        ("POST", "/api/v4/actions/dialogs/open", DIALOG, None, "WRITE"),
        ("POST", "/api/v4/channels/direct", [RESOLVER, BOT], None, "WRITE"),
        ("GET", f"/api/v4/users/{RESOLVER}", None, None, "READ"),
    ],
)
async def test_allowed_calls_are_audited(
    method: str, path: str, body: Any, channel_id: str | None, classification: str
) -> None:
    guard, writer, _ = _guard()
    result = await guard.authorize(method, path, _target(), body=body, channel_id=channel_id)
    assert result is AuditClassification(classification)
    (event,) = writer.audit_events
    assert event.action is AuditAction.EXTERNAL_CALL
    assert event.classification is AuditClassification(classification)
    assert event.approved is (True if classification == "WRITE" else None)


@pytest.mark.parametrize(
    ("method", "path", "body", "channel_id"),
    [
        ("POST", "/api/v4/posts", {"channel_id": OTHER, "message": "x"}, None),
        ("POST", "/api/v4/posts", {"message": "no channel"}, None),
        ("PUT", f"/api/v4/posts/{POST_ID}/patch", {"message": "y"}, OTHER),
        ("PUT", f"/api/v4/posts/{POST_ID}/patch", {"channel_id": OTHER}, SHADOW),
        ("POST", "/api/v4/posts/ephemeral", {"post": {"channel_id": OTHER}}, None),
        # EPHEMERAL needs a well-formed recipient user id.
        ("POST", "/api/v4/posts/ephemeral", {"post": {"channel_id": SHADOW}}, None),
        (
            "POST",
            "/api/v4/posts/ephemeral",
            {"user_id": "short", "post": {"channel_id": SHADOW}},
            None,
        ),
        (
            "POST",
            "/api/v4/posts/ephemeral",
            {"user_id": "R" * 26, "post": {"channel_id": SHADOW}},
            None,
        ),
        (
            "POST",
            "/api/v4/posts/ephemeral",
            {"user_id": ["r" * 26], "post": {"channel_id": SHADOW}},
            None,
        ),
        # DIALOG_OPEN must post back to the configured callback URL.
        ("POST", "/api/v4/actions/dialogs/open", {"trigger_id": "t"}, None),
        (
            "POST",
            "/api/v4/actions/dialogs/open",
            {**DIALOG, "url": "https://evil.example/collect"},
            None,
        ),
        ("POST", "/api/v4/actions/dialogs/open", {**DIALOG, "url": CALLBACK + "/x"}, None),
        ("POST", "/api/v4/actions/dialogs/open", {**DIALOG, "url": 1}, None),
        ("POST", "/api/v4/channels/direct", [OTHER, BOT], None),
        ("POST", "/api/v4/channels/direct", [RESOLVER, OTHER], None),
        ("DELETE", f"/api/v4/posts/{POST_ID}", None, None),
        ("PUT", f"/api/v4/posts/{POST_ID}", {"message": "y"}, SHADOW),
        ("POST", "/api/v4/channels", {"name": "x"}, None),
        ("POST", f"/api/v4/channels/{SHADOW}/members", {"user_id": OTHER}, None),
        ("POST", "/api/v4/users", {"username": "x"}, None),
        ("GET", "/api/v4/users", None, None),
        ("POST", "/api/v4/hooks/incoming", {}, None),
        ("POST", "/api/v4/posts/../channels", {"channel_id": SHADOW}, None),
        ("POST", "/api/v4/posts%2F..", {"channel_id": SHADOW}, None),
    ],
)
async def test_everything_else_is_refused_and_audited(
    method: str, path: str, body: Any, channel_id: str | None
) -> None:
    guard, writer, _ = _guard()
    with pytest.raises(ReadOnlyViolation) as raised:
        await guard.authorize(method, path, _target(), body=body, channel_id=channel_id)
    assert raised.value.operation
    (step,) = writer.steps(uuid.UUID(int=9))
    assert step.type is TraceStepType.POLICY_DECISION
    assert step.content["decision"] == "deny"
    (event,) = writer.audit_events
    assert event.action is AuditAction.EXTERNAL_CALL_BLOCKED
    assert event.classification is AuditClassification.BLOCKED


async def test_dm_requires_known_resolver() -> None:
    guard, _, _ = _guard()
    target = _target(resolver_user_id=None, resolver_dm_channel=None)
    with pytest.raises(ReadOnlyViolation):
        await guard.authorize("POST", "/api/v4/channels/direct", target, body=[BOT, RESOLVER])
    with pytest.raises(ReadOnlyViolation):
        await guard.authorize("POST", "/api/v4/posts", target, body={"channel_id": DM})


@pytest.mark.parametrize("active", [{"GLOBAL": True}, {service_scope(uuid.UUID(int=7)): True}])
async def test_kill_switch_refuses(active: dict[str, bool]) -> None:
    guard, writer, _ = _guard(active=active)
    with pytest.raises(ReadOnlyViolation):
        await guard.authorize("POST", "/api/v4/posts", _target(), body={"channel_id": SHADOW})
    assert writer.audit_events[-1].action is AuditAction.EXTERNAL_CALL_BLOCKED


async def test_unconfirmed_kill_switch_refuses() -> None:
    clock = FixedClock(NOW)
    writer = InMemoryTraceWriter(PipelineRedactor(HmacPseudonymiser(b"c" * 32)), now=clock.now)
    guard = ChatWriteGuard(ChatWriteProfile.FULL, KillSwitchGuard(KillSwitchState(clock)), writer)
    with pytest.raises(ReadOnlyViolation):
        await guard.authorize("POST", "/api/v4/posts", _target(), body={"channel_id": SHADOW})


async def test_dialog_open_refused_without_configured_callback_urls() -> None:
    clock = FixedClock(NOW)
    state = KillSwitchState(clock)
    state.apply_snapshot({})
    writer = InMemoryTraceWriter(PipelineRedactor(HmacPseudonymiser(b"c" * 32)), now=clock.now)
    guard = ChatWriteGuard(ChatWriteProfile.CALLBACK_ONLY, KillSwitchGuard(state), writer)
    with pytest.raises(ReadOnlyViolation):
        await guard.authorize("POST", "/api/v4/actions/dialogs/open", _target(), body=DIALOG)


async def test_callback_only_profile() -> None:
    guard, _, _ = _guard(ChatWriteProfile.CALLBACK_ONLY)
    target = _target()
    await guard.authorize("GET", f"/api/v4/users/{RESOLVER}", target)
    await guard.authorize("POST", "/api/v4/actions/dialogs/open", target, body=DIALOG)
    await guard.authorize(
        "POST",
        "/api/v4/posts/ephemeral",
        target,
        body={"user_id": RESOLVER, "post": {"channel_id": SHADOW}},
    )
    for method, path, body, channel in (
        ("POST", "/api/v4/posts", {"channel_id": SHADOW}, None),
        ("PUT", f"/api/v4/posts/{POST_ID}/patch", {"message": "x"}, SHADOW),
        ("POST", "/api/v4/channels/direct", [BOT, RESOLVER], None),
    ):
        with pytest.raises(ReadOnlyViolation):
            await guard.authorize(method, path, target, body=body, channel_id=channel)
