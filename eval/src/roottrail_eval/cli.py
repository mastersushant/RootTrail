"""Command line entry point ``roottrail-eval`` (research R17).

    roottrail-eval run --suite synthetic --report [DIR]
    roottrail-eval run --suite synthetic --candidates profiles.yaml --report
    roottrail-eval run --suite pilot                      (in-cluster pilot suite, T175)
    roottrail-eval run --suite pilot --release 1.6.0      (per-release gate, T175d)
    roottrail-eval run --suite memory-promotion           (memory promotion gate, T175b)

Exit codes: 0 gate passed or waived (or no baseline), 1 regression without a valid waiver or a
case that could not be replayed, 2 usage error.
"""

import argparse
import asyncio
import os
import sys
from collections.abc import Sequence
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Final

from sqlalchemy.ext.asyncio import create_async_engine

from roottrail_domain.model import BenchmarkRunStatus
from roottrail_eval.cluster import EvalSettings, cluster_suite
from roottrail_eval.gate import BASELINES_ROOT, GateStatus
from roottrail_eval.harness import run_suite
from roottrail_eval.memory_promotion_suite_runner import exit_code as promotion_exit_code
from roottrail_eval.memory_promotion_suite_runner import run_memory_promotion
from roottrail_eval.memory_regression import load_fixture, seed_cases
from roottrail_eval.model_selection_runner import run_model_selection, write_selection_report
from roottrail_eval.release_gate_runner import run_release_gate
from roottrail_eval.report import write_report
from roottrail_eval.runners import CaseRunner, RecordedOutcomeRunner, RunnerConfig
from roottrail_eval.suite import CASES_ROOT, load_suite

__all__ = ["build_parser", "main"]

DEFAULT_REPORT_DIR: Final = Path("reports/eval")
RUNNERS: Final[dict[str, type[RecordedOutcomeRunner]]] = {"recorded": RecordedOutcomeRunner}
PILOT_SUITE: Final = "pilot"
MEMORY_PROMOTION_SUITE: Final = "memory-promotion"
CLUSTER_SUITES: Final = frozenset({PILOT_SUITE, MEMORY_PROMOTION_SUITE})
"""Suites stored in Postgres (`benchmark_case`), run in-cluster; the others are directories."""


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="roottrail-eval",
        description="RootTrail RCA evaluation harness (replay benchmark and release gate).",
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    run = commands.add_parser("run", help="replay a suite, score it and gate it")
    run.add_argument("--suite", required=True, help="suite name (directory under eval/cases)")
    run.add_argument("--cases-dir", type=Path, default=None, help="default: eval/cases/<suite>")
    run.add_argument(
        "--report",
        nargs="?",
        type=Path,
        const=DEFAULT_REPORT_DIR,
        default=None,
        help=f"write JSON + Markdown reports (default directory {DEFAULT_REPORT_DIR})",
    )
    run.add_argument(
        "--baseline", type=Path, default=None, help="default: eval/baselines/<suite>.json"
    )
    run.add_argument("--waivers-dir", type=Path, default=BASELINES_ROOT / "waivers")
    run.add_argument(
        "--release",
        default=None,
        help=(
            "release whose waiver applies (default $ROOTTRAIL_RELEASE or 'dev'); with "
            "--suite pilot: run the release gate for this release (T175d)"
        ),
    )
    run.add_argument("--runner", choices=sorted(RUNNERS), default="recorded")
    run.add_argument(
        "--candidates",
        type=Path,
        default=None,
        help="model-per-role selection: YAML of candidate profiles per role (T096a)",
    )
    run.add_argument("--today", type=date.fromisoformat, default=None, help=argparse.SUPPRESS)
    seed = commands.add_parser(
        "seed", help="insert a committed fixture's pilot cases into benchmark_case (T174)"
    )
    seed.add_argument("fixture", choices=["memory-regression"])
    return parser


async def _seed(args: argparse.Namespace) -> int:
    del args  # one fixture so far: memory-regression (quickstart V19 d)
    fixture = load_fixture()
    engine = create_async_engine(EvalSettings().require_db_url())
    try:
        count = await seed_cases(engine, fixture.cases)
    finally:
        await engine.dispose()
    print(f"seeded {count} memory-regression cases; misleading grade: {fixture.misleading_grade}")  # noqa: T201 - CLI output
    return 0


def _release(args: argparse.Namespace) -> str:
    release: str | None = args.release
    return release or os.environ.get("ROOTTRAIL_RELEASE", "dev")


async def _run_cluster(args: argparse.Namespace) -> int:
    """The in-cluster suites over `benchmark_case` (T175, T175b, T175d)."""
    settings = EvalSettings()
    if args.suite == MEMORY_PROMOTION_SUITE:
        outcome = await run_memory_promotion(settings, _release(args))
        print(f"memory promotion: {outcome.decision.value} batch={outcome.batch_id}")  # noqa: T201 - CLI output
        return promotion_exit_code(outcome)
    if args.release is not None:
        decision = await run_release_gate(settings, args.release)
        print(f"release gate {args.release}: {decision.gate.value} run={decision.run.id}")  # noqa: T201 - CLI output
        return 0 if decision.passed else 1
    async with cluster_suite(settings, _release(args)) as suite:
        record = await suite.runner.run_pilot()
    for name, value in record.metrics.items():
        print(f"{name}: {value}")  # noqa: T201 - CLI output
    print(f"run {record.id}: {record.status.value} {record.failure_reason or ''}".rstrip())  # noqa: T201 - CLI output
    return 0 if record.status is BenchmarkRunStatus.COMPLETED else 1


async def _run(args: argparse.Namespace) -> int:
    if args.suite in CLUSTER_SUITES:
        return await _run_cluster(args)
    suite_dir: Path = args.cases_dir or CASES_ROOT / args.suite
    cases = load_suite(suite_dir)
    runner: CaseRunner = RUNNERS[args.runner]()
    today: date = args.today or datetime.now(UTC).date()
    baseline: Path = args.baseline or BASELINES_ROOT / f"{args.suite}.json"
    if args.candidates is not None:
        selection = await run_model_selection(
            candidates_file=args.candidates,
            suite=args.suite,
            suite_dir=suite_dir,
            cases=cases,
            runner=runner,
        )
        if args.report is not None:
            print(f"report: {write_selection_report(selection, args.report)}")  # noqa: T201 - CLI output
        print(selection.summary())  # noqa: T201 - CLI output
        return 0
    run = await run_suite(
        suite=args.suite,
        suite_dir=suite_dir,
        cases=cases,
        runner=runner,
        config=RunnerConfig(),
        baseline_path=baseline,
        waivers_dir=args.waivers_dir,
        release=_release(args),
        today=today,
    )
    if args.report is not None:
        json_path, md_path = write_report(run, args.report)
        print(f"report: {json_path} {md_path}")  # noqa: T201 - CLI output
    for name, value in run.metrics.items():
        print(f"{name}: {value}")  # noqa: T201 - CLI output
    print(f"gate: {run.gate.status.value}")  # noqa: T201 - CLI output
    for problem in run.gate.waiver_problems:
        print(f"waiver: {problem}", file=sys.stderr)  # noqa: T201 - CLI output
    for case_id, error in run.errors.items():
        print(f"case {case_id} failed: {error}", file=sys.stderr)  # noqa: T201 - CLI output
    failed = run.gate.status is GateStatus.FAILED or bool(run.errors)
    return 1 if failed else 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 2
    try:
        # psycopg async needs a selector event loop on Windows (local V19 runs)
        loop_factory = asyncio.SelectorEventLoop if sys.platform == "win32" else None
        work = _seed(args) if args.command == "seed" else _run(args)
        return asyncio.run(work, loop_factory=loop_factory)
    except (FileNotFoundError, ValueError) as exc:
        print(f"roottrail-eval: {exc}", file=sys.stderr)  # noqa: T201 - CLI output
        return 2


if __name__ == "__main__":
    sys.exit(main())
