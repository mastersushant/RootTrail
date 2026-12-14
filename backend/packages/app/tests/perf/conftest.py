"""Fixtures of the performance and load tests (T187, T187a).

Both tests get their **own** PostgreSQL Testcontainer (module scope), not the shared session
database: T187 seeds 100k investigations and T187a needs an empty, quiet queue to check claim
order, neither of which may leak into (or be disturbed by) the other tests.
"""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor

import pytest

from roottrail_app.testing.postgres import RoottrailPostgres


@pytest.fixture(scope="module")
def perf_postgres() -> Iterator[RoottrailPostgres]:
    with RoottrailPostgres() as database:
        # Alembic's env.py uses asyncio.run: migrate outside any running event loop.
        with ThreadPoolExecutor(max_workers=1) as executor:
            executor.submit(database.migrate).result()
        # As the chart configures the CNPG cluster (`database.postgresqlParameters.jit`, T187).
        with database.connect() as conn:
            conn.execute("ALTER DATABASE roottrail SET jit = off")
        yield database
