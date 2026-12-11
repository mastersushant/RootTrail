"""Command line entry point ``roottrail-eval`` (research R17).

    roottrail-eval run --suite synthetic --report [DIR]
    roottrail-eval run --suite synthetic --candidates profiles.yaml --report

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

from roottrail_eval.gate import BASELINES_ROOT, GateStatus
from roottrail_eval.harness import run_suite
from roottrail_eval.model_selection_runner import run_model_selection, write_selection_report
from roottrail_eval.report import write_report
from roottrail_eval.runners import CaseRunner, RecordedOutcomeRunner, RunnerConfig
from roottrail_eval.suite import CASES_ROOT, load_suite

__all__ = ["build_parser", "main"]

DEFAULT_REPORT_DIR: Final = Path("reports/eval")
RUNNERS: Final[dict[str, type[RecordedOutcomeRunner]]] = {"recorded": RecordedOutcomeRunner}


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
        default=os.environ.get("ROOTTRAIL_RELEASE", "dev"),
        help="release whose waiver applies (default $ROOTTRAIL_RELEASE or 'dev')",
    )
    run.add_argument("--runner", choices=sorted(RUNNERS), default="recorded")
    run.add_argument(
        "--candidates",
        type=Path,
        default=None,
        help="model-per-role selection: YAML of candidate profiles per role (T096a)",
    )
    run.add_argument("--today", type=date.fromisoformat, default=None, help=argparse.SUPPRESS)
    return parser


async def _run(args: argparse.Namespace) -> int:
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
        release=args.release,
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
        return asyncio.run(_run(args))
    except (FileNotFoundError, ValueError) as exc:
        print(f"roottrail-eval: {exc}", file=sys.stderr)  # noqa: T201 - CLI output
        return 2


if __name__ == "__main__":
    sys.exit(main())
