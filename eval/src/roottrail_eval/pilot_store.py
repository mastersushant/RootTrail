"""SQL of the in-cluster suites: `benchmark_case` (read), `benchmark_run` and `benchmark_result`
(revision 0014). Runs as the runtime role `roottrail_app` (never the migrator, plan P1); every
call is its own short transaction, so a halted run leaves its finished results behind.
"""

import json
from collections.abc import Mapping, Sequence
from datetime import datetime
from typing import Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_domain.model import (
    BenchmarkCaseOrigin,
    BenchmarkGateStatus,
    BenchmarkMemoryScope,
    BenchmarkRunStatus,
    BenchmarkSuite,
    Replayability,
    RootCauseCategory,
    new_id,
)
from roottrail_eval.pilot_cases import PilotCase, PilotScore
from roottrail_knowledge.benchmark.ports import BenchmarkRunRecord

__all__ = ["PilotStore"]

_CASES: Final = text(
    "SELECT id, origin, replayability, service_key, investigation_id, historical_incident_id, "
    "alert_fixture, evidence_fixture, label_root_cause, label_category "
    "FROM roottrail.benchmark_case WHERE active ORDER BY created_at, id"
)
_RUN_COLUMNS: Final = (
    "id, suite, status, release_version, model_routing_version, memory_scope, "
    "memory_promotion_batch_id, metrics, baseline_run_id, regression, gate_status, case_count, "
    "failure_reason"
)
_INSERT_RUN: Final = text(
    "INSERT INTO roottrail.benchmark_run (id, suite, release_version, model_routing_version, "
    "prompt_set_sha, memory_scope, memory_promotion_batch_id, baseline_run_id, started_at) "
    "VALUES (:id, :suite, :release, :routing, :prompt_sha, :scope, :batch, :baseline, :at)"
)
_INSERT_RESULT: Final = text(
    "INSERT INTO roottrail.benchmark_result (run_id, case_id, top1_match, top3_match, outcome, "
    "scoring, usage, trace_ref) VALUES (:run, :case, :top1, :top3, :outcome, "
    "CAST(:scoring AS jsonb), CAST(:usage AS jsonb), :trace_ref)"
)
_FINISH: Final = text(
    "UPDATE roottrail.benchmark_run SET status = :status, finished_at = :at, "
    "metrics = CAST(:metrics AS jsonb), case_count = :cases, failure_reason = :reason "
    "WHERE id = :id AND status = 'RUNNING'"
)
_GATE: Final = text(
    "UPDATE roottrail.benchmark_run SET gate_status = :gate, regression = :regression, "
    "baseline_run_id = coalesce(:baseline, baseline_run_id), report = CAST(:report AS jsonb), "
    "report_markdown = :markdown, published_at = :published WHERE id = :id"
)
_MATCHES: Final = text(
    "SELECT case_id, top1_match, top3_match FROM roottrail.benchmark_result WHERE run_id = :id"
)


def _json(value: Any) -> Any:
    return json.loads(value) if isinstance(value, str) else value


def _case(row: Sequence[Any]) -> PilotCase:
    return PilotCase(
        id=row[0],
        origin=BenchmarkCaseOrigin(row[1]),
        replayability=Replayability(row[2]),
        service_key=str(row[3]),
        investigation_id=row[4],
        historical_incident_id=row[5],
        alert_fixture=_json(row[6]) or {},
        evidence_fixture=_json(row[7]),
        label_root_cause=row[8],
        label_category=RootCauseCategory(row[9]) if row[9] else None,
    )


def _record(row: Sequence[Any]) -> BenchmarkRunRecord:
    metrics: dict[str, Any] = _json(row[7]) or {}
    return BenchmarkRunRecord(
        id=row[0],
        suite=BenchmarkSuite(row[1]),
        status=BenchmarkRunStatus(row[2]),
        release_version=str(row[3]),
        model_routing_version=str(row[4]),
        memory_scope=BenchmarkMemoryScope(row[5]),
        memory_promotion_batch_id=row[6],
        metrics={str(k): (float(v) if v is not None else None) for k, v in metrics.items()},
        baseline_run_id=row[8],
        regression=row[9],
        gate_status=BenchmarkGateStatus(row[10]),
        case_count=int(row[11]),
        failure_reason=row[12],
    )


class PilotStore:
    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine

    async def active_cases(self) -> list[PilotCase]:
        async with self._engine.connect() as conn:
            return [_case(r) for r in await conn.execute(_CASES)]

    async def service_id(self, service_key: str) -> UUID | None:
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    text("SELECT id FROM roottrail.service WHERE key = :key"), {"key": service_key}
                )
            ).first()
        return row[0] if row else None

    async def create_run(
        self,
        *,
        suite: BenchmarkSuite,
        release: str,
        routing_version: str,
        scope: BenchmarkMemoryScope,
        started_at: datetime,
        batch_id: UUID | None = None,
        baseline_run_id: UUID | None = None,
        prompt_set_sha: str | None = None,
    ) -> UUID:
        run_id = new_id()
        async with self._engine.begin() as conn:
            await conn.execute(
                _INSERT_RUN,
                {
                    "id": run_id,
                    "suite": suite.value,
                    "release": release,
                    "routing": routing_version,
                    "prompt_sha": prompt_set_sha,
                    "scope": scope.value,
                    "batch": batch_id,
                    "baseline": baseline_run_id,
                    "at": started_at,
                },
            )
        return run_id

    async def add_result(self, run_id: UUID, score: PilotScore, trace_ref: str | None) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                _INSERT_RESULT,
                {
                    "run": run_id,
                    "case": score.case_id,
                    "top1": score.top1,
                    "top3": score.top3,
                    "outcome": "ERROR" if score.error else score.outcome,
                    "scoring": json.dumps(score.scoring()),
                    "usage": json.dumps(score.usage()),
                    "trace_ref": trace_ref,
                },
            )

    async def finish_run(
        self,
        run_id: UUID,
        *,
        status: BenchmarkRunStatus,
        finished_at: datetime,
        metrics: Mapping[str, float | None],
        case_count: int,
        failure_reason: str | None = None,
    ) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                _FINISH,
                {
                    "id": run_id,
                    "status": status.value,
                    "at": finished_at,
                    "metrics": json.dumps(dict(metrics)),
                    "cases": case_count,
                    "reason": failure_reason[:1000] if failure_reason else None,
                },
            )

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
    ) -> None:
        async with self._engine.begin() as conn:
            await conn.execute(
                _GATE,
                {
                    "id": run_id,
                    "gate": gate.value,
                    "regression": regression,
                    "baseline": baseline_run_id,
                    "report": json.dumps(dict(report)),
                    "markdown": markdown,
                    "published": published_at,
                },
            )

    async def run(self, run_id: UUID) -> BenchmarkRunRecord | None:
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    text(f"SELECT {_RUN_COLUMNS} FROM roottrail.benchmark_run WHERE id = :id"),  # noqa: S608
                    {"id": run_id},
                )
            ).first()
        return _record(row) if row else None

    async def latest_runs(
        self,
        *,
        suite: BenchmarkSuite,
        release: str | None = None,
        gates: Sequence[BenchmarkGateStatus] = (),
        exclude_release: str | None = None,
    ) -> list[BenchmarkRunRecord]:
        """Completed runs of `suite`, newest first, optionally of one release or gate status."""
        sql = (
            f"SELECT {_RUN_COLUMNS} FROM roottrail.benchmark_run "  # noqa: S608 - constants only
            "WHERE suite = :suite AND status = 'COMPLETED'"
        )
        params: dict[str, Any] = {"suite": suite.value}
        if release is not None:
            sql += " AND release_version = :release"
            params["release"] = release
        if exclude_release is not None:
            sql += " AND release_version <> :exclude"
            params["exclude"] = exclude_release
        if gates:
            sql += " AND gate_status = ANY(:gates)"
            params["gates"] = [g.value for g in gates]
        sql += " ORDER BY started_at DESC, id DESC LIMIT 20"
        async with self._engine.connect() as conn:
            return [_record(r) for r in await conn.execute(text(sql), params)]

    async def matches(self, run_id: UUID) -> dict[UUID, tuple[bool | None, bool | None]]:
        async with self._engine.connect() as conn:
            return {r[0]: (r[1], r[2]) for r in await conn.execute(_MATCHES, {"id": run_id})}
