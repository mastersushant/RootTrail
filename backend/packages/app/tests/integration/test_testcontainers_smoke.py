"""T001: testcontainers-python can start the pinned PostgreSQL + pgvector image (needs Docker)."""

import psycopg
import pytest
from testcontainers.community.postgres import PostgresContainer

from roottrail_app.testing.images import TestImages


@pytest.mark.integration
def test_postgres_with_pgvector_starts() -> None:
    with (
        PostgresContainer(TestImages.PGVECTOR, driver=None) as postgres,
        psycopg.connect(postgres.get_connection_url()) as connection,
    ):
        connection.execute("CREATE EXTENSION IF NOT EXISTS vector")
        row = connection.execute("SELECT '[1,2,3]'::vector <-> '[1,2,4]'::vector").fetchone()
    assert row is not None
    assert row[0] == pytest.approx(1.0)
