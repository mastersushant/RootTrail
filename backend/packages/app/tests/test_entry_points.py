"""T007: API app builds, worker scheduler stops on request, dev-only job options are gated."""

import argparse
import asyncio
from datetime import timedelta

import pytest

from roottrail_app.api_main import create_app
from roottrail_app.config import Settings
from roottrail_app.jobs import Job
from roottrail_app.worker.scheduler import ScheduledTask, run_scheduler
from roottrail_app.worker_main import build_parser, run_job


def test_api_app_has_no_external_docs() -> None:
    app = create_app()
    assert app.docs_url is None
    assert app.redoc_url is None


async def test_scheduler_runs_tasks_until_stopped() -> None:
    stop = asyncio.Event()
    runs = 0

    async def tick() -> None:
        nonlocal runs
        runs += 1
        if runs == 3:
            stop.set()

    task = ScheduledTask(name="tick", interval=timedelta(milliseconds=1), run=tick)
    await asyncio.wait_for(run_scheduler([task], stop), timeout=5)
    assert runs == 3


def _clock_job() -> Job:
    def configure(parser: argparse.ArgumentParser) -> None:
        parser.add_argument("--clock-offset")

    return Job(
        name="clock",
        help="test job",
        run=lambda _settings, _args: 0,
        configure=configure,
        dev_only_options=("clock_offset",),
    )


@pytest.mark.parametrize(("profile", "expected"), [("test", 0), ("pilot", 2)])
def test_dev_only_options_need_local_or_test_profile(
    monkeypatch: pytest.MonkeyPatch, profile: str, expected: int
) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", profile)
    job = _clock_job()
    args = build_parser({job.name: job}).parse_args(["job", "clock", "--clock-offset", "P1D"])
    assert run_job(job, Settings(), args) == expected


def test_unknown_job_is_rejected() -> None:
    with pytest.raises(SystemExit):
        build_parser({}).parse_args(["job", "nope"])
