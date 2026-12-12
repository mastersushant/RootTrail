"""Steps shared by the button callback (``callback_handler``) and the grade dialog submission
(``grade_dialog_handler``) in ``roottrail-api`` (FR-039, FR-040, plan P18).

* ``subject``: the investigation, its service and the ``ChatTarget`` of its channels;
* ``authorised_caller``: one Mattermost user lookup, the SSO mapping and the FR-040 check;
* ``reject``: the 401/409 answer with a bounded ``CALLBACK_REJECTED`` audit event (metadata only,
  security review H1a), keyed by caller network and reason, shared by both endpoints;
* ``remember_resolver``: after an accepted Acknowledge, grade or usefulness rating, the clicking
  Mattermost user id is stored for the investigation's resolver, so the grade reminder can send
  them a direct message (``ResolverChatUsers``).
"""

import asyncio
import logging
import uuid
from collections.abc import Mapping
from dataclasses import dataclass, field
from http import HTTPStatus
from typing import Any, Final, Protocol

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_delivery.mattermost.callback_client import MattermostCallbackClient, MattermostUser
from roottrail_delivery.spi import DeliveryError
from roottrail_domain.clock import Clock
from roottrail_domain.model import AuditAction, Caller, InvestigationSummary, ServiceSnapshot
from roottrail_domain.ports import InvestigationRepository, ServiceAccessPolicy, ServiceCatalog
from roottrail_safety.policy import ChatTarget
from roottrail_safety.trace import (
    AuditEventDraft,
    AuditEvents,
    AuditFloodLimiter,
    CallbackRejectedAudit,
    CallbackRejectReason,
    FloodSummary,
    RejectionFloodSummaryAudit,
    TraceWriter,
)

__all__ = [
    "MSG_NOT_ALLOWED",
    "MSG_SIGN_IN",
    "MSG_UNAVAILABLE",
    "UNKNOWN_CALLER",
    "CallbackResponse",
    "CallbackSupport",
    "MattermostIdentityResolver",
    "ResolverChatUsers",
    "SqlResolverChatUsers",
    "Subject",
]

_log = logging.getLogger(__name__)
_ACTOR_MAX: Final = 64
UNKNOWN_CALLER: Final = "unknown"

MSG_UNAVAILABLE: Final = "RootTrail could not reach Mattermost. Nothing was recorded; press again."
MSG_NOT_ALLOWED: Final = (
    "You are not allowed to act on this service's investigations. Nothing was recorded."
)
MSG_SIGN_IN: Final = (
    "RootTrail does not know who you are yet: please sign in to RootTrail once in your browser"
    " (with your company SSO account), then press the button again. Nothing was recorded."
)
"""The Mattermost user matches no unexpired, active RootTrail session (decision 2026-12-11)."""


class MattermostIdentityResolver(Protocol):
    """Maps a Mattermost user to the RootTrail caller (SSO subject, groups, roles), or ``None``
    when the user cannot be mapped (plan risk 6: matching usernames/emails)."""

    async def caller_for(self, user: MattermostUser) -> Caller | None: ...


class ResolverChatUsers(Protocol):
    """Stores the Mattermost user id of an investigation's resolver (grade reminder DM, FR-029)."""

    async def remember(
        self, investigation_id: uuid.UUID, subject: str, mattermost_user_id: str
    ) -> None:
        """Set ``Investigation.resolver_chat_user_id`` when ``subject`` is the resolver."""
        ...


_REMEMBER: Final = text(
    "UPDATE roottrail.investigation SET resolver_chat_user_id = :user_id "
    "WHERE id = :id AND resolver = :subject "
    "AND resolver_chat_user_id IS DISTINCT FROM :user_id"
)


class SqlResolverChatUsers:
    """``ResolverChatUsers`` over the ``roottrail_app`` engine (revision 0011).

    Only the resolver's own Mattermost id is stored: the clicker's SSO subject must equal
    ``Investigation.resolver`` (set first-wins from the first human action, T115), so a later
    click by somebody else never redirects the reminder."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def remember(
        self, investigation_id: uuid.UUID, subject: str, mattermost_user_id: str
    ) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                _REMEMBER,
                {"id": investigation_id, "subject": subject, "user_id": mattermost_user_id},
            )


@dataclass(frozen=True, slots=True)
class CallbackResponse:
    """The HTTP answer: ``body`` is the Mattermost integration response (``ephemeral_text``,
    ``update``; for a dialog ``error``/``errors``) for 200, ``None`` for the 401/409
    rejections."""

    status_code: int
    body: Mapping[str, Any] | None = field(default=None)

    @classmethod
    def ok(cls, ephemeral_text: str | None = None) -> "CallbackResponse":
        return cls(
            HTTPStatus.OK, {} if ephemeral_text is None else {"ephemeral_text": ephemeral_text}
        )


@dataclass(frozen=True, slots=True)
class Subject:
    investigation: InvestigationSummary
    service: ServiceSnapshot
    target: ChatTarget


class CallbackSupport:
    def __init__(
        self,
        *,
        client: MattermostCallbackClient,
        investigations: InvestigationRepository,
        services: ServiceCatalog,
        access: ServiceAccessPolicy,
        identities: MattermostIdentityResolver,
        writer: TraceWriter,
        clock: Clock,
        bot_user_id: str,
        audit_limiter: AuditFloodLimiter | None = None,
        resolver_chat_users: ResolverChatUsers | None = None,
    ) -> None:
        self.client = client
        self._investigations = investigations
        self._services = services
        self._access = access
        self._identities = identities
        self._writer = writer
        self._bot_user_id = bot_user_id
        self._audit_limiter = audit_limiter or AuditFloodLimiter("callback", clock=clock)
        self._resolver_chat_users = resolver_chat_users

    async def subject(self, investigation_id: uuid.UUID) -> Subject | None:
        investigation = await self._investigations.get(investigation_id)
        if investigation is None:
            return None
        service = await self._services.get(investigation.service_id)
        if service is None:
            return None
        target = ChatTarget(
            service_id=service.id,
            shadow_channel=service.shadow_channel_ref,
            bot_user_id=self._bot_user_id,
            incident_channel=service.incident_channel_ref,
            investigation_id=investigation.id,
        )
        return Subject(investigation, service, target)

    async def authorised_caller(self, subject: Subject, user_id: str) -> Caller | str:
        """Resolve the clicking user (one Mattermost lookup) and check FR-040; a refusal is the
        message to show (``MSG_UNAVAILABLE``, ``MSG_SIGN_IN``, ``MSG_NOT_ALLOWED``)."""
        try:
            user = await self.client.lookup_user(subject.target, user_id)
        except DeliveryError as exc:
            _log.warning("mattermost user lookup failed", extra={"error": exc.message})
            return MSG_UNAVAILABLE
        caller = await self._identities.caller_for(user)
        if caller is None:
            return MSG_SIGN_IN
        scope = await self._access.visible_services(caller)
        if not scope.contains(subject.service.id) or not self._access.may_grade(
            caller, subject.service.owning_groups
        ):
            return MSG_NOT_ALLOWED
        return caller

    async def remember_resolver(
        self, investigation_id: uuid.UUID, caller: Caller, mattermost_user_id: str
    ) -> None:
        """Best effort: the action is recorded either way."""
        if self._resolver_chat_users is None:
            return
        try:
            await self._resolver_chat_users.remember(
                investigation_id, caller.subject, mattermost_user_id
            )
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the reminder falls back to the thread reply
            _log.warning("resolver chat user not stored", extra={"error": type(exc).__name__})

    async def reject(
        self,
        endpoint: str,
        reason: CallbackRejectReason,
        network: str,
        user_id: str | None,
        action: str | None,
        investigation_id: uuid.UUID | None,
    ) -> CallbackResponse:
        """401/409, audited within the flood bounds (security review H1a)."""
        key = (network, reason)
        decision = self._audit_limiter.admit(key)
        if decision.summary is not None:
            await self._audit_summary(endpoint, decision.summary)
        if decision.write:
            actor = user_id[:_ACTOR_MAX] if user_id else UNKNOWN_CALLER
            draft = AuditEvents.callback_rejected(
                actor,
                CallbackRejectedAudit(endpoint=endpoint, callback_action=action, reason=reason),
                investigation_id,
            )
            if not await self._audit(draft):
                self._audit_limiter.forget(key)
        status = (
            HTTPStatus.CONFLICT
            if reason is CallbackRejectReason.NONCE_REUSED
            else HTTPStatus.UNAUTHORIZED
        )
        return CallbackResponse(status)

    async def _audit_summary(self, endpoint: str, summary: FloodSummary) -> None:
        await self._audit(
            AuditEvents.rejection_flood_summary(
                AuditAction.CALLBACK_REJECTED,
                RejectionFloodSummaryAudit(
                    endpoint=endpoint,
                    window_start=summary.window_start,
                    suppressed=summary.suppressed,
                ),
            )
        )

    async def _audit(self, draft: AuditEventDraft) -> bool:
        try:
            await self._writer.audit(draft)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - the rejection stands even if auditing fails
            _log.error("could not audit a rejected callback", extra={"error": type(exc).__name__})
            return False
        return True
