"""Shared fixtures of the roottrail-app tests (T026).

One migrated PostgreSQL + pgvector Testcontainer per session, prepared like the CNPG cluster and
migrated to head as `roottrail_migrator` (`roottrail_app.testing.postgres`); tests connect per
role. Started lazily: only tests that use `postgres` (or `app_engine`) need Docker. psycopg async
needs a selector event loop on Windows, so every async test here runs on one.
"""

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator, Mapping
from concurrent.futures import ThreadPoolExecutor

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.testing.postgres import DbRole, RoottrailPostgres


def pytest_asyncio_loop_factories(
    config: pytest.Config, item: pytest.Item
) -> Mapping[str, Callable[[], asyncio.AbstractEventLoop]]:
    """psycopg's async mode needs a selector event loop (not the Windows Proactor loop)."""
    del config, item
    return {"selector": asyncio.SelectorEventLoop}


@pytest.fixture(scope="session")
def postgres() -> Iterator[RoottrailPostgres]:
    with RoottrailPostgres() as database:
        # Alembic's env.py uses asyncio.run, which cannot run inside the event loop of an async
        # test that requested this fixture first: migrate on a separate thread.
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(database.migrate).result()
        yield database


@pytest.fixture
async def app_engine(postgres: RoottrailPostgres) -> AsyncIterator[AsyncEngine]:
    engine = postgres.engine(DbRole.APP)
    try:
        yield engine
    finally:
        await engine.dispose()
