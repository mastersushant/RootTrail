"""One-shot commands run as `roottrail-worker job <name>`.

`migrate` (Helm migration Job) and `content-audit` (content-audit CronJob), and for dev, test and
operator use `retention`, `kpi-snapshot` and `assist-waiver-expiry`, register a `Job` in `JOBS` in
the tasks that implement them (T025, T186a, ...).
"""

import argparse
from collections.abc import Callable, Mapping
from dataclasses import dataclass

from roottrail_app.config import Settings


@dataclass(frozen=True, slots=True)
class Job:
    """A one-shot command; `run` returns the process exit code."""

    name: str
    help: str
    run: Callable[[Settings, argparse.Namespace], int]
    configure: Callable[[argparse.ArgumentParser], None] | None = None
    dev_only_options: tuple[str, ...] = ()
    """Option destinations (e.g. `clock_offset`) only accepted when the profile is local or test."""


JOBS: Mapping[str, Job] = {}
