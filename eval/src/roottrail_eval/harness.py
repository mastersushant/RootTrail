"""Runs a suite: replay every case, score it, aggregate, gate against the baseline."""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import date
from pathlib import Path

from roottrail_eval.gate import GateResult, evaluate_gate, load_baseline
from roottrail_eval.models import CaseScore, LoadedCase
from roottrail_eval.runners import CaseRunner, RunnerConfig
from roottrail_eval.scoring import aggregate, score_case
from roottrail_eval.suite import load_overrides

__all__ = ["SuiteRun", "run_suite"]


@dataclass(frozen=True)
class SuiteRun:
    suite: str
    release: str
    runner: str
    profiles: str | None
    scores: tuple[CaseScore, ...]
    metrics: dict[str, float | None]
    gate: GateResult
    errors: dict[str, str] = field(default_factory=dict[str, str])
    """Cases that could not be replayed (broken fixtures), by case id."""


async def run_suite(
    *,
    suite: str,
    suite_dir: Path,
    cases: Sequence[LoadedCase],
    runner: CaseRunner,
    config: RunnerConfig,
    baseline_path: Path,
    waivers_dir: Path,
    release: str,
    today: date,
) -> SuiteRun:
    overrides = load_overrides(suite_dir)
    scores: list[CaseScore] = []
    errors: dict[str, str] = {}
    for case in cases:
        try:
            outcome = await runner.run(case, config)
        except (OSError, ValueError) as exc:
            errors[case.case.id] = f"{type(exc).__name__}: {str(exc)[:300]}"
            continue
        scores.append(score_case(case.case, outcome, overrides.get(case.case.id)))
    metrics = aggregate(scores)
    gate = evaluate_gate(metrics, load_baseline(baseline_path), waivers_dir, release, today)
    return SuiteRun(
        suite=suite,
        release=release,
        runner=runner.name,
        profiles=config.label(),
        scores=tuple(scores),
        metrics=metrics,
        gate=gate,
        errors=errors,
    )
