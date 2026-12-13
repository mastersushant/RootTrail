"""The per-release benchmark gate (T175d; Principle IV, research R17).

`roottrail-eval run --suite pilot --release <version>` (Helm `pre-upgrade` hook
`roottrail-release-gate`, weight -10, before `roottrail-migrate`):

1. If this release already has a `PASSED` or `WAIVED` pilot run under the same
   `model_routing_version`, the gate holds (a hook re-run after a waiver).
2. Creates the scratch database `roottrail_gate_<release>` as `roottrail_gate` (`CREATEDB`, no
   rights on the pilot database) and migrates it with the candidate's packaged Alembic revisions,
   located with `importlib.resources.files("roottrail_app") / "migrations"` and run by Alembic
   itself (no `roottrail_app` code is imported). A candidate whose revisions fail never touches
   the pilot schema. The database is dropped at the end.
3. Runs the pilot suite (`PilotSuiteRunner`, kill switch honoured) as `roottrail_app` against
   the pilot cases and writes `benchmark_run`/`benchmark_result`.
4. Compares the gated metrics with the last accepted run (`PASSED`/`WAIVED`, another release):
   no baseline or no regression -> `PASSED`; a regression or a failed run -> `FAILED` (a waiver
   with both approver groups later makes it `WAIVED`). Publishes the JSON + Markdown report on
   the run (`report`, `report_markdown`, `published_at`; `GET /api/v1/admin/benchmark-runs`).

Exit code 0 only for `PASSED` or `WAIVED`, so a failing gate fails the upgrade.
"""

import asyncio
import re
from collections.abc import AsyncGenerator, Mapping, Sequence
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import datetime
from importlib.resources import files
from pathlib import Path
from typing import TYPE_CHECKING, Any, Final, Protocol
from uuid import UUID

from roottrail_domain.clock import Clock
from roottrail_domain.model import (
    BenchmarkGateStatus,
    BenchmarkRunStatus,
    BenchmarkSuite,
)
from roottrail_knowledge.benchmark.ports import GATED_METRICS, METRIC_KEYS, BenchmarkRunRecord
from roottrail_knowledge.benchmark.regression import RegressionReport, compare_metrics

if TYPE_CHECKING:
    from roottrail_eval.cluster import EvalSettings

__all__ = [
    "GateDecision",
    "ReleaseGate",
    "ScratchDatabase",
    "gate_report",
    "migrations_dir",
    "run_release_gate",
    "scratch_database_name",
]

_ACCEPTED: Final = (BenchmarkGateStatus.PASSED, BenchmarkGateStatus.WAIVED)
_NAME_CHARS: Final = re.compile(r"[^a-z0-9_]+")


def scratch_database_name(release: str) -> str:
    """`roottrail_gate_<release>`, lower-case identifier characters only, at most 63 bytes."""
    slug = _NAME_CHARS.sub("_", release.casefold()).strip("_") or "release"
    return f"roottrail_gate_{slug}"[:63]


def migrations_dir() -> Path:
    """The candidate's packaged Alembic revisions (or the source tree in the dev workspace)."""
    packaged = Path(str(files("roottrail_app").joinpath("migrations")))
    if packaged.joinpath("env.py").is_file():
        return packaged
    source = Path(__file__).resolve().parents[3] / "backend" / "packages" / "app" / "migrations"
    if source.joinpath("env.py").is_file():
        return source
    msg = f"Alembic migrations not found (looked in {packaged} and {source})"
    raise FileNotFoundError(msg)


class GateStore(Protocol):
    async def latest_runs(
        self,
        *,
        suite: BenchmarkSuite,
        release: str | None = None,
        gates: Sequence[BenchmarkGateStatus] = (),
        exclude_release: str | None = None,
    ) -> list[BenchmarkRunRecord]: ...

    async def set_gate(
        self,
        run_id: UUID,
        *,
        gate: BenchmarkGateStatus,
        regression: bool | None,
        baseline_run_id: UUID | None,
        report: Mapping[str, Any],
        markdown: str,
        published_at: datetime | None,
    ) -> None: ...

    async def run(self, run_id: UUID) -> BenchmarkRunRecord | None: ...


class PilotRunner(Protocol):
    @property
    def routing_version(self) -> str: ...

    async def run_pilot(self) -> BenchmarkRunRecord: ...


class Scratch(Protocol):
    def __call__(self, release: str) -> Any:
        """An async context manager that creates, migrates and finally drops the scratch DB."""
        ...


@dataclass(frozen=True, slots=True)
class GateDecision:
    run: BenchmarkRunRecord
    gate: BenchmarkGateStatus
    baseline: BenchmarkRunRecord | None
    comparison: RegressionReport | None
    reused: bool = False

    @property
    def passed(self) -> bool:
        return self.gate in _ACCEPTED


def gate_report(
    release: str,
    run: BenchmarkRunRecord,
    gate: BenchmarkGateStatus,
    baseline: BenchmarkRunRecord | None,
    comparison: RegressionReport | None,
) -> tuple[dict[str, Any], str]:
    """The published per-release report: JSON (`benchmark_run.report`) and Markdown."""
    deltas = comparison.as_json() if comparison else {}
    data: dict[str, Any] = {
        "release": release,
        "runId": str(run.id),
        "modelRoutingVersion": run.model_routing_version,
        "runStatus": run.status.value,
        "failureReason": run.failure_reason,
        "gateStatus": gate.value,
        "baselineRunId": str(baseline.id) if baseline else None,
        "baselineRelease": baseline.release_version if baseline else None,
        "metrics": dict(run.metrics),
        "gatedMetrics": deltas,
        "regressed": list(comparison.regressed) if comparison else [],
        "cases": run.case_count,
    }
    base_text = f"`{baseline.id}` (release {baseline.release_version})" if baseline else "none"
    lines = [
        f"# RootTrail release gate: {release}",
        "",
        f"- Gate: **{gate.value}**",
        f"- Run: `{run.id}` ({run.status.value}, {run.case_count} cases)",
        f"- Model routing version: `{run.model_routing_version}`",
        f"- Baseline: {base_text}",
    ]
    if run.failure_reason:
        lines.append(f"- Failure: {run.failure_reason}")
    lines += ["", "| Metric | Baseline | Candidate | Delta |", "|---|---|---|---|"]
    for name in METRIC_KEYS:
        d = deltas.get(name, {})
        base = d.get("baseline") if name in GATED_METRICS else None
        delta = d.get("delta") if name in GATED_METRICS else None
        lines.append(f"| {name} | {_fmt(base)} | {_fmt(run.metrics.get(name))} | {_fmt(delta)} |")
    return data, "\n".join(lines) + "\n"


def _fmt(value: float | None) -> str:
    return "-" if value is None else f"{value:g}"


class ReleaseGate:
    def __init__(
        self,
        store: GateStore,
        runner: PilotRunner,
        scratch: Scratch,
        clock: Clock,
        *,
        tolerance: float = 0.0,
    ) -> None:
        self._store = store
        self._runner = runner
        self._scratch = scratch
        self._clock = clock
        self._tolerance = tolerance

    async def run(self, release: str) -> GateDecision:
        for done in await self._store.latest_runs(suite=BenchmarkSuite.PILOT, release=release):
            if (
                done.gate_status in _ACCEPTED
                and done.model_routing_version == self._runner.routing_version
            ):
                return GateDecision(done, done.gate_status, None, None, reused=True)
        accepted = await self._store.latest_runs(
            suite=BenchmarkSuite.PILOT, gates=_ACCEPTED, exclude_release=release
        )
        baseline = accepted[0] if accepted else None
        async with self._scratch(release):
            run = await self._runner.run_pilot()
        if run.release_version != release:
            # The reuse check and the baseline exclusion key on the release: a runner writing
            # under another release would let the candidate compare against itself next time.
            msg = f"pilot run {run.id} is for release {run.release_version!r}, not {release!r}"
            raise ValueError(msg)
        comparison: RegressionReport | None = None
        if run.status is not BenchmarkRunStatus.COMPLETED:
            gate = BenchmarkGateStatus.FAILED
        elif baseline is None:
            gate = BenchmarkGateStatus.PASSED
        else:
            comparison = compare_metrics(baseline.metrics, run.metrics, self._tolerance)
            gate = (
                BenchmarkGateStatus.FAILED if comparison.regression else BenchmarkGateStatus.PASSED
            )
        report, markdown = gate_report(release, run, gate, baseline, comparison)
        await self._store.set_gate(
            run.id,
            gate=gate,
            regression=comparison.regression if comparison else None,
            baseline_run_id=baseline.id if baseline else None,
            report=report,
            markdown=markdown,
            published_at=self._clock.now(),
        )
        stored = await self._store.run(run.id) or run
        return GateDecision(stored, gate, baseline, comparison)


class ScratchDatabase:
    """Creates `roottrail_gate_<release>` as `roottrail_gate`, migrates it, drops it at the end.

    `admin_url` is a libpq URL of the `roottrail_gate` role on the cluster's maintenance
    database (`postgres`); the migration URL is derived from it with the psycopg 3 driver.
    """

    def __init__(self, admin_url: str) -> None:
        from sqlalchemy.engine import make_url

        self._admin_url = admin_url
        self._libpq_url = (
            make_url(admin_url).set(drivername="postgresql").render_as_string(hide_password=False)
        )

    @asynccontextmanager
    async def __call__(self, release: str) -> AsyncGenerator[str]:
        name = scratch_database_name(release)
        await asyncio.to_thread(self._execute, f'DROP DATABASE IF EXISTS "{name}"')
        await asyncio.to_thread(self._execute, f'CREATE DATABASE "{name}"')
        try:
            await asyncio.to_thread(self._migrate, name)
            yield name
        finally:
            with suppress(Exception):
                await asyncio.to_thread(
                    self._execute, f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)'
                )

    def _execute(self, sql: str) -> None:
        import psycopg

        with psycopg.connect(self._libpq_url, autocommit=True) as conn:
            conn.execute(sql.encode())

    def _migrate(self, name: str) -> None:
        from alembic import command
        from alembic.config import Config
        from sqlalchemy.engine import make_url

        url = make_url(self._admin_url).set(drivername="postgresql+psycopg", database=name)
        config = Config()
        config.set_main_option("script_location", str(migrations_dir()))
        config.set_main_option(
            "sqlalchemy.url", url.render_as_string(hide_password=False).replace("%", "%%")
        )
        command.upgrade(config, "head")


async def run_release_gate(settings: "EvalSettings", release: str) -> GateDecision:
    """`roottrail-eval run --suite pilot --release <version>` (the Helm pre-upgrade hook)."""
    from roottrail_domain.clock import SystemClock
    from roottrail_eval.cluster import cluster_suite

    settings.require_db_url()
    if settings.db.gate_url is None:
        msg = "ROOTTRAIL__DB__GATE_URL (the roottrail_gate role) is required for the release gate"
        raise ValueError(msg)
    scratch = ScratchDatabase(settings.db.gate_url.get_secret_value())
    async with cluster_suite(settings, release) as suite:
        gate = ReleaseGate(
            suite.store,
            suite.runner,
            scratch,
            SystemClock(),
            tolerance=float(settings.benchmark.release_gate.tolerance),
        )
        return await gate.run(release)
