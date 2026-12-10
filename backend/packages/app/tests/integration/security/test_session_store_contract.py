"""T049: `SessionStore` contract, run against Postgres (`roottrail.web_session`) and in memory.

Pending logins are single use and expire; sessions get fresh ids, expire on idle and absolute
timeouts, and are stored only as hashes (Postgres) so a table read yields no usable session id.
"""

from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.security.sessions import (
    Identity,
    PendingLogin,
    PostgresSessionStore,
    SessionLifetimes,
    SessionStore,
    token_hash,
)
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore

LIFETIMES = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)
ALICE = Identity(subject="alice", display_name="Alice", groups=("ops", "team-a"))
ID_TOKEN = "header.payload.signature"  # noqa: S105 - opaque placeholder, not a credential
LOGIN = PendingLogin(state="state-1", nonce="nonce-1", pkce_verifier="v" * 43, return_to="/x")


class Clock:
    def __init__(self) -> None:
        self.now = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)

    def __call__(self) -> datetime:
        return self.now


@pytest.fixture
def clock() -> Clock:
    return Clock()


@pytest.fixture(params=["memory", pytest.param("postgres", marks=pytest.mark.integration)])
async def store(request: pytest.FixtureRequest, clock: Clock) -> AsyncIterator[SessionStore]:
    if request.param == "memory":
        yield InMemorySessionStore(LIFETIMES, clock)
        return
    database: RoottrailPostgres = request.getfixturevalue("postgres")
    engine = database.engine(DbRole.APP)
    try:
        async with engine.begin() as conn:
            await conn.execute(text("DELETE FROM roottrail.web_session"))
        yield PostgresSessionStore(engine, LIFETIMES, clock)
    finally:
        await engine.dispose()


async def test_pending_login_is_single_use(store: SessionStore) -> None:
    login_id = await store.create_login(LOGIN)
    assert await store.consume_login(login_id) == LOGIN
    assert await store.consume_login(login_id) is None


async def test_pending_login_expires(store: SessionStore, clock: Clock) -> None:
    login_id = await store.create_login(LOGIN)
    clock.now += LIFETIMES.login_timeout
    assert await store.consume_login(login_id) is None


async def test_pending_login_is_not_a_session(store: SessionStore) -> None:
    login_id = await store.create_login(LOGIN)
    assert await store.get_session(login_id) is None


async def test_session_round_trip(store: SessionStore) -> None:
    created = await store.create_session(ALICE, id_token=ID_TOKEN)
    session = await store.get_session(created.session_id)
    assert session is not None
    assert session.identity == ALICE
    assert session.id_token == ID_TOKEN
    assert session.csrf_token_hash == token_hash(created.csrf_token)
    assert created.session_id != created.csrf_token


async def test_session_ids_are_fresh(store: SessionStore) -> None:
    first = await store.create_session(ALICE, None)
    second = await store.create_session(ALICE, None)
    assert first.session_id != second.session_id


async def test_idle_timeout(store: SessionStore, clock: Clock) -> None:
    created = await store.create_session(ALICE, None)
    clock.now += timedelta(minutes=20)
    assert await store.get_session(created.session_id) is not None  # touches last_seen_at
    clock.now += timedelta(minutes=20)
    assert await store.get_session(created.session_id) is not None
    clock.now += LIFETIMES.idle_timeout
    assert await store.get_session(created.session_id) is None


async def test_absolute_timeout(store: SessionStore, clock: Clock) -> None:
    created = await store.create_session(ALICE, None)
    for _ in range(17):  # active every 29 minutes for more than 8 hours
        clock.now += timedelta(minutes=29)
        if await store.get_session(created.session_id) is None:
            break
    else:
        pytest.fail("session outlived the absolute timeout")
    assert clock.now - created.session.created_at >= LIFETIMES.absolute_timeout


async def test_delete_session(store: SessionStore) -> None:
    created = await store.create_session(ALICE, ID_TOKEN)
    deleted = await store.delete_session(created.session_id)
    assert deleted is not None
    assert deleted.id_token == ID_TOKEN
    assert await store.get_session(created.session_id) is None
    assert await store.delete_session(created.session_id) is None


async def test_purge_expired(store: SessionStore, clock: Clock) -> None:
    await store.create_login(LOGIN)
    live = await store.create_session(ALICE, None)
    clock.now += timedelta(minutes=11)
    assert await store.purge_expired() == 1
    assert await store.get_session(live.session_id) is not None


@pytest.mark.integration
async def test_postgres_stores_only_hashes(app_engine: AsyncEngine) -> None:
    store = PostgresSessionStore(app_engine, LIFETIMES)
    created = await store.create_session(ALICE, None)
    login_id = await store.create_login(LOGIN)
    async with app_engine.connect() as conn:
        dump = " ".join(
            str(row)
            for row in (await conn.execute(text("SELECT * FROM roottrail.web_session"))).all()
        )
    assert created.session_id not in dump
    assert created.csrf_token not in dump
    assert login_id not in dump
    assert token_hash(created.session_id) in dump
