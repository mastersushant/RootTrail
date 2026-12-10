"""``ChatWriteGuard``: the approved chat-message action type (FR-006, constitution III and VII).

Every Mattermost request goes through ``authorize`` before it is sent. Deny by default:

* the wire allow-list of research R13 (``FULL`` profile, used by the worker's delivery client) or
  exactly ``GET /api/v4/users/{id}``, ``POST /api/v4/actions/dialogs/open`` and
  ``POST /api/v4/posts/ephemeral`` (``CALLBACK_ONLY`` profile, used by ``roottrail-api``'s
  ``MattermostCallbackClient``, plan P18);
* a post, reply, patch or ephemeral post must target the service's configured shadow or incident
  channel, or the direct-message channel with the investigation's resolver; a direct channel may
  only be opened between the bot and that resolver (grade reminders); an ephemeral post must name a
  well-formed recipient ``user_id``; a dialog open must post back (``url``) to one of the
  configured callback URLs (``dialog_callback_urls``, exact match);
* the kill switch must allow activity for the service.

Allowed calls are audited as ``EXTERNAL_CALL`` (``WRITE`` with ``approved=true``; user lookups
``READ``); refusals raise ``ReadOnlyViolation`` before any request exists and are recorded as a
``POLICY_DECISION(deny)`` step and an ``EXTERNAL_CALL_BLOCKED`` audit event.

Callers must authorize the exact request body they send (the same object, serialised once after
``authorize``): the guard only vouches for the ``body`` it was shown.
"""

import asyncio
import logging
import re
import uuid
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

from roottrail_connectors.spi import ReadOnlyViolation
from roottrail_domain.model import AuditClassification, TracePhase, TraceStepType
from roottrail_safety.killswitch import KillSwitchGuard
from roottrail_safety.trace import (
    AuditEvents,
    ExternalCallAudit,
    TraceStepDraft,
    TraceWriter,
)

__all__ = ["ChatOperation", "ChatTarget", "ChatWriteGuard", "ChatWriteProfile"]

_CONNECTOR: Final = "mattermost"
_log = logging.getLogger(__name__)
_ID = r"[a-z0-9]{26}"
_USER_ID: Final = re.compile(rf"^{_ID}$")


class ChatWriteProfile(StrEnum):
    FULL = "FULL"
    CALLBACK_ONLY = "CALLBACK_ONLY"


class ChatOperation(StrEnum):
    POST = "POST /api/v4/posts"
    PATCH = "PUT /api/v4/posts/{id}/patch"
    EPHEMERAL = "POST /api/v4/posts/ephemeral"
    DIALOG_OPEN = "POST /api/v4/actions/dialogs/open"
    DIRECT_CHANNEL = "POST /api/v4/channels/direct"
    USER_LOOKUP = "GET /api/v4/users/{id}"


_WIRE: Final[tuple[tuple[str, re.Pattern[str], ChatOperation], ...]] = (
    ("POST", re.compile(r"^/api/v4/posts$"), ChatOperation.POST),
    ("PUT", re.compile(rf"^/api/v4/posts/{_ID}/patch$"), ChatOperation.PATCH),
    ("POST", re.compile(r"^/api/v4/posts/ephemeral$"), ChatOperation.EPHEMERAL),
    ("POST", re.compile(r"^/api/v4/actions/dialogs/open$"), ChatOperation.DIALOG_OPEN),
    ("POST", re.compile(r"^/api/v4/channels/direct$"), ChatOperation.DIRECT_CHANNEL),
    ("GET", re.compile(rf"^/api/v4/users/{_ID}$"), ChatOperation.USER_LOOKUP),
)

_PROFILES: Final[dict[ChatWriteProfile, frozenset[ChatOperation]]] = {
    ChatWriteProfile.FULL: frozenset(ChatOperation),
    ChatWriteProfile.CALLBACK_ONLY: frozenset(
        {ChatOperation.USER_LOOKUP, ChatOperation.DIALOG_OPEN, ChatOperation.EPHEMERAL}
    ),
}


@dataclass(frozen=True, slots=True)
class ChatTarget:
    """What the call may reach, from the service configuration and the investigation."""

    service_id: uuid.UUID
    shadow_channel: str
    bot_user_id: str
    incident_channel: str | None = None
    investigation_id: uuid.UUID | None = None
    resolver_user_id: str | None = None
    """Mattermost user id of ``Investigation.resolver`` (grade reminders), if known."""
    resolver_dm_channel: str | None = None
    """The direct channel with the resolver, once ``POST /channels/direct`` returned it."""

    @property
    def channels(self) -> frozenset[str]:
        allowed = {self.shadow_channel}
        if self.incident_channel:
            allowed.add(self.incident_channel)
        if self.resolver_dm_channel and self.resolver_user_id:
            allowed.add(self.resolver_dm_channel)
        return frozenset(allowed)


class ChatWriteGuard:
    def __init__(
        self,
        profile: ChatWriteProfile,
        kill_switch: KillSwitchGuard,
        writer: TraceWriter,
        *,
        actor: str = "delivery",
        dialog_callback_urls: Iterable[str] = (),
    ) -> None:
        """``dialog_callback_urls``: the allow-list of interactive-dialog callback URLs (the
        ``url`` of ``POST /api/v4/actions/dialogs/open``); empty refuses every dialog open."""
        self._profile = profile
        self._allowed = _PROFILES[profile]
        self._kill_switch = kill_switch
        self._writer = writer
        self._actor = actor
        self._dialog_urls = frozenset(u for u in dialog_callback_urls if u)

    @property
    def profile(self) -> ChatWriteProfile:
        return self._profile

    async def authorize(
        self,
        method: str,
        path: str,
        target: ChatTarget,
        *,
        body: Mapping[str, Any] | Sequence[Any] | None = None,
        channel_id: str | None = None,
    ) -> AuditClassification:
        """Allow (and audit) or refuse one request. ``channel_id`` is the channel a ``PATCH``
        affects (the stored root post's channel). Returns the audit classification.

        ``body`` must be the exact request body the caller then sends: the checks apply only to
        what the guard was shown."""
        operation = self._match(method, path)
        try:
            if operation is None:
                raise ReadOnlyViolation("mattermost: operation not allow-listed")
            if operation not in self._allowed:
                raise ReadOnlyViolation(f"mattermost: not allowed in the {self._profile} profile")
            if self._kill_switch.is_blocked(target.service_id):
                raise ReadOnlyViolation("mattermost: kill switch blocks the service")
            self._check_target(operation, target, body, channel_id)
            if operation is ChatOperation.DIALOG_OPEN:
                self._check_dialog(body)
        except ReadOnlyViolation as exc:
            await self._record_denial(_operation_label(method, operation), target, exc.message)
            raise ReadOnlyViolation(
                exc.message, operation=_operation_label(method, operation)
            ) from None
        write = operation is not ChatOperation.USER_LOOKUP
        await self._writer.audit(
            AuditEvents.external_call(
                ExternalCallAudit(connector=_CONNECTOR, operation=operation.value),
                write=write,
                approved=True if write else None,
                investigation_id=target.investigation_id,
                actor=self._actor,
            )
        )
        return AuditClassification.WRITE if write else AuditClassification.READ

    @staticmethod
    def _match(method: str, path: str) -> ChatOperation | None:
        clean = path.split("?", 1)[0]
        if ".." in clean or "//" in clean or "%" in clean:
            return None
        for wire_method, pattern, operation in _WIRE:
            if method.upper() == wire_method and pattern.fullmatch(clean):
                return operation
        return None

    @staticmethod
    def _check_target(
        operation: ChatOperation,
        target: ChatTarget,
        body: Mapping[str, Any] | Sequence[Any] | None,
        channel_id: str | None,
    ) -> None:
        def require_channel(candidate: object) -> None:
            if not isinstance(candidate, str) or candidate not in target.channels:
                raise ReadOnlyViolation("mattermost: channel not configured for the service")

        mapping: Mapping[str, Any] = body if isinstance(body, Mapping) else {}
        match operation:
            case ChatOperation.POST:
                require_channel(mapping.get("channel_id"))
            case ChatOperation.PATCH:
                require_channel(channel_id)
                if "channel_id" in mapping:
                    require_channel(mapping.get("channel_id"))
            case ChatOperation.EPHEMERAL:
                user_id = mapping.get("user_id")
                if not isinstance(user_id, str) or not _USER_ID.fullmatch(user_id):
                    raise ReadOnlyViolation("mattermost: ephemeral post needs a valid user_id")
                post = _as_mapping(mapping.get("post"))
                require_channel(post.get("channel_id"))
            case ChatOperation.DIRECT_CHANNEL:
                members = _as_strings(body)
                if target.resolver_user_id is None or sorted(members) != sorted(
                    [target.bot_user_id, target.resolver_user_id]
                ):
                    raise ReadOnlyViolation("mattermost: direct messages only to the resolver")
            case ChatOperation.DIALOG_OPEN | ChatOperation.USER_LOOKUP:
                pass

    def _check_dialog(self, body: Mapping[str, Any] | Sequence[Any] | None) -> None:
        url = body.get("url") if isinstance(body, Mapping) else None
        if not isinstance(url, str) or url not in self._dialog_urls:
            raise ReadOnlyViolation("mattermost: dialog callback URL not configured")

    async def _record_denial(self, operation: str, target: ChatTarget, reason: str) -> None:
        try:
            await self._write_denial(operation, target, reason)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the refusal stands even if tracing fails
            _log.error("could not record a chat-write refusal", extra={"error": type(exc).__name__})

    async def _write_denial(self, operation: str, target: ChatTarget, reason: str) -> None:
        if target.investigation_id is not None:
            await self._writer.step(
                TraceStepDraft(
                    investigation_id=target.investigation_id,
                    phase=TracePhase.DELIVER,
                    type=TraceStepType.POLICY_DECISION,
                    actor="policy",
                    content={"decision": "deny", "operation": operation, "reason": reason},
                )
            )
        await self._writer.audit(
            AuditEvents.external_call_blocked(
                ExternalCallAudit(
                    connector=_CONNECTOR, operation=operation, blocked_reason=reason[:200]
                ),
                investigation_id=target.investigation_id,
                actor=self._actor,
            )
        )


def _as_mapping(value: object) -> Mapping[str, object]:
    if isinstance(value, Mapping):
        items: list[tuple[object, object]] = list(value.items())  # pyright: ignore[reportUnknownArgumentType]
        return {k: v for k, v in items if isinstance(k, str)}
    return {}


def _as_strings(value: object) -> list[str]:
    """The members of a JSON array of strings; anything else yields no members (denied)."""
    if isinstance(value, Sequence) and not isinstance(value, str | bytes):
        items: list[object] = list(value)  # pyright: ignore[reportUnknownArgumentType]
        if all(isinstance(i, str) for i in items):
            return [str(i) for i in items]
    return []


def _operation_label(method: str, operation: ChatOperation | None) -> str:
    return operation.value if operation is not None else f"{method.upper()[:10]} (not allow-listed)"
