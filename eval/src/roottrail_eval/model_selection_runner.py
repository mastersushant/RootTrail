"""Model-per-role selection on the benchmark (T096a, research R7, plan risk 5).

``--candidates profiles.yaml``::

    roles:
      analyst: [qwen-32b, llama-70b]
      verifier: [qwen-32b, mistral-24b]

Each candidate profile is run for its role (the other roles keep the configured routes) and scored
on top-1, top-3, citation validity, verifier flip rate, latency and tokens. The winner per role is
the best top-1, then top-3, then citation validity, then the lower mean latency, then fewer
tokens. The result (JSON + Markdown) is the input for the ADR-006/ADR-011 addendum and the routes
in ``values-pilot.yaml``; this module does not edit either.
"""

import json
from collections.abc import Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path

import yaml

from roottrail_eval.models import CaseScore, LoadedCase, TaskRole
from roottrail_eval.runners import CaseRunner, RunnerConfig
from roottrail_eval.scoring import aggregate, score_case
from roottrail_eval.suite import load_overrides

__all__ = [
    "CandidateResult",
    "ModelSelection",
    "load_candidates",
    "run_model_selection",
    "write_selection_report",
]

SELECTION_METRICS = (
    "top1_accuracy",
    "top3_accuracy",
    "citation_validity",
    "verifier_flip_rate",
    "mean_latency_s",
    "mean_tokens",
)


@dataclass(frozen=True)
class CandidateResult:
    role: TaskRole
    profile: str
    metrics: dict[str, float | None]
    errors: dict[str, str]

    def sort_key(self) -> tuple[float, float, float, float, float]:
        m = self.metrics
        return (
            -(m.get("top1_accuracy") or 0.0),
            -(m.get("top3_accuracy") or 0.0),
            -(m.get("citation_validity") or 0.0),
            m.get("mean_latency_s") or 0.0,
            m.get("mean_tokens") or 0.0,
        )


@dataclass(frozen=True)
class ModelSelection:
    suite: str
    results: tuple[CandidateResult, ...]

    def winners(self) -> dict[TaskRole, str]:
        best: dict[TaskRole, CandidateResult] = {}
        for result in self.results:
            if result.errors:
                continue
            current = best.get(result.role)
            if current is None or result.sort_key() < current.sort_key():
                best[result.role] = result
        return {role: r.profile for role, r in best.items()}

    def to_json(self) -> dict[str, object]:
        return {
            "suite": self.suite,
            "winners": {role.value: name for role, name in self.winners().items()},
            "candidates": [
                {
                    "role": r.role.value,
                    "profile": r.profile,
                    "metrics": {k: r.metrics.get(k) for k in SELECTION_METRICS},
                    "errors": r.errors,
                }
                for r in self.results
            ],
        }

    def summary(self) -> str:
        lines = [f"# Model selection on suite {self.suite}", ""]
        lines.append("| Role | Profile | " + " | ".join(SELECTION_METRICS) + " | Winner |")
        lines.append("|---|---|" + "---|" * len(SELECTION_METRICS) + "---|")
        winners = self.winners()
        for r in self.results:
            values = " | ".join(
                "n/a" if r.metrics.get(k) is None else f"{r.metrics.get(k):.4g}"
                for k in SELECTION_METRICS
            )
            won = "yes" if winners.get(r.role) == r.profile else ""
            note = f" (errors: {len(r.errors)})" if r.errors else ""
            lines.append(f"| {r.role.value} | {r.profile}{note} | {values} | {won} |")
        return "\n".join(lines) + "\n"


def load_candidates(path: Path) -> dict[TaskRole, tuple[str, ...]]:
    data: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    roles: object = data.get("roles") if isinstance(data, dict) else None  # pyright: ignore[reportUnknownMemberType, reportUnknownVariableType]
    if not isinstance(roles, dict) or not roles:
        msg = f"{path}: expected 'roles: {{<role>: [<profile>, ...]}}'"
        raise ValueError(msg)
    result: dict[TaskRole, tuple[str, ...]] = {}
    for role, profiles in roles.items():  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(profiles, list) or not profiles:
            msg = f"{path}: role {role!r} needs a non-empty list of profiles"
            raise ValueError(msg)
        result[TaskRole(str(role))] = tuple(str(p) for p in profiles)  # pyright: ignore[reportUnknownVariableType, reportUnknownArgumentType]
    return result


async def run_model_selection(
    *,
    candidates_file: Path,
    suite: str,
    suite_dir: Path,
    cases: Sequence[LoadedCase],
    runner: CaseRunner,
) -> ModelSelection:
    overrides = load_overrides(suite_dir)
    results: list[CandidateResult] = []
    for role, profiles in load_candidates(candidates_file).items():
        for profile in profiles:
            config = RunnerConfig({role: profile})
            scores: list[CaseScore] = []
            errors: dict[str, str] = {}
            for case in cases:
                try:
                    outcome = await runner.run(case, config)
                except (OSError, ValueError) as exc:
                    errors[case.case.id] = type(exc).__name__
                    continue
                scores.append(score_case(case.case, outcome, overrides.get(case.case.id)))
            results.append(CandidateResult(role, profile, aggregate(scores), errors))
    return ModelSelection(suite=suite, results=tuple(results))


def write_selection_report(selection: ModelSelection, report_dir: Path) -> Path:
    """``model-selection-<suite>-<UTC stamp>.json`` and ``.md``; returns the JSON path."""
    report_dir.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    stem = f"model-selection-{selection.suite}-{stamp}"
    json_path = report_dir / f"{stem}.json"
    json_path.write_text(json.dumps(selection.to_json(), indent=2) + "\n", encoding="utf-8")
    (report_dir / f"{stem}.md").write_text(selection.summary(), encoding="utf-8")
    return json_path
