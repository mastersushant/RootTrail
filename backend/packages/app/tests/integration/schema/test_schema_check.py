"""T025: the startup schema check compares the database revision with the packaged head."""

import pytest
from pydantic import SecretStr

from roottrail_app.api_main import create_app
from roottrail_app.config import Settings
from roottrail_app.config.db_settings import DbSettings
from roottrail_app.db import schema_check
from roottrail_app.db.schema_check import SchemaCheck, SchemaNotAtHeadError, current_revision
from roottrail_app.jobs.migrate import head_revision
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres

pytestmark = pytest.mark.integration


async def test_migrated_database_is_at_head(postgres: RoottrailPostgres) -> None:
    engine = postgres.engine(DbRole.APP)
    try:
        assert await current_revision(engine) == head_revision()
        check = SchemaCheck(engine)
        assert await check.at_head()
        await check.require_at_head()
    finally:
        await engine.dispose()


async def test_mismatch_is_refused(postgres: RoottrailPostgres) -> None:
    engine = postgres.engine(DbRole.APP)
    try:
        check = SchemaCheck(engine, head="9999_future")
        assert not await check.at_head()
        with pytest.raises(SchemaNotAtHeadError, match="9999_future"):
            await check.require_at_head()
    finally:
        await engine.dispose()


async def test_api_refuses_to_start_when_the_schema_is_behind(
    postgres: RoottrailPostgres, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    monkeypatch.setattr(schema_check, "head_revision", lambda: "9999_future")
    settings = Settings().model_copy(  # pyright: ignore[reportCallIssue]
        update={"db": DbSettings(url=SecretStr(postgres.url(DbRole.APP)))}
    )
    app = create_app(settings=settings)
    with pytest.raises(SchemaNotAtHeadError):
        async with app.router.lifespan_context(app):
            pass
