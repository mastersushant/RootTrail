"""T179: the retention task's scheduling and its one-shot job (the purge itself: T178, Docker)."""

from datetime import timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import create_async_engine

from roottrail_app.config import Settings
from roottrail_app.jobs import JOBS
from roottrail_app.jobs.partition_maintainer import (
    PARTITION_MAINTAINER_INTERVAL,
    PARTITION_MAINTAINER_TASK_NAME,
)
from roottrail_app.jobs.retention import (
    RETENTION_INTERVAL,
    RETENTION_POOL_SIZE,
    RETENTION_TASK_NAME,
    create_retention_engine,
    retention_tasks,
)
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import TraceRetentionPurger

_REDACTOR = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
_RETENTION_URL = "postgresql+psycopg://roottrail_retention:x@localhost:5432/roottrail"


def _settings(**db: str) -> Settings:
    return Settings.model_validate({"ROOTTRAIL_PROFILE": "test", "db": db})


async def test_the_worker_schedules_retention_and_partition_maintenance_daily() -> None:
    engine = create_async_engine("postgresql+psycopg://roottrail_app:x@localhost:5432/roottrail")
    try:
        tasks = retention_tasks(_settings(retention_url=_RETENTION_URL), engine, _REDACTOR)
        assert [(t.name, t.interval) for t in tasks] == [
            (RETENTION_TASK_NAME, RETENTION_INTERVAL),
            (PARTITION_MAINTAINER_TASK_NAME, PARTITION_MAINTAINER_INTERVAL),
        ]
        assert timedelta(days=1) == RETENTION_INTERVAL == PARTITION_MAINTAINER_INTERVAL
        assert retention_tasks(_settings(), engine, _REDACTOR) == ()
    finally:
        await engine.dispose()


async def test_the_retention_pool_is_small_and_its_own() -> None:
    engine = create_retention_engine(_settings(retention_url=_RETENTION_URL))
    try:
        assert engine.url.username == "roottrail_retention"
        pool: Any = engine.pool
        assert pool.size() == RETENTION_POOL_SIZE
    finally:
        await engine.dispose()
    with pytest.raises(ValueError, match="RETENTION_URL"):
        create_retention_engine(_settings())


def test_the_job_is_registered_with_a_dev_only_clock_offset() -> None:
    job = JOBS["retention"]
    assert job.name == RETENTION_TASK_NAME
    assert job.dev_only_options == ("clock_offset",)


@pytest.mark.parametrize("days", [0, 30, 364])
def test_audit_retention_below_the_content_retention_is_refused(days: int) -> None:
    with pytest.raises(ValueError, match="FR-035"):
        TraceRetentionPurger.validate_audit_retention(timedelta(days=days))
    TraceRetentionPurger.validate_audit_retention(timedelta(days=365))
