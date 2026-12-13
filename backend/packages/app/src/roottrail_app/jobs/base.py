"""The `Job` type of the one-shot commands (`roottrail-worker job <name>`)."""

import argparse
import re
from collections.abc import Callable
from dataclasses import dataclass
from datetime import timedelta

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


_OFFSET_PART = re.compile(r"([+-]?)(\d+)([ywdhms])")
_OFFSET_UNITS = {"y": 365 * 86400, "w": 7 * 86400, "d": 86400, "h": 3600, "m": 60, "s": 1}


def parse_clock_offset(value: str) -> timedelta:
    """`--clock-offset` values such as `+1d1h`, `+366d`, `+7y+31d` or `-2h` (`y` = 365 days)."""
    text = value.strip()
    parts = list(_OFFSET_PART.finditer(text))
    if not text or not parts or "".join(p.group(0) for p in parts) != text:
        msg = f"expected an offset such as +1d1h, got {value!r}"
        raise argparse.ArgumentTypeError(msg)
    seconds = 0
    sign = 1
    for part in parts:
        if part.group(1):
            sign = -1 if part.group(1) == "-" else 1
        seconds += sign * int(part.group(2)) * _OFFSET_UNITS[part.group(3)]
    return timedelta(seconds=seconds)
