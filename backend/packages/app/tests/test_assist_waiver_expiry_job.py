"""T150b: `roottrail-worker job assist-waiver-expiry [--clock-offset]` and its scheduling."""

import argparse
from datetime import timedelta

import pytest

from roottrail_app.config import Settings
from roottrail_app.jobs import JOBS
from roottrail_app.jobs.assist_waiver_expiry import (
    ASSIST_WAIVER_EXPIRY_INTERVAL,
    ASSIST_WAIVER_EXPIRY_TASK_NAME,
)
from roottrail_app.jobs.base import parse_clock_offset
from roottrail_app.worker_main import build_parser, run_job


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("+1d1h", timedelta(days=1, hours=1)),
        ("+366d", timedelta(days=366)),
        ("+7y+31d", timedelta(days=7 * 365 + 31)),
        ("-2h", timedelta(hours=-2)),
        ("90m", timedelta(minutes=90)),
    ],
)
def test_clock_offsets(text: str, expected: timedelta) -> None:
    assert parse_clock_offset(text) == expected


@pytest.mark.parametrize("text", ["", "1x", "P1D", "+1d junk", "d"])
def test_bad_clock_offsets(text: str) -> None:
    with pytest.raises(argparse.ArgumentTypeError):
        parse_clock_offset(text)


def test_the_job_is_registered_and_runs_every_5_minutes_in_the_worker() -> None:
    job = JOBS["assist-waiver-expiry"]
    assert job.dev_only_options == ("clock_offset",)
    assert ASSIST_WAIVER_EXPIRY_TASK_NAME == "assist-waiver-expiry"
    assert timedelta(minutes=5) == ASSIST_WAIVER_EXPIRY_INTERVAL
    args = build_parser(JOBS).parse_args(["job", "assist-waiver-expiry", "--clock-offset", "+1d1h"])
    assert args.clock_offset == timedelta(days=1, hours=1)


def test_the_clock_offset_is_refused_outside_local_and_test(
    capsys: pytest.CaptureFixture[str],
) -> None:
    job = JOBS["assist-waiver-expiry"]
    args = build_parser(JOBS).parse_args(["job", "assist-waiver-expiry", "--clock-offset", "+1d"])
    pilot = Settings.model_validate({"ROOTTRAIL_PROFILE": "pilot"})
    assert run_job(job, pilot, args) == 2
    assert "only allowed" in capsys.readouterr().err
