"""Composition root of the Mattermost callback path in `roottrail-api` (plan P18, T114).

Builds `MattermostActionHandler` with:

- `MattermostCallbackClient` (bot token from `roottrail.mattermost.token-file`) behind a
  `ChatWriteGuard` in the `CALLBACK_ONLY` profile, auditing through a session `TraceWriter`;
- the kill-switch state the guard consults, kept current by a `KillSwitchListener` that
  `CallbackRuntime.start` runs (fail closed until its first read);
- `CallbackSigner` with the current and, during a rotation, the previous callback HMAC key;
- `SqlNonceStore`, the SQL investigation repository, the service catalog, the API's
  `ServiceAccessPolicy`, the `AcknowledgementService`, `SessionIdentityResolver` and
  `SqlDeliveredPosts` (openers must come from a post RootTrail delivered, security review L2);
- with a `GradeRecorder` (the API's `GradeService`): the Useful/Not useful Confirm and the grade
  dialog (T140), posting back to `/api/v1/integrations/mattermost/dialogs` (the first of
  `roottrail.mattermost.dialog-callback-urls`, else derived from `actions-url`; the guard's dialog
  allow-list is that configured list, else exactly the derived URL), and `SqlResolverChatUsers`
  (the resolver's Mattermost id for the grade reminder DM, revision 0011).

`roottrail-api` imports this module lazily, only when `roottrail.mattermost.base-url` is set, so
an API without Mattermost settings loads no Mattermost client (plan P15, P18).
"""

import asyncio
import contextlib
import uuid
from collections.abc import Set
from dataclasses import dataclass, field
from typing import Final

import httpx
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, async_sessionmaker

from roottrail_app.config import Settings
from roottrail_app.db.urls import libpq_conninfo
from roottrail_app.persistence.repositories import SqlInvestigationRepository
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.session_table import STATUS_ACTIVE, web_session
from roottrail_delivery.mattermost.callback_client import MattermostCallbackClient, MattermostUser
from roottrail_delivery.mattermost.callback_handler import (
    ACTIONS_ENDPOINT,
    MattermostActionHandler,
    MattermostIdentityResolver,
)
from roottrail_delivery.mattermost.callback_signer import CallbackSigner
from roottrail_delivery.mattermost.callback_support import SqlResolverChatUsers
from roottrail_delivery.mattermost.grade_dialog_handler import DIALOGS_ENDPOINT
from roottrail_delivery.mattermost.mattermost_client import read_bot_token
from roottrail_delivery.mattermost.nonce_store import SqlNonceStore
from roottrail_domain.clock import Clock, SystemClock
from roottrail_domain.model import Caller
from roottrail_domain.ports import (
    AcknowledgementRecorder,
    GradeRecorder,
    ServiceAccessPolicy,
    ServiceCatalog,
)
from roottrail_investigation.ack import AcknowledgementService
from roottrail_safety.killswitch import KillSwitchGuard, KillSwitchListener, KillSwitchState
from roottrail_safety.policy import ChatWriteGuard, ChatWriteProfile
from roottrail_safety.redaction import Redactor
from roottrail_safety.trace import AuditEventStore, SessionTraceWriter, TraceStepStore

__all__ = [
    "CallbackRuntime",
    "SessionIdentityResolver",
    "SqlDeliveredPosts",
    "build_callback_runtime",
    "callbacks_configured",
    "dialog_urls",
]

_ACTOR: Final = "mattermost-callback"


class SessionIdentityResolver:
    """Maps a Mattermost user to the SSO identity of a live RootTrail session (decision
    2026-12-11).

    The SSO subject is matched against the Mattermost user's `auth_data` (the identity
    provider's id) only when Mattermost signed the user in through `auth_service`
    (`roottrail.mattermost.identity.auth-service`, default `openid`: the same IdP as RootTrail),
    so a local or differently federated account cannot claim an SSO subject (security review
    M3). Username and email are matched only with `allow_fallback`
    (`roottrail.mattermost.identity.allow-username-email-fallback`, local profile only; plan
    risk 6). The groups are those of the newest unexpired `ACTIVE` session of that subject,
    i.e. the group claim captured at login, with the same lag as the web UI (research R14). A
    user without such a session is not mapped (`None`).
    """

    def __init__(
        self,
        engine: AsyncEngine,
        role_mapper: RoleMapper,
        clock: Clock,
        *,
        auth_service: str = "openid",
        allow_fallback: bool = False,
    ) -> None:
        self._engine = engine
        self._roles = role_mapper
        self._clock = clock
        self._auth_service = auth_service
        self._allow_fallback = allow_fallback

    def candidates(self, user: MattermostUser) -> list[str]:
        """The session subjects this user may match, in order of preference."""
        out: list[str] = []
        if user.auth_data and user.auth_service == self._auth_service:
            out.append(user.auth_data)
        if self._allow_fallback:
            out.extend(c for c in (user.username, user.email) if c)
        return out

    async def caller_for(self, user: MattermostUser) -> Caller | None:
        candidates = self.candidates(user)
        if not candidates:
            return None
        query = (
            select(web_session.c.subject, web_session.c.groups)
            .where(web_session.c.status == STATUS_ACTIVE)
            .where(web_session.c.subject.in_(candidates))
            .where(web_session.c.expires_at > self._clock.now())
            .order_by(web_session.c.last_seen_at.desc())
        )
        async with self._engine.connect() as conn:
            rows = (await conn.execute(query)).all()
        by_subject: dict[str, tuple[str, ...]] = {}
        for subject, groups in rows:
            by_subject.setdefault(str(subject), tuple(str(g) for g in groups or ()))
        for candidate in candidates:  # auth_data first, then username, then email
            if candidate in by_subject:
                groups = by_subject[candidate]
                return Caller(
                    subject=candidate,
                    groups=frozenset(groups),
                    roles=frozenset(self._roles.roles(groups)),
                )
        return None


_DELIVERED_POSTS = text(
    "SELECT channel_ref, external_post_id FROM roottrail.delivery_attempt "
    "WHERE investigation_id = :investigation_id AND status = 'DELIVERED' "
    "AND external_post_id IS NOT NULL"
)


class SqlDeliveredPosts:
    """`DeliveredPosts` from `delivery_attempt` (the posts the worker delivered)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def delivered_posts(self, investigation_id: uuid.UUID) -> Set[tuple[str, str]]:
        async with self._engine.connect() as conn:
            rows = (
                await conn.execute(_DELIVERED_POSTS, {"investigation_id": investigation_id})
            ).all()
        return frozenset((str(row[0]), str(row[1])) for row in rows)


@dataclass(slots=True)
class CallbackRuntime:
    """What the API holds for Mattermost callbacks; `start` runs the kill-switch listener."""

    handler: MattermostActionHandler
    client: MattermostCallbackClient
    kill_switch_listener: KillSwitchListener | None = None
    _task: asyncio.Task[None] | None = field(default=None)

    def start(self) -> None:
        if self.kill_switch_listener is not None and self._task is None:
            self._task = asyncio.create_task(
                self.kill_switch_listener.run(), name="callback-kill-switch-listener"
            )

    async def aclose(self) -> None:
        if self._task is not None:
            self._task.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await self._task
            self._task = None
        await self.client.aclose()


def dialog_urls(settings: Settings) -> tuple[str, tuple[str, ...]]:
    """The grade dialog's callback URL and the guard's dialog allow-list."""
    mm = settings.mattermost
    if mm.dialog_callback_urls:
        return mm.dialog_callback_urls[0], mm.dialog_callback_urls
    actions = mm.actions_url or str(settings.ui.base_url).rstrip("/") + ACTIONS_ENDPOINT
    if actions.endswith(ACTIONS_ENDPOINT):
        derived = actions[: -len(ACTIONS_ENDPOINT)] + DIALOGS_ENDPOINT
    else:
        derived = str(settings.ui.base_url).rstrip("/") + DIALOGS_ENDPOINT
    return derived, (derived,)


def callbacks_configured(settings: Settings) -> bool:
    """Whether the API should answer Mattermost callbacks (`roottrail.mattermost.base-url` and
    `bot-user-id` set)."""
    mm = settings.mattermost
    return mm.base_url is not None and mm.bot_user_id is not None


def build_callback_runtime(
    settings: Settings,
    engine: AsyncEngine,
    redactor: Redactor,
    *,
    services: ServiceCatalog,
    access: ServiceAccessPolicy,
    role_mapper: RoleMapper,
    clock: Clock | None = None,
    kill_switch: KillSwitchGuard | None = None,
    identities: MattermostIdentityResolver | None = None,
    acknowledgements: AcknowledgementRecorder | None = None,
    grades: GradeRecorder | None = None,
    mattermost_transport: httpx.AsyncBaseTransport | None = None,
) -> CallbackRuntime:
    """Build the callback path. `kill_switch` is the API's shared guard if it has one; otherwise
    a state + listener of its own is built (and run by `CallbackRuntime.start`). The other
    overrides are for tests."""
    mm = settings.mattermost
    if mm.base_url is None or mm.bot_user_id is None:
        msg = "roottrail.mattermost.base-url and bot-user-id are required for callbacks"
        raise ValueError(msg)
    clock = clock or SystemClock()
    sessions = async_sessionmaker(engine, expire_on_commit=False)
    writer = SessionTraceWriter(sessions, TraceStepStore(redactor), AuditEventStore(redactor))
    listener: KillSwitchListener | None = None
    if kill_switch is None:
        state = KillSwitchState(clock, settings.kill_switch)
        kill_switch = KillSwitchGuard(state)
        listener = KillSwitchListener.from_conninfo(
            state,
            libpq_conninfo(settings.db.require_url()),
            poll_interval_s=settings.kill_switch.poll_interval.total_seconds(),
        )
    dialogs_url, allowed_dialog_urls = dialog_urls(settings)
    guard = ChatWriteGuard(
        ChatWriteProfile.CALLBACK_ONLY,
        kill_switch,
        writer,
        actor=_ACTOR,
        dialog_callback_urls=allowed_dialog_urls,
    )
    client = MattermostCallbackClient(
        mm.base_url, read_bot_token(mm.token_file), guard, transport=mattermost_transport
    )
    previous = mm.load_callback_hmac_previous_key()
    signer = CallbackSigner(
        mm.load_callback_hmac_key().get_secret_value(),
        previous.get_secret_value() if previous is not None else None,
        previous_not_after=mm.callback_hmac_previous_key_not_after,
    )
    handler = MattermostActionHandler(
        signer=signer,
        nonces=SqlNonceStore(engine),
        client=client,
        investigations=SqlInvestigationRepository(engine),
        services=services,
        access=access,
        identities=identities
        or SessionIdentityResolver(
            engine,
            role_mapper,
            clock,
            auth_service=mm.identity.auth_service,
            allow_fallback=mm.identity.allow_username_email_fallback,
        ),
        acknowledgements=acknowledgements or AcknowledgementService(engine),
        writer=writer,
        clock=clock,
        bot_user_id=mm.bot_user_id,
        actions_url=mm.actions_url or str(settings.ui.base_url).rstrip("/") + ACTIONS_ENDPOINT,
        grades=grades,
        posts=SqlDeliveredPosts(engine),
        resolver_chat_users=SqlResolverChatUsers(engine),
        dialogs_url=dialogs_url,
        investigation_url_template=settings.ui.investigation_url_template,
    )
    return CallbackRuntime(handler=handler, client=client, kill_switch_listener=listener)
