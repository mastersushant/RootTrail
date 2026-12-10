"""Command line entry point `roottrail-eval`.

The suites (`run --suite synthetic|pilot|memory-promotion`) are registered by T095/T096 and later
tasks; until then the command only prints its usage.
"""

import argparse
from collections.abc import Sequence


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="roottrail-eval",
        description="RootTrail RCA evaluation harness (replay benchmark and release gate).",
    )
    parser.add_subparsers(dest="command", metavar="COMMAND")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    if args.command is None:
        parser.print_help()
        return 2
    return 0  # pragma: no cover - no subcommands registered yet
