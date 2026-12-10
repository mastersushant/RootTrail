"""Server-side sessions of the OIDC BFF in Postgres (`roottrail.web_session`, research R14).

The browser holds only an opaque random id in the session cookie (HttpOnly, Secure, SameSite=Lax,
Path=/; plan P17): `__Host-roottrail_session` outside the local and test profiles (the `__Host-`
prefix makes the browser refuse it unless Secure, Path=/ and without Domain, so a sibling subdomain
cannot plant or overwrite it), plain `roottrail_session` for local development over http; tokens
stay in the session row, shared by all `roottrail-api` replicas. Rows are keyed by the SHA-256 of
the id. A login first creates a `LOGIN_PENDING` row that binds `state`, `nonce` and the PKCE
verifier to the browser through its own login cookie (so starting a login never touches an
existing session cookie); the callback consumes it exactly once and creates the `ACTIVE` session
under a fresh id (session-fixation protection: the id the browser held before authentication never
becomes an authenticated id).
"""

import hashlib
import hmac
import secrets
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from typing import Final, Protocol

from sqlalchemy import delete, insert, select, update
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.config import Profile
from roottrail_app.security.session_table import STATUS_ACTIVE, STATUS_LOGIN_PENDING, web_session


@dataclass(frozen=True, slots=True)
class CookieNames:
    """Names of the BFF cookies (research R14)."""

    session: str
    """The opaque session id (HttpOnly)."""
    csrf: str
    """Readable (not HttpOnly) cookie carrying the CSRF token for the double-submit header."""
    login: str
    """The opaque id of a pending login (HttpOnly), separate so `/auth/login` never replaces or
    deletes the caller's session: a cross-site link to it cannot sign anybody out."""


HOST_COOKIES: Final = CookieNames(
    session="__Host-roottrail_session",
    csrf="__Host-roottrail_csrf",
    login="__Host-roottrail_login",
)
"""Every profile except local and test: `__Host-` cookies are Secure, Path=/ and host-only."""
PLAIN_COOKIES: Final = CookieNames(
    session="roottrail_session", csrf="roottrail_csrf", login="roottrail_login"
)
"""Local and test profiles only (http on localhost)."""


def cookie_names_for(profile: Profile) -> CookieNames:
    return PLAIN_COOKIES if profile.allows_dev_overrides else HOST_COOKIES


_TOKEN_BYTES: Final = 32
_TOUCH_INTERVAL: Final = timedelta(seconds=60)

Clock = Callable[[], datetime]


def utc_now() -> datetime:
    return datetime.now(UTC)


def new_token() -> str:
    """A fresh unguessable token (256 bits, URL-safe)."""
    return secrets.token_urlsafe(_TOKEN_BYTES)


def token_hash(token: str) -> str:
    """Hex SHA-256 of a token; the form in which session ids and CSRF tokens are stored."""
    return hashlib.sha256(token.encode()).hexdigest()


def tokens_match(token: str, expected_hash: str) -> bool:
    """Constant-time check of `token` against a stored hash."""
    return hmac.compare_digest(token_hash(token), expected_hash)


@dataclass(frozen=True, slots=True)
class PendingLogin:
    """A started login: what the callback needs to finish it."""

    state: str
    nonce: str
    pkce_verifier: str
    return_to: str


@dataclass(frozen=True, slots=True)
class Identity:
    """The authenticated user as established from the validated ID token."""

    subject: str
    display_name: str
    groups: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class WebSession:
    """An authenticated session."""

    id_hash: str
    identity: Identity
    csrf_token_hash: str
    id_token: str | None
    created_at: datetime
    last_seen_at: datetime
    expires_at: datetime


@dataclass(frozen=True, slots=True)
class NewSession:
    """The result of a completed login: the raw ids go to the browser once, never to storage."""

    session_id: str
    csrf_token: str
    session: WebSession


@dataclass(frozen=True, slots=True)
class SessionLifetimes:
    login_timeout: timedelta
    idle_timeout: timedelta
    absolute_timeout: timedelta


class SessionStore(Protocol):
    """Storage of pending logins and sessions; implementations must be safe across replicas."""

    async def create_login(self, login: PendingLogin) -> str:
        """Store a pending login and return the new raw session id for the cookie."""
        ...

    async def consume_login(self, session_id: str) -> PendingLogin | None:
        """Delete and return the pending login (single use); None if unknown or expired."""
        ...

    async def create_session(self, identity: Identity, id_token: str | None) -> NewSession:
        """Create an `ACTIVE` session under a fresh id."""
        ...

    async def get_session(self, session_id: str) -> WebSession | None:
        """The live session for `session_id`, refreshing its idle timer; None if unknown/expired."""
        ...

    async def delete_session(self, session_id: str) -> WebSession | None:
        """Delete the session (pending or active); returns it when it was active."""
        ...

    async def purge_expired(self) -> int:
        """Delete expired rows; returns how many."""
        ...


class PostgresSessionStore:
    """`SessionStore` on `roottrail.web_session` (SQLAlchemy Core, async, role `roottrail_app`)."""

    def __init__(
        self, engine: AsyncEngine, lifetimes: SessionLifetimes, clock: Clock = utc_now
    ) -> None:
        self._engine = engine
        self._lifetimes = lifetimes
        self._clock = clock

    async def create_login(self, login: PendingLogin) -> str:
        session_id = new_token()
        now = self._clock()
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(web_session).values(
                    id_hash=token_hash(session_id),
                    status=STATUS_LOGIN_PENDING,
                    created_at=now,
                    last_seen_at=now,
                    expires_at=now + self._lifetimes.login_timeout,
                    oidc_state=login.state,
                    oidc_nonce=login.nonce,
                    pkce_verifier=login.pkce_verifier,
                    return_to=login.return_to,
                )
            )
        return session_id

    async def consume_login(self, session_id: str) -> PendingLogin | None:
        now = self._clock()
        async with self._engine.begin() as conn:
            row = (
                await conn.execute(
                    delete(web_session)
                    .where(
                        web_session.c.id_hash == token_hash(session_id),
                        web_session.c.status == STATUS_LOGIN_PENDING,
                    )
                    .returning(
                        web_session.c.oidc_state,
                        web_session.c.oidc_nonce,
                        web_session.c.pkce_verifier,
                        web_session.c.return_to,
                        web_session.c.expires_at,
                    )
                )
            ).one_or_none()
        if row is None or row.expires_at <= now:
            return None
        return PendingLogin(
            state=row.oidc_state,
            nonce=row.oidc_nonce,
            pkce_verifier=row.pkce_verifier,
            return_to=row.return_to or "/",
        )

    async def create_session(self, identity: Identity, id_token: str | None) -> NewSession:
        session_id = new_token()
        csrf_token = new_token()
        now = self._clock()
        session = WebSession(
            id_hash=token_hash(session_id),
            identity=identity,
            csrf_token_hash=token_hash(csrf_token),
            id_token=id_token,
            created_at=now,
            last_seen_at=now,
            expires_at=now + self._lifetimes.absolute_timeout,
        )
        async with self._engine.begin() as conn:
            await conn.execute(
                insert(web_session).values(
                    id_hash=session.id_hash,
                    status=STATUS_ACTIVE,
                    created_at=now,
                    last_seen_at=now,
                    expires_at=session.expires_at,
                    subject=identity.subject,
                    display_name=identity.display_name,
                    groups=list(identity.groups),
                    csrf_token_hash=session.csrf_token_hash,
                    id_token=id_token,
                )
            )
        return NewSession(session_id=session_id, csrf_token=csrf_token, session=session)

    async def get_session(self, session_id: str) -> WebSession | None:
        now = self._clock()
        id_hash = token_hash(session_id)
        async with self._engine.begin() as conn:
            row = (
                await conn.execute(
                    select(web_session).where(
                        web_session.c.id_hash == id_hash,
                        web_session.c.status == STATUS_ACTIVE,
                    )
                )
            ).one_or_none()
            if row is None:
                return None
            if row.expires_at <= now or now - row.last_seen_at >= self._lifetimes.idle_timeout:
                await conn.execute(delete(web_session).where(web_session.c.id_hash == id_hash))
                return None
            last_seen_at: datetime = row.last_seen_at
            if now - last_seen_at >= _TOUCH_INTERVAL:
                await conn.execute(
                    update(web_session)
                    .where(web_session.c.id_hash == id_hash)
                    .values(last_seen_at=now)
                )
                last_seen_at = now
        groups: Sequence[str] = row.groups
        return WebSession(
            id_hash=id_hash,
            identity=Identity(
                subject=row.subject, display_name=row.display_name or "", groups=tuple(groups)
            ),
            csrf_token_hash=row.csrf_token_hash,
            id_token=row.id_token,
            created_at=row.created_at,
            last_seen_at=last_seen_at,
            expires_at=row.expires_at,
        )

    async def delete_session(self, session_id: str) -> WebSession | None:
        async with self._engine.begin() as conn:
            row = (
                await conn.execute(
                    delete(web_session)
                    .where(web_session.c.id_hash == token_hash(session_id))
                    .returning(web_session)
                )
            ).one_or_none()
        if row is None or row.status != STATUS_ACTIVE:
            return None
        groups: Sequence[str] = row.groups
        return WebSession(
            id_hash=row.id_hash,
            identity=Identity(
                subject=row.subject, display_name=row.display_name or "", groups=tuple(groups)
            ),
            csrf_token_hash=row.csrf_token_hash,
            id_token=row.id_token,
            created_at=row.created_at,
            last_seen_at=row.last_seen_at,
            expires_at=row.expires_at,
        )

    async def purge_expired(self) -> int:
        now = self._clock()
        async with self._engine.begin() as conn:
            result = await conn.execute(
                delete(web_session).where(
                    (web_session.c.expires_at <= now)
                    | (
                        (web_session.c.status == STATUS_ACTIVE)
                        & (web_session.c.last_seen_at <= now - self._lifetimes.idle_timeout)
                    )
                )
            )
        return result.rowcount
