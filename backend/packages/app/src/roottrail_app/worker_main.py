"""`roottrail-worker`: the asyncio worker process, and `roottrail-worker job <name>` one-shot jobs.

Without arguments the worker runs until SIGINT/SIGTERM. Migrations never run from the API or the
worker process; only `roottrail-worker job migrate` (the Helm migration Job) applies them.
"""

import argparse
import asyncio
import contextlib
import os
import signal
import sys
from collections.abc import Mapping, Sequence

from roottrail_app.config import Settings
from roottrail_app.jobs import JOBS, Job
from roottrail_app.observability.logging import configure_logging
from roottrail_app.observability.telemetry import configure_telemetry, install_global_telemetry
from roottrail_app.worker.runtime import WorkerRuntime

SERVICE_NAME = "roottrail-worker"


def event_loop_factory() -> type[asyncio.AbstractEventLoop] | None:
    """psycopg's async mode cannot use the Windows default `ProactorEventLoop` (local runs)."""
    return asyncio.SelectorEventLoop if sys.platform == "win32" else None


def build_parser(jobs: Mapping[str, Job]) -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="roottrail-worker",
        description="RootTrail worker: investigation queue, worker calls and scheduled tasks.",
    )
    commands = parser.add_subparsers(dest="command", metavar="COMMAND")
    job_parser = commands.add_parser("job", help="run a one-shot job and exit")
    job_commands = job_parser.add_subparsers(dest="job", metavar="JOB", required=True)
    for job in jobs.values():
        sub = job_commands.add_parser(job.name, help=job.help)
        if job.configure is not None:
            job.configure(sub)
    return parser


def _install_stop_handlers(stop: asyncio.Event) -> None:
    loop = asyncio.get_running_loop()
    for sig in (signal.SIGINT, signal.SIGTERM):
        try:
            loop.add_signal_handler(sig, stop.set)
        except NotImplementedError:  # Windows event loops; Ctrl+C still raises KeyboardInterrupt
            return


async def run_worker(settings: Settings) -> None:
    """Run the worker until SIGINT/SIGTERM: scheduler, worker-call executor, health/metrics."""
    stop = asyncio.Event()
    _install_stop_handlers(stop)
    telemetry = configure_telemetry(
        os.environ.get("OTEL_SERVICE_NAME", SERVICE_NAME), settings.observability
    )
    install_global_telemetry(telemetry)
    try:
        await WorkerRuntime.build(settings, telemetry=telemetry).run(stop)
    finally:
        telemetry.shutdown()


def run_job(job: Job, settings: Settings, args: argparse.Namespace) -> int:
    for option in job.dev_only_options:
        if getattr(args, option, None) is not None and not settings.profile.allows_dev_overrides:
            flag = "--" + option.replace("_", "-")
            print(  # noqa: T201 - CLI error output
                f"roottrail-worker: {flag} is only allowed with ROOTTRAIL_PROFILE local or test",
                file=sys.stderr,
            )
            return 2
    return job.run(settings, args)


def main(argv: Sequence[str] | None = None) -> int:
    args = build_parser(JOBS).parse_args(argv)
    configure_logging()
    settings = Settings()  # pyright: ignore[reportCallIssue] - fields come from the environment
    if args.command == "job":
        return run_job(JOBS[args.job], settings, args)
    with contextlib.suppress(KeyboardInterrupt):
        asyncio.run(run_worker(settings), loop_factory=event_loop_factory())
    return 0


if __name__ == "__main__":
    sys.exit(main())
