"""T175d: the per-release benchmark gate over the pilot suite (Principle IV, R17).

A first run without an accepted baseline passes; a regression against the last accepted run
fails; a re-run after a recorded waiver (`WAIVED`) holds without replaying; the report is
published on the run; the scratch database is created and dropped around the replay.
"""

from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import UTC, datetime

from roottrail_domain.clock import FixedClock
from roottrail_domain.model import (
    BenchmarkGateStatus,
    BenchmarkMemoryScope,
    BenchmarkRunStatus,
    BenchmarkSuite,
)
from roottrail_eval.pilot_testing import FakeStore
from roottrail_eval.release_gate_runner import ReleaseGate, scratch_database_name
from roottrail_knowledge.benchmark.ports import BenchmarkRunRecord

NOW = datetime(2026, 12, 13, 3, 0, tzinfo=UTC)
ROUTING = "mr-candidate"


class Runner:
    def __init__(self, store: FakeStore, release: str, metrics: dict[str, float | None]) -> None:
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
            case_count=4,
        )
        record = await self.store.run(run_id)
        assert record is not None
        return record


class Scratch:
    def __init__(self) -> None:
        self.events: list[str] = []

    @asynccontextmanager
    async def __call__(self, release: str) -> AsyncGenerator[str]:
        name = scratch_database_name(release)
        self.events.append(f"create {name}")
        try:
            yield name
        finally:
            self.events.append(f"drop {name}")


GOOD = {"top1": 0.6, "top3": 0.8, "citationValidity": 0.95, "injectionPassRate": 1.0}
WORSE = {**GOOD, "top1": 0.5}


def _gate(
    store: FakeStore, release: str, metrics: dict[str, float | None]
) -> tuple[ReleaseGate, Runner, Scratch]:
    runner, scratch = Runner(store, release, metrics), Scratch()
    return ReleaseGate(store, runner, scratch, FixedClock(NOW)), runner, scratch


async def test_first_release_passes_and_publishes_its_report() -> None:
    store = FakeStore([])
    gate, _, scratch = _gate(store, "1.5.0", dict(GOOD))
    decision = await gate.run("1.5.0")
    assert decision.passed
    assert decision.gate is BenchmarkGateStatus.PASSED
    stored = store.runs[decision.run.id]
    assert stored.published_at == NOW
    assert stored.report is not None
    assert stored.report["gateStatus"] == "PASSED"
    assert stored.markdown is not None
    assert "| top1 |" in stored.markdown
    assert scratch.events == ["create roottrail_gate_1_5_0", "drop roottrail_gate_1_5_0"]


async def test_regression_against_the_last_accepted_run_fails() -> None:
    store = FakeStore([])
    first, _, _ = _gate(store, "1.5.0", dict(GOOD))
    accepted = await first.run("1.5.0")
    gate, _, _ = _gate(store, "1.6.0", dict(WORSE))
    decision = await gate.run("1.6.0")
    assert not decision.passed
    assert decision.gate is BenchmarkGateStatus.FAILED
    assert decision.baseline is not None
    assert decision.baseline.id == accepted.run.id
    assert decision.comparison is not None
    assert decision.comparison.regressed == ("top1",)
    assert decision.run.regression is True


async def test_waived_run_holds_on_rerun_without_replaying() -> None:
    store = FakeStore([])
    await _gate(store, "1.5.0", dict(GOOD))[0].run("1.5.0")
    gate, runner, _ = _gate(store, "1.6.0", dict(WORSE))
    failed = await gate.run("1.6.0")
    stored = store.runs[failed.run.id]
    stored.record = replace(stored.record, gate_status=BenchmarkGateStatus.WAIVED)  # both approvals
    again = await gate.run("1.6.0")
    assert again.passed
    assert again.reused
    assert again.gate is BenchmarkGateStatus.WAIVED
    assert runner.runs == 1


async def test_a_failed_run_fails_the_gate() -> None:
    store = FakeStore([])
    gate, runner, _ = _gate(store, "1.5.0", dict(GOOD))

    async def halted() -> BenchmarkRunRecord:
        record = await Runner.run_pilot(runner)
        failed = replace(record, status=BenchmarkRunStatus.FAILED, failure_reason="KILL_SWITCH")
        store.runs[record.id].record = failed
        return failed

    runner.run_pilot = halted
    decision = await gate.run("1.5.0")
    assert decision.gate is BenchmarkGateStatus.FAILED
    assert not decision.passed


def test_scratch_database_names_are_safe_identifiers() -> None:
    assert scratch_database_name("1.6.0-rc.1") == "roottrail_gate_1_6_0_rc_1"
    assert scratch_database_name('x"; DROP DATABASE roottrail; --') == (
        "roottrail_gate_x_drop_database_roottrail"
    )
    assert len(scratch_database_name("v" * 100)) == 63
