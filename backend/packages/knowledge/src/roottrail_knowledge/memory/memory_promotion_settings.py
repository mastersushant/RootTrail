"""`roottrail.memory.promotion.*`: the memory promotion gate (FR-042, research R22, T175b).

- `schedule`: cron of the `roottrail-memory-promotion` CronJob, default daily `0 2 * * *`; at most
  hourly, so the minute field must be one fixed minute.
- `tolerance`: 0.0-0.05; a drop larger than this on top-1, top-3, citation validity or injection
  pass rate (candidate against baseline) is a regression.
- `evaluation-timeout`: 1-24 hours, default 6 hours; an `EVALUATING` batch whose run has not
  finished by then (Job killed, pod lost) is treated as a failed run by the worker's bookkeeping:
  nothing is promoted and its entries move to the `OPEN` batch.

They live here, not in `roottrail_app.config`, because the `roottrail-eval` CronJob reads them too
and never imports `roottrail_app`. The app's `Settings.memory` embeds `MemorySettings`.
"""

import re
from datetime import timedelta
from decimal import Decimal
from typing import Final

from pydantic import BaseModel, ConfigDict, Field, field_validator

__all__ = ["MemoryPromotionSettings", "MemorySettings"]

_CRON_FIELD: Final = re.compile(r"^[0-9A-Za-z*/,\-?]+$")
_FIXED_MINUTE: Final = re.compile(r"^[0-9]{1,2}$")


class MemoryPromotionSettings(BaseModel):
    """`roottrail.memory.promotion.*`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    schedule: str = "0 2 * * *"
    tolerance: Decimal = Field(default=Decimal("0.0"), ge=Decimal(0), le=Decimal("0.05"))
    evaluation_timeout: timedelta = Field(
        default=timedelta(hours=6), ge=timedelta(hours=1), le=timedelta(hours=24)
    )

    @field_validator("schedule")
    @classmethod
    def _at_most_hourly(cls, value: str) -> str:
        fields = value.split()
        if len(fields) != 5 or not all(_CRON_FIELD.match(f) for f in fields):
            msg = "a five-field cron expression is required"
            raise ValueError(msg)
        minute = fields[0]
        if not _FIXED_MINUTE.match(minute) or int(minute) > 59:
            msg = "the promotion runs at most hourly: the minute field must be one fixed minute"
            raise ValueError(msg)
        return " ".join(fields)


class MemorySettings(BaseModel):
    """`roottrail.memory.*`."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    promotion: MemoryPromotionSettings = MemoryPromotionSettings()
