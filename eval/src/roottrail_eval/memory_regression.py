"""The memory-regression fixture `eval/cases/synthetic/memory-regression/` (T174, quickstart V19 d).

`load_fixture` reads the misleading grade and the `REPLAYABLE` pilot cases it degrades;
`seed_cases` inserts the cases as `SYNTHETIC` `benchmark_case` rows with their fixed ids
(idempotent), so `roottrail-eval run --suite memory-promotion` replays them.
"""

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Final
from uuid import UUID

import yaml
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_domain.model import BenchmarkCaseOrigin, Replayability, RootCauseCategory
from roottrail_eval.pilot_cases import PilotCase
from roottrail_eval.suite import CASES_ROOT

__all__ = ["FIXTURE_DIR", "RegressionFixture", "load_fixture", "seed_cases"]

FIXTURE_DIR: Final = CASES_ROOT / "synthetic" / "memory-regression"

_INSERT: Final = text(
    "INSERT INTO roottrail.benchmark_case (id, origin, service_key, alert_fixture, "
    "evidence_fixture, replayability, label_root_cause, label_category, active) VALUES (:id, "
    "'SYNTHETIC', :service_key, CAST(:alerts AS jsonb), CAST(:evidence AS jsonb), "
    ":replayability, :cause, :category, true) ON CONFLICT (id) DO NOTHING"
)


@dataclass(frozen=True, slots=True)
class RegressionFixture:
    service_key: str
    misleading_grade: dict[str, Any]
    cases: tuple[PilotCase, ...]


def _case(data: dict[str, Any]) -> PilotCase:
    return PilotCase(
        id=UUID(data["id"]),
        origin=BenchmarkCaseOrigin(data["origin"]),
        replayability=Replayability(data["replayability"]),
        service_key=data["serviceKey"],
        alert_fixture=data["alertFixture"],
        evidence_fixture=data.get("evidenceFixture"),
        label_root_cause=data.get("labelRootCause"),
        label_category=RootCauseCategory(data["labelCategory"]),
    )


def load_fixture(directory: Path = FIXTURE_DIR) -> RegressionFixture:
    manifest: dict[str, Any] = yaml.safe_load((directory / "manifest.yaml").read_text("utf-8"))
    grade: dict[str, Any] = json.loads(
        (directory / manifest["misleading_grade"]).read_text("utf-8")
    )
    raw: list[dict[str, Any]] = json.loads((directory / manifest["cases"]).read_text("utf-8"))
    return RegressionFixture(
        service_key=str(manifest["service_key"]),
        misleading_grade=grade,
        cases=tuple(_case(c) for c in raw),
    )


async def seed_cases(engine: AsyncEngine, cases: tuple[PilotCase, ...]) -> int:
    """Insert the cases (fixed ids; an existing case is left alone). Returns the count given."""
    async with engine.begin() as conn:
        for case in cases:
            await conn.execute(
                _INSERT,
                {
                    "id": case.id,
                    "service_key": case.service_key,
                    "alerts": json.dumps(dict(case.alert_fixture)),
                    "evidence": json.dumps(dict(case.evidence_fixture or {})),
                    "replayability": case.replayability.value,
                    "cause": case.label_root_cause,
                    "category": case.label_category.value if case.label_category else None,
                },
            )
    return len(cases)
