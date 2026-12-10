"""In-memory `SessionStore` for unit tests (same semantics as `PostgresSessionStore`).

The store contract test (`tests/security/test_session_store_contract.py`) runs the same cases
against this store and against Postgres, so the two cannot drift apart.
"""

from dataclasses import dataclass, replace
from datetime import datetime, timedelta

from roottrail_app.security.sessions import (
    Clock,
    Identity,
    NewSession,
    PendingLogin,
    SessionLifetimes,
    WebSession,
    new_token,
    token_hash,
    utc_now,
)

_TOUCH_INTERVAL = timedelta(seconds=60)


@dataclass(frozen=True, slots=True)
class _Pending:
    login: PendingLogin
    expires_at: datetime


class InMemorySessionStore:
    def __init__(self, lifetimes: SessionLifetimes, clock: Clock = utc_now) -> None:
        self._lifetimes = lifetimes
        self._clock = clock
        self.pending: dict[str, _Pending] = {}
        self.sessions: dict[str, WebSession] = {}

    async def create_login(self, login: PendingLogin) -> str:
        session_id = new_token()
        self.pending[token_hash(session_id)] = _Pending(
            login=login, expires_at=self._clock() + self._lifetimes.login_timeout
        )
        return session_id

    async def consume_login(self, session_id: str) -> PendingLogin | None:
        entry = self.pending.pop(token_hash(session_id), None)
        if entry is None or entry.expires_at <= self._clock():
            return None
        return entry.login

    async def create_session(self, identity: Identity, id_token: str | None) -> NewSession:
        session_id, csrf_token = new_token(), new_token()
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
        self.sessions[session.id_hash] = session
        return NewSession(session_id=session_id, csrf_token=csrf_token, session=session)

    async def get_session(self, session_id: str) -> WebSession | None:
        id_hash = token_hash(session_id)
        session = self.sessions.get(id_hash)
        if session is None:
            return None
        now = self._clock()
        if session.expires_at <= now or now - session.last_seen_at >= self._lifetimes.idle_timeout:
            del self.sessions[id_hash]
            return None
        if now - session.last_seen_at >= _TOUCH_INTERVAL:
            session = replace(session, last_seen_at=now)
            self.sessions[id_hash] = session
        return session

    async def delete_session(self, session_id: str) -> WebSession | None:
        id_hash = token_hash(session_id)
        self.pending.pop(id_hash, None)
        return self.sessions.pop(id_hash, None)

    async def purge_expired(self) -> int:
        now = self._clock()
        expired_pending = [k for k, v in self.pending.items() if v.expires_at <= now]
        expired = [
            k
            for k, s in self.sessions.items()
            if s.expires_at <= now or s.last_seen_at <= now - self._lifetimes.idle_timeout
        ]
        for key in expired_pending:
            del self.pending[key]
        for key in expired:
            del self.sessions[key]
        return len(expired_pending) + len(expired)
