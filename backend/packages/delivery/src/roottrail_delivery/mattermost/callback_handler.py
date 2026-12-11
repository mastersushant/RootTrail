"""The Mattermost button callback flow in ``roottrail-api`` (FR-039, FR-040, plan P18, T114).

``POST /api/v1/integrations/mattermost/actions`` receives two kinds of press:

**Opener** (a button on the channel post; changes nothing): the opener context is verified, the
clicking ``user_id`` is resolved through ``GET /api/v4/users/{id}`` to the SSO identity, which must
see the service and may act on it (``ServiceAccessPolicy``, FR-040). For **Acknowledge**, and for
**Useful**/**Not useful** once a ``GradeRecorder`` is wired (T140), the API then sends an ephemeral
**Confirm** (visible only to that user) whose context is bound to the user and to a fresh nonce,
valid 10 minutes; the nonce is stored only after the ephemeral post was accepted. Grade buttons
open the grade dialog (T140); until then the user is pointed to the web UI.

**Confirm** (state-changing): signature, expiry, bound user and an unused nonce are checked; the
user is resolved and checked again, then the nonce is consumed atomically and the action is
recorded: Acknowledge through the ``AcknowledgementRecorder`` (``MATTERMOST_ACKNOWLEDGE``),
usefulness through the ``GradeRecorder`` (``channel=MATTERMOST``).

A context that fails a check is answered 401 (``SIGNATURE_INVALID``, ``SIGNATURE_EXPIRED``,
``USER_MISMATCH``, also for a ``user_id`` that is not a Mattermost id) or 409 (``NONCE_REUSED``,
also for an unknown nonce), records nothing and writes a ``CALLBACK_REJECTED`` audit event
(metadata only). The endpoint is unauthenticated, so these audit events are bounded (security
review H1): at most one per caller network and reason per minute and at most
``DEFAULT_REJECTION_AUDIT_CAP`` per minute and replica, with one summary event per minute for
the rest (``AuditFloodLimiter``; the router also rate-limits each caller address).

An opener press answers every caller with the same text whatever the outcome (signed in or not,
allowed or not, investigation gone, Mattermost unreachable; security review L2), so the endpoint
cannot be used to learn who has a RootTrail session or access. The opener must come from a post
RootTrail delivered for that investigation (``channel_id`` and ``post_id``), and presses are
rate-limited per investigation and user. Every Mattermost call goes through
``MattermostCallbackClient`` (``CALLBACK_ONLY`` guard); the worker is never involved.
"""

import asyncio
import logging
import re
import uuid
from collections.abc import Mapping, Set
from dataclasses import dataclass, field
from datetime import datetime
from http import HTTPStatus
from typing import Any, Final, Protocol

from roottrail_delivery.mattermost.callback_client import MattermostCallbackClient, MattermostUser
from roottrail_delivery.mattermost.callback_signer import (
    CallbackRejectedError,
    CallbackSigner,
    OpenerContext,
    StateContext,
    new_nonce,
    parse_context,
)
from roottrail_delivery.mattermost.message_layout import ACTION_LABELS
from roottrail_delivery.mattermost.nonce_store import IssuedNonce, NonceStore
from roottrail_delivery.spi import DeliveryError, InteractiveAction
from roottrail_domain.clock import Clock
from roottrail_domain.errors import DomainError
from roottrail_domain.model import (
    AuditAction,
    Caller,
    GradeChannel,
    GradeSubmission,
    HumanActionSource,
    InvestigationSummary,
    ServiceSnapshot,
    Usefulness,
)
from roottrail_domain.ports import (
    AcknowledgementRecorder,
    GradeRecorder,
    InvestigationRepository,
    ServiceAccessPolicy,
    ServiceCatalog,
)
from roottrail_safety.policy import ChatTarget, KeyedRateLimiter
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
    "ACTIONS_ENDPOINT",
    "MSG_OPENER",
    "CallbackResponse",
    "DeliveredPosts",
    "MattermostActionHandler",
    "MattermostIdentityResolver",
]

_log = logging.getLogger(__name__)
ACTIONS_ENDPOINT: Final = "/api/v1/integrations/mattermost/actions"
_ACTOR_MAX: Final = 64
_CONFIRMABLE: Final = frozenset(
    {InteractiveAction.ACKNOWLEDGE, InteractiveAction.USEFUL, InteractiveAction.NOT_USEFUL}
)
_USEFULNESS: Final = {
    InteractiveAction.USEFUL.value: Usefulness.USEFUL,
    InteractiveAction.NOT_USEFUL.value: Usefulness.NOT_USEFUL,
}

UNKNOWN_CALLER: Final = "unknown"
_MATTERMOST_ID: Final = re.compile(r"^[a-z0-9]{26}$")
OPENER_RATE_PER_SECOND: Final = 0.2
OPENER_BURST: Final = 3
"""Opener presses per investigation and Mattermost user: 3 at once, then one every 5 s."""

MSG_OPENER: Final = (
    "If you may act on this RootTrail investigation, a Confirm message visible only to you"
    " follows. If none arrives, sign in to RootTrail once in your browser (company SSO) and"
    " press again, or check that you may act on this service. Nothing was recorded yet."
)
"""The one answer to every opener press (security review L2): outcome-independent."""
MSG_SLOW_DOWN: Final = "Too many presses; wait a few seconds and press again. Nothing was recorded."
MSG_UNAVAILABLE: Final = "RootTrail could not reach Mattermost. Nothing was recorded; press again."
MSG_GONE: Final = "This investigation is no longer available in RootTrail."
MSG_NOT_ALLOWED: Final = (
    "You are not allowed to act on this service's investigations. Nothing was recorded."
)
MSG_SIGN_IN: Final = (
    "RootTrail does not know who you are yet: please sign in to RootTrail once in your browser"
    " (with your company SSO account), then press the button again. Nothing was recorded."
)
"""The Mattermost user matches no unexpired, active RootTrail session (decision 2026-12-11)."""
MSG_USE_WEB_UI: Final = "Grading from Mattermost is not available yet; please use the web UI."
MSG_FAILED: Final = "RootTrail could not record this. Nothing was recorded; press again."


class DeliveredPosts(Protocol):
    """``(channel_id, post_id)`` of the posts RootTrail delivered for an investigation."""

    async def delivered_posts(self, investigation_id: uuid.UUID) -> Set[tuple[str, str]]: ...


class MattermostIdentityResolver(Protocol):
    """Maps a Mattermost user to the RootTrail caller (SSO subject, groups, roles), or ``None``
    when the user cannot be mapped (plan risk 6: matching usernames/emails)."""

    async def caller_for(self, user: MattermostUser) -> Caller | None: ...


@dataclass(frozen=True, slots=True)
class CallbackResponse:
    """The HTTP answer: ``body`` is the Mattermost integration response (``ephemeral_text``,
    ``update``) for 200, ``None`` for the 401/409 rejections."""

    status_code: int
    body: Mapping[str, Any] | None = field(default=None)

    @classmethod
    def ok(cls, ephemeral_text: str | None = None) -> "CallbackResponse":
        return cls(
            HTTPStatus.OK, {} if ephemeral_text is None else {"ephemeral_text": ephemeral_text}
        )


@dataclass(frozen=True, slots=True)
class _Subject:
    investigation: InvestigationSummary
    service: ServiceSnapshot
    target: ChatTarget


class MattermostActionHandler:
    def __init__(
        self,
        *,
        signer: CallbackSigner,
        nonces: NonceStore,
        client: MattermostCallbackClient,
        investigations: InvestigationRepository,
        services: ServiceCatalog,
        access: ServiceAccessPolicy,
        identities: MattermostIdentityResolver,
        acknowledgements: AcknowledgementRecorder,
        writer: TraceWriter,
        clock: Clock,
        bot_user_id: str,
        actions_url: str,
        grades: GradeRecorder | None = None,
        posts: DeliveredPosts | None = None,
        audit_limiter: AuditFloodLimiter | None = None,
        opener_limiter: KeyedRateLimiter | None = None,
    ) -> None:
        self._signer = signer
        self._nonces = nonces
        self._client = client
        self._investigations = investigations
        self._services = services
        self._access = access
        self._identities = identities
        self._acks = acknowledgements
        self._writer = writer
        self._clock = clock
        self._bot_user_id = bot_user_id
        self._actions_url = actions_url
        self._grades = grades
        self._posts = posts
        self._audit_limiter = audit_limiter or AuditFloodLimiter("callback", clock=clock)
        self._opener_limiter = opener_limiter or KeyedRateLimiter(
            rate_per_second=OPENER_RATE_PER_SECOND, burst=OPENER_BURST
        )

    async def handle_action(
        self, payload: Mapping[str, Any], caller_network: str | None = None
    ) -> CallbackResponse:
        """One button press (the JSON body Mattermost posted). ``caller_network`` (the caller's
        /24 or /64, from the router) keys the de-duplication of ``CALLBACK_REJECTED``."""
        network = caller_network or UNKNOWN_CALLER
        raw_user = _string(payload.get("user_id"))
        channel_id = _string(payload.get("channel_id"))
        post_id = _string(payload.get("post_id"))
        try:
            ctx = parse_context(payload.get("context"))
        except CallbackRejectedError as rejected:
            return await self._reject(rejected.reason, network, None, None, None)
        if not _MATTERMOST_ID.fullmatch(raw_user):
            # Never looked up or bound: not a Mattermost user id (security review H1c).
            action = ctx.action.value if isinstance(ctx, OpenerContext) else ctx.action
            return await self._reject(
                CallbackRejectReason.USER_MISMATCH, network, None, action, None
            )
        user_id = raw_user
        now = self._clock.now()
        if isinstance(ctx, OpenerContext):
            return await self._open(ctx, user_id, channel_id, post_id, network, now)
        return await self._confirm(ctx, user_id, network, now)

    # --- opener ------------------------------------------------------------------------------

    async def _open(
        self,
        ctx: OpenerContext,
        user_id: str,
        channel_id: str,
        post_id: str,
        network: str,
        now: datetime,
    ) -> CallbackResponse:
        try:
            self._signer.verify_opener(ctx, now)
        except CallbackRejectedError as rejected:
            authentic = rejected.reason is CallbackRejectReason.SIGNATURE_EXPIRED
            return await self._reject(
                rejected.reason,
                network,
                user_id,
                ctx.action.value,
                ctx.investigation_id if authentic else None,
            )
        if ctx.action not in _CONFIRMABLE or (
            ctx.action is not InteractiveAction.ACKNOWLEDGE and self._grades is None
        ):
            return CallbackResponse.ok(MSG_USE_WEB_UI)  # grade dialog: T140
        if self._opener_limiter.try_acquire((ctx.investigation_id, user_id)) is not None:
            return CallbackResponse.ok(MSG_SLOW_DOWN)
        # From here on every outcome gets the same answer (security review L2).
        subject = await self._subject(ctx.investigation_id)
        if subject is None or not await self._from_delivered_post(subject, channel_id, post_id):
            return CallbackResponse.ok(MSG_OPENER)
        caller = await self._authorised_caller(subject, user_id)
        if isinstance(caller, CallbackResponse):
            return CallbackResponse.ok(MSG_OPENER)
        state = self._signer.issue(
            subject.investigation.id, ctx.action.value, user_id, new_nonce(), now
        )
        body = self._confirm_post(user_id, channel_id, ctx.action, state)
        try:
            await self._client.create_ephemeral_post(subject.target, body)
        except DeliveryError as exc:
            _log.warning("ephemeral confirm not sent", extra={"error": exc.message})
            return CallbackResponse.ok(MSG_OPENER)
        await self._nonces.issue(
            IssuedNonce(
                nonce=state.nonce,
                investigation_id=state.investigation_id,
                action=state.action,
                mattermost_user_id=user_id,
                expires_at=state.expires_at,
            )
        )
        return CallbackResponse.ok(MSG_OPENER)

    async def _from_delivered_post(self, subject: _Subject, channel_id: str, post_id: str) -> bool:
        """The press came from a post RootTrail delivered for this investigation (L2)."""
        if self._posts is None:  # tests without a delivery store
            return channel_id in subject.target.channels
        posts = await self._posts.delivered_posts(subject.investigation.id)
        return (channel_id, post_id) in posts

    def _confirm_post(
        self, user_id: str, channel_id: str, action: InteractiveAction, state: StateContext
    ) -> dict[str, Any]:
        label = ACTION_LABELS[action]
        return {
            "user_id": user_id,
            "post": {
                "channel_id": channel_id,
                "message": f"Confirm **{label}** for this RootTrail investigation?"
                " Only you see this; it expires in 10 minutes.",
                "props": {
                    "attachments": [
                        {
                            "fallback": f"Confirm {label}",
                            "actions": [
                                {
                                    "id": "confirm",
                                    "name": "Confirm",
                                    "type": "button",
                                    "integration": {
                                        "url": self._actions_url,
                                        "context": state.as_payload(),
                                    },
                                }
                            ],
                        }
                    ]
                },
            },
        }

    # --- confirm (state-changing) ------------------------------------------------------------

    async def _confirm(
        self, ctx: StateContext, user_id: str, network: str, now: datetime
    ) -> CallbackResponse:
        try:
            self._signer.verify_state(ctx, now)
        except CallbackRejectedError as rejected:
            authentic = rejected.reason is CallbackRejectReason.SIGNATURE_EXPIRED
            return await self._reject(
                rejected.reason,
                network,
                user_id,
                ctx.action,
                ctx.investigation_id if authentic else None,
            )
        if user_id != ctx.mattermost_user_id:
            return await self._reject(
                CallbackRejectReason.USER_MISMATCH,
                network,
                user_id,
                ctx.action,
                ctx.investigation_id,
            )
        if not await self._nonces.usable(ctx.nonce, now):
            return await self._reject(
                CallbackRejectReason.NONCE_REUSED,
                network,
                user_id,
                ctx.action,
                ctx.investigation_id,
            )
        recordable = ctx.action == InteractiveAction.ACKNOWLEDGE.value or (
            ctx.action in _USEFULNESS and self._grades is not None
        )
        if not recordable:
            return CallbackResponse.ok(MSG_USE_WEB_UI)  # dialog submissions: T140
        subject = await self._subject(ctx.investigation_id)
        if subject is None:
            return CallbackResponse.ok(MSG_GONE)
        caller = await self._authorised_caller(subject, user_id)
        if isinstance(caller, CallbackResponse):
            return caller
        issued = IssuedNonce(
            nonce=ctx.nonce,
            investigation_id=ctx.investigation_id,
            action=ctx.action,
            mattermost_user_id=ctx.mattermost_user_id,
            expires_at=ctx.expires_at,
        )
        if not await self._nonces.consume(issued, user_id, now):
            return await self._reject(
                CallbackRejectReason.NONCE_REUSED,
                network,
                user_id,
                ctx.action,
                ctx.investigation_id,
            )
        return await self._record(ctx, caller, now)

    async def _record(self, ctx: StateContext, caller: Caller, now: datetime) -> CallbackResponse:
        try:
            if ctx.action == InteractiveAction.ACKNOWLEDGE.value:
                await self._acks.record(
                    ctx.investigation_id,
                    HumanActionSource.MATTERMOST_ACKNOWLEDGE,
                    caller.subject,
                    now,
                )
                return CallbackResponse.ok("Acknowledged. Thank you.")
            if self._grades is None:  # pragma: no cover - checked before the nonce was consumed
                return CallbackResponse.ok(MSG_USE_WEB_UI)
            usefulness = _USEFULNESS[ctx.action]
            await self._grades.record(
                GradeSubmission(
                    investigation_id=ctx.investigation_id,
                    channel=GradeChannel.MATTERMOST,
                    usefulness=usefulness,
                ),
                caller,
            )
            return CallbackResponse.ok("Thank you, your rating was recorded.")
        except DomainError as exc:
            _log.warning("callback action not recorded", extra={"error": type(exc).__name__})
            return CallbackResponse.ok(MSG_FAILED)

    # --- shared steps ------------------------------------------------------------------------

    async def _subject(self, investigation_id: uuid.UUID) -> _Subject | None:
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
        return _Subject(investigation, service, target)

    async def _authorised_caller(
        self, subject: _Subject, user_id: str
    ) -> Caller | CallbackResponse:
        """Resolve the clicking user (one Mattermost lookup) and check FR-040."""
        try:
            user = await self._client.lookup_user(subject.target, user_id)
        except DeliveryError as exc:
            _log.warning("mattermost user lookup failed", extra={"error": exc.message})
            return CallbackResponse.ok(MSG_UNAVAILABLE)
        caller = await self._identities.caller_for(user)
        if caller is None:
            return CallbackResponse.ok(MSG_SIGN_IN)
        scope = await self._access.visible_services(caller)
        if not scope.contains(subject.service.id) or not self._access.may_grade(
            caller, subject.service.owning_groups
        ):
            return CallbackResponse.ok(MSG_NOT_ALLOWED)
        return caller

    async def _reject(
        self,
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
            await self._audit_summary(decision.summary)
        if decision.write:
            actor = user_id[:_ACTOR_MAX] if user_id else UNKNOWN_CALLER
            draft = AuditEvents.callback_rejected(
                actor,
                CallbackRejectedAudit(
                    endpoint=ACTIONS_ENDPOINT, callback_action=action, reason=reason
                ),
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

    async def _audit_summary(self, summary: FloodSummary) -> None:
        await self._audit(
            AuditEvents.rejection_flood_summary(
                AuditAction.CALLBACK_REJECTED,
                RejectionFloodSummaryAudit(
                    endpoint=ACTIONS_ENDPOINT,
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


def _string(value: object) -> str:
    return value if isinstance(value, str) else ""
