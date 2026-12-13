"""T175/T174 against Postgres: the pilot store reads seeded `benchmark_case` rows and records
per-case results; seeding the memory-regression fixture is idempotent. Needs Docker."""

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.testing.grading import rows
from roottrail_app.testing.postgres import RoottrailPostgres
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import BenchmarkMemoryScope, BenchmarkRunStatus, BenchmarkSuite
from roottrail_eval.memory_regression import load_fixture, seed_cases
from roottrail_eval.pilot_cases import score_label_only
from roottrail_eval.pilot_store import PilotStore

pytestmark = pytest.mark.integration


async def test_seeded_cases_are_read_and_results_recorded(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    fixture = load_fixture()
    await seed_cases(app_engine, fixture.cases)
    await seed_cases(app_engine, fixture.cases)  # idempotent
    store = PilotStore(app_engine)
    by_id = {c.id: c for c in await store.active_cases()}
    for case in fixture.cases:
        assert by_id[case.id] == case
    case = fixture.cases[0]
    run_id = await store.create_run(
        suite=BenchmarkSuite.PILOT,
        release="dev",
        routing_version="mr-x",
        scope=BenchmarkMemoryScope.ACTIVE,
        started_at=FixedClock(case.clock).now(),
    )
    await store.add_result(run_id, score_label_only(case, []), trace_ref=None)
    await store.finish_run(
        run_id,
        status=BenchmarkRunStatus.COMPLETED,
        finished_at=case.clock,
        metrics={"top1": 0.0},
        case_count=1,
    )
    record = await store.run(run_id)
    assert record is not None
    assert record.status is BenchmarkRunStatus.COMPLETED
    assert record.metrics == {"top1": 0.0}
    [result] = rows(
        postgres,
        "SELECT top1_match, outcome, scoring FROM roottrail.benchmark_result WHERE run_id = %s",
        run_id,
    )
    assert result["top1_match"] is False
    assert result["outcome"] == "LABEL_ONLY"
    assert result["scoring"]["labelOnly"] is True
    assert await store.matches(run_id) == {case.id: (False, False)}
