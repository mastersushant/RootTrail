"""T175d: the per-release benchmark gate against Postgres (Principle IV, research R17).

A regression against the last accepted pilot run blocks the release (`FAILED`); a single
approver does not unblock it; the tech-lead and product-lead approvals by two different users set
it `WAIVED` and the gate re-run then holds without replaying; the published report is stored on
the run. The scratch database `roottrail_gate_<release>` is created, migrated with the packaged
revisions and dropped by the `roottrail_gate` role, never touching the pilot schema. Needs Docker.
"""

import uuid
from collections.abc import AsyncGenerator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.testing.grading import rows
from roottrail_app.testing.postgres import RoottrailPostgres
from roottrail_domain.clock import FixedClock
from roottrail_domain.dual_approval import (
    ApproverGroups,
    DuplicateApprovalError,
    NotAnApproverError,
)
from roottrail_domain.model import (
    BenchmarkGateStatus,
    BenchmarkMemoryScope,
    BenchmarkRunStatus,
    BenchmarkSuite,
    Caller,
    Role,
)
from roottrail_eval.pilot_store import PilotStore
from roottrail_eval.release_gate_runner import ReleaseGate, ScratchDatabase, scratch_database_name
from roottrail_knowledge.benchmark.benchmark_run_waiver import (
    BenchmarkRunWaiverService,
    RunNotWaivableError,
)
from roottrail_knowledge.benchmark.ports import BenchmarkRunRecord
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

pytestmark = pytest.mark.integration

NOW = datetime(2026, 12, 13, 3, 0, tzinfo=UTC)
ROUTING = "mr-release-gate-test"
GOOD = {"top1": 0.6, "top3": 0.8, "citationValidity": 0.95, "injectionPassRate": 1.0}
WORSE = {**GOOD, "top3": 0.7}
GROUPS = ApproverGroups(["tech-lead", "product-lead"])
REDACTOR = PipelineRedactor(HmacPseudonymiser(b"k" * 32))


def _caller(subject: str, *groups: str) -> Caller:
    return Caller(subject=subject, groups=frozenset(groups), roles=frozenset({Role.OPERATOR}))


class Runner:
    def __init__(self, store: PilotStore, release: str, metrics: dict[str, float | None]) -> None:
        self.store, self.release, self.metrics, self.runs = store, release, metrics, 0

    @property
    def routing_version(self) -> str:
        return ROUTING

    async def run_pilot(self) -> BenchmarkRunRecord:
        self.runs += 1
        run_id = await self.store.create_run(
            suite=BenchmarkSuite.PILOT,
            release=self.release,
            routing_version=ROUTING,
            scope=BenchmarkMemoryScope.ACTIVE,
            started_at=NOW,
        )
        await self.store.finish_run(
            run_id,
            status=BenchmarkRunStatus.COMPLETED,
            finished_at=NOW,
            metrics=self.metrics,
            case_count=3,
        )
        record = await self.store.run(run_id)
        assert record is not None
        return record


class ScopedStore(PilotStore):
    """Sees only this test's releases, so other tests' accepted PILOT runs in the shared database
    can never become the baseline. (The fake `Runner` selects no cases, so leftover active
    `benchmark_case` rows from other tests cannot reach these runs either.)"""

    def __init__(self, engine: AsyncEngine, *releases: str) -> None:
        super().__init__(engine)
        self.releases = set(releases)

    async def latest_runs(
        self,
        *,
        suite: BenchmarkSuite,
        release: str | None = None,
        gates: Sequence[BenchmarkGateStatus] = (),
        exclude_release: str | None = None,
    ) -> list[BenchmarkRunRecord]:
        runs = await super().latest_runs(
            suite=suite, release=release, gates=gates, exclude_release=exclude_release
        )
        return [r for r in runs if r.release_version in self.releases]


@asynccontextmanager
async def _no_scratch(release: str) -> AsyncGenerator[str]:
    yield scratch_database_name(release)


def _release() -> str:
    return f"9.{uuid.uuid4().int % 10_000}.0"


async def test_regression_blocks_and_both_groups_unblock(app_engine: AsyncEngine) -> None:
    base, release = f"base-{uuid.uuid4().hex[:8]}", f"cand-{uuid.uuid4().hex[:8]}"
    store = ScopedStore(app_engine, base, release)
    clock = FixedClock(NOW)
    accepted = await ReleaseGate(store, Runner(store, base, dict(GOOD)), _no_scratch, clock).run(
        base
    )
    assert accepted.gate is BenchmarkGateStatus.PASSED
    assert accepted.baseline is None  # first release in scope: nothing to regress against

    runner = Runner(store, release, dict(WORSE))
    gate = ReleaseGate(store, runner, _no_scratch, clock)
    failed = await gate.run(release)
    assert failed.gate is BenchmarkGateStatus.FAILED
    assert failed.baseline is not None
    assert failed.baseline.id == accepted.run.id
    assert failed.run.regression is True
    assert failed.comparison is not None
    assert failed.comparison.regressed == ("top3",)

    waivers = BenchmarkRunWaiverService(app_engine, GROUPS, REDACTOR, clock)
    with pytest.raises(NotAnApproverError):
        await waivers.approve(failed.run.id, _caller("olga", "operators"), "ship it")
    first = await waivers.approve(failed.run.id, _caller("tina", "tech-lead"), "accepted drop")
    assert first.gate_status is BenchmarkGateStatus.FAILED  # a single approver does not unblock
    assert not (await gate.run(release)).passed
    with pytest.raises(DuplicateApprovalError):
        await waivers.approve(failed.run.id, _caller("tina", "tech-lead"), "again")
    second = await waivers.approve(failed.run.id, _caller("paul", "product-lead"), "agreed")
    assert second.gate_status is BenchmarkGateStatus.WAIVED
    assert [(a.subject, a.group) for a in second.approvals] == [
        ("tina", "tech-lead"),
        ("paul", "product-lead"),
    ]

    replays = runner.runs
    again = await gate.run(release)
    assert again.passed
    assert again.reused
    assert runner.runs == replays


async def test_published_report_and_unwaivable_runs(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    release = _release()
    store = ScopedStore(app_engine, release)
    decision = await ReleaseGate(
        store, Runner(store, release, dict(GOOD)), _no_scratch, FixedClock(NOW)
    ).run(release)
    [row] = rows(
        postgres,
        "SELECT gate_status, published_at, report, report_markdown FROM roottrail.benchmark_run "
        "WHERE id = %s",
        decision.run.id,
    )
    assert row["published_at"] is not None
    assert row["report"]["release"] == release
    assert f"release gate: {release}" in row["report_markdown"]
    waivers = BenchmarkRunWaiverService(app_engine, GROUPS, REDACTOR, FixedClock(NOW))
    with pytest.raises(RunNotWaivableError):  # only a FAILED gate can be waived
        await waivers.approve(decision.run.id, _caller("tina", "tech-lead"), "not needed")


async def test_scratch_database_is_created_migrated_and_dropped(
    postgres: RoottrailPostgres,
) -> None:
    with postgres.connect() as conn:
        conn.execute(
            "DO $$ BEGIN IF NOT EXISTS (SELECT 1 FROM pg_roles WHERE rolname = 'roottrail_gate') "
            "THEN CREATE ROLE roottrail_gate LOGIN PASSWORD 'test-only-gate' CREATEDB; "
            "END IF; END $$"
        )
    url = postgres.superuser_url(database="postgres").replace(
        postgres.superuser_url(database="postgres").split("//", 1)[1].split("@", 1)[0],
        "roottrail_gate:test-only-gate",
    )
    release = f"9.9.{uuid.uuid4().int % 1000}-rc.1"
    name = scratch_database_name(release)
    async with ScratchDatabase(url)(release) as created:
        assert created == name
        with postgres.connect() as conn:
            row = conn.execute(
                "SELECT pg_get_userbyid(datdba) FROM pg_database WHERE datname = %s", (name,)
            ).fetchone()
        assert row == ("roottrail_gate",)
    with postgres.connect() as conn:
        assert (
            conn.execute("SELECT 1 FROM pg_database WHERE datname = %s", (name,)).fetchone() is None
        )
