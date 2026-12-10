"""Normalised alert severity with its queue rank (research R4: critical=1 ... unknown=5)."""

from enum import StrEnum, unique
from typing import Final


@unique
class Severity(StrEnum):
    """Normalised `Alert.severity`; `rank` is `Alert.severity_rank` / `Investigation.severity_rank`.

    A lower rank is more severe and is dequeued first.
    """

    CRITICAL = "CRITICAL"
    HIGH = "HIGH"
    WARNING = "WARNING"
    INFO = "INFO"
    UNKNOWN = "UNKNOWN"

    @property
    def rank(self) -> int:
        return _RANKS[self]

    @classmethod
    def from_rank(cls, rank: int) -> "Severity":
        for severity, severity_rank in _RANKS.items():
            if severity_rank == rank:
                return severity
        msg = f"unknown severity rank {rank}"
        raise ValueError(msg)

    @classmethod
    def normalise(cls, raw: str | None) -> "Severity":
        """Map a source severity label (`critical`, `high`, `error`, `warning`, `info`) to a value.

        Anything else (missing, empty, `sev1`, `p2`, ...) is `UNKNOWN`.
        """
        if raw is None:
            return cls.UNKNOWN
        return _ALIASES.get(raw.strip().lower(), cls.UNKNOWN)


_RANKS: Final[dict[Severity, int]] = {
    Severity.CRITICAL: 1,
    Severity.HIGH: 2,
    Severity.WARNING: 3,
    Severity.INFO: 4,
    Severity.UNKNOWN: 5,
}
_ALIASES: Final[dict[str, Severity]] = {
    "critical": Severity.CRITICAL,
    "high": Severity.HIGH,
    "error": Severity.HIGH,
    "warning": Severity.WARNING,
    "info": Severity.INFO,
}
