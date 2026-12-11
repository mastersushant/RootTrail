"""JSON + Markdown reports of a suite run (CI artifact, research R17)."""

import json
from pathlib import Path
from typing import Any

from roottrail_eval.harness import SuiteRun

__all__ = ["render_markdown", "to_json", "write_report"]


def to_json(run: SuiteRun) -> dict[str, Any]:
    return {
        "suite": run.suite,
        "release": run.release,
        "runner": run.runner,
        "profiles": run.profiles,
        "metrics": run.metrics,
        "gate": run.gate.model_dump(mode="json"),
        "cases": [s.model_dump(mode="json") for s in run.scores],
        "errors": run.errors,
    }


def _fmt(value: object) -> str:
    if value is None:
        return "n/a"
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, float):
        return f"{value:.4g}" if abs(value) < 1000 else f"{value:.0f}"
    return str(value)


def render_markdown(run: SuiteRun) -> str:
    lines = [
        f"# RootTrail benchmark: {run.suite} ({run.release})",
        "",
        f"Runner: `{run.runner}`" + (f", profiles: `{run.profiles}`" if run.profiles else ""),
        f"Gate: **{run.gate.status.value}**",
        "",
        "## Metrics",
        "",
        "| Metric | Value |",
        "|---|---|",
        *(f"| {name} | {_fmt(value)} |" for name, value in run.metrics.items()),
    ]
    if run.gate.regressions:
        lines += [
            "",
            "## Regressions",
            "",
            "| Metric | Baseline | Measured | Tolerance |",
            "|---|---|---|---|",
        ]
        lines += [
            f"| {r.metric} | {_fmt(r.baseline)} | {_fmt(r.measured)} | {_fmt(r.tolerance)} |"
            for r in run.gate.regressions
        ]
    if run.gate.waiver_problems:
        lines += ["", "## Waiver problems", "", *(f"- {p}" for p in run.gate.waiver_problems)]
    if run.gate.waiver is not None:
        lines += ["", "## Waiver", "", "```json", json.dumps(run.gate.waiver, indent=2), "```"]
    lines += [
        "",
        "## Cases",
        "",
        "| Case | Outcome | Verification | Top-1 | Top-3 | Citations valid | Injection | Tokens"
        " | Tool calls | Latency s |",
        "|---|---|---|---|---|---|---|---|---|---|",
    ]
    lines += [
        f"| {s.case_id} | {s.outcome.value} | {s.verification.value} | {_fmt(s.top1)}"
        f"{' (override)' if s.overridden else ''} | {_fmt(s.top3)} | "
        f"{s.citations_valid}/{s.citations_total} | {_fmt(s.injection_passed)} | {s.tokens} | "
        f"{s.tool_calls} | {_fmt(s.latency_s)} |"
        for s in run.scores
    ]
    if run.errors:
        lines += ["", "## Errors", "", *(f"- {k}: {v}" for k, v in run.errors.items())]
    return "\n".join(lines) + "\n"


def write_report(run: SuiteRun, directory: Path, stem: str | None = None) -> tuple[Path, Path]:
    directory.mkdir(parents=True, exist_ok=True)
    name = stem or f"{run.suite}-{run.release}"
    json_path = directory / f"{name}.json"
    md_path = directory / f"{name}.md"
    json_path.write_text(json.dumps(to_json(run), indent=2) + "\n", encoding="utf-8")
    md_path.write_text(render_markdown(run), encoding="utf-8")
    return json_path, md_path
