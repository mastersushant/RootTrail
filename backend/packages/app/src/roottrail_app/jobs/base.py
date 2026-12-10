"""The `Job` type of the one-shot commands (`roottrail-worker job <name>`)."""

import argparse
from collections.abc import Callable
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
