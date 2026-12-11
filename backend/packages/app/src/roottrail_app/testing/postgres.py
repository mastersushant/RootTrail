"""Testcontainers support for PostgreSQL + pgvector with the RootTrail roles (T026).

`RoottrailPostgres` starts the pinned `TestImages.PGVECTOR` image (the same as the local stack) on a
random host port, prepares it the way the CloudNativePG bootstrap does (roles `roottrail_migrator`,
`roottrail_app`, `roottrail_retention`, `roottrail_auditor`; the `vector` extension in the
`roottrail` database and in `template1`; no CREATE on `public`), migrates with Alembic as the
migrator and hands out URLs and async engines per role. Never used against the local stack DB.

Excluded from the wheel (hatch `exclude`): test and eval use only.
"""

import asyncio
import sys
from collections.abc import Generator
from contextlib import contextmanager
from dataclasses import dataclass
from enum import StrEnum
from types import TracebackType
from typing import Final, Self

import psycopg
from psycopg import sql
from psycopg.conninfo import make_conninfo
from sqlalchemy.engine import URL
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine
from testcontainers.community.postgres import PostgresContainer

from roottrail_app.jobs.migrate import upgrade
from roottrail_app.testing.images import TestImages

DATABASE: Final = "roottrail"
SUPERUSER: Final = "postgres"
_SUPERUSER_PASSWORD: Final = "test-only-superuser"  # noqa: S105 - throwaway test container


class DbRole(StrEnum):
    """The database roles RootTrail uses (plan P1, P16; research R9, R16, R26)."""

    MIGRATOR = "roottrail_migrator"
    APP = "roottrail_app"
    RETENTION = "roottrail_retention"
    AUDITOR = "roottrail_auditor"

    @property
    def password(self) -> str:
        return f"test-only-{self.value}"


@dataclass(frozen=True, slots=True)
class Endpoint:
    host: str
    port: int


def selector_event_loop_factory() -> type[asyncio.AbstractEventLoop] | None:
    """Loop factory for psycopg async on Windows (it cannot use the Proactor loop)."""
    return asyncio.SelectorEventLoop if sys.platform == "win32" else None


class RoottrailPostgres:
    """A throwaway PostgreSQL + pgvector container prepared like the CNPG cluster."""

    def __init__(self, image: str = TestImages.PGVECTOR) -> None:
        self._container = PostgresContainer(
            image,
            username=SUPERUSER,
            password=_SUPERUSER_PASSWORD,
            dbname=DATABASE,
            driver=None,
        )
        self._endpoint: Endpoint | None = None

    def start(self) -> Self:
        self._container.start()
        self._endpoint = Endpoint(
            host=self._container.get_container_host_ip(),
            port=int(self._container.get_exposed_port(5432)),
        )
        self._bootstrap()
        return self

    def stop(self) -> None:
        self._container.stop()
        self._endpoint = None

    def pause(self) -> None:
        """Freeze the container (`docker pause`): open connections hang, nothing fails fast, as in
        a network partition (kill-switch fail-closed tests, FR-038)."""
        self._container.get_wrapped_container().pause()

    def unpause(self) -> None:
        self._container.get_wrapped_container().unpause()

    def __enter__(self) -> Self:
        return self.start()

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        tb: TracebackType | None,
    ) -> None:
        self.stop()

    @property
    def endpoint(self) -> Endpoint:
        if self._endpoint is None:
            msg = "the container is not running"
            raise RuntimeError(msg)
        return self._endpoint

    def url(self, role: DbRole, *, database: str = DATABASE) -> str:
        """SQLAlchemy URL (psycopg 3 driver) for `role`."""
        return self._url(role.value, role.password, database)

    def superuser_url(self, *, database: str = DATABASE) -> str:
        return self._url(SUPERUSER, _SUPERUSER_PASSWORD, database)

    def _url(self, user: str, password: str, database: str) -> str:
        return URL.create(
            "postgresql+psycopg",
            username=user,
            password=password,
            host=self.endpoint.host,
            port=self.endpoint.port,
            database=database,
        ).render_as_string(hide_password=False)

    def conninfo(self, role: DbRole | None = None, *, database: str = DATABASE) -> str:
        """libpq connection string for plain psycopg; `None` = the superuser."""
        user, password = (
            (SUPERUSER, _SUPERUSER_PASSWORD) if role is None else (role.value, role.password)
        )
        return make_conninfo(
            host=self.endpoint.host,
            port=self.endpoint.port,
            dbname=database,
            user=user,
            password=password,
        )

    @contextmanager
    def connect(self, role: DbRole | None = None) -> Generator[psycopg.Connection]:
        """A synchronous psycopg connection (autocommit) as `role` (`None` = superuser)."""
        with psycopg.connect(self.conninfo(role), autocommit=True) as connection:
            yield connection

    def migrate(self, revision: str = "head") -> None:
        """`alembic upgrade <revision>` as `roottrail_migrator` (call outside an event loop)."""
        upgrade(self.url(DbRole.MIGRATOR), revision)

    def engine(self, role: DbRole = DbRole.APP) -> AsyncEngine:
        """An async SQLAlchemy engine (psycopg 3) as `role`; the caller disposes it."""
        return create_async_engine(self.url(role), pool_pre_ping=True)

    def _bootstrap(self) -> None:
        with self.connect() as connection:
            for role in DbRole:
                connection.execute(
                    sql.SQL("CREATE ROLE {} LOGIN PASSWORD {} NOCREATEDB NOCREATEROLE").format(
                        sql.Identifier(role.value), sql.Literal(role.password)
                    )
                )
            connection.execute(f"REVOKE ALL ON DATABASE {DATABASE} FROM PUBLIC")
            connection.execute(
                f"GRANT CONNECT, CREATE, TEMPORARY ON DATABASE {DATABASE} TO roottrail_migrator"
            )
            connection.execute(
                f"GRANT CONNECT, TEMPORARY ON DATABASE {DATABASE} "
                "TO roottrail_app, roottrail_retention, roottrail_auditor"
            )
            connection.execute("CREATE EXTENSION IF NOT EXISTS vector")
            connection.execute("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
        with psycopg.connect(self.conninfo(database="template1"), autocommit=True) as template:
            template.execute("CREATE EXTENSION IF NOT EXISTS vector")
