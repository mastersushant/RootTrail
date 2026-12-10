"""Per-service redaction settings (data-model.md ``Service.redaction_profile``)."""

import re
from enum import StrEnum
from typing import Annotated, Self

from pydantic import BaseModel, ConfigDict, Field, model_validator

from roottrail_safety.redaction.pii_detectors import NATIONAL_ID_RULES

__all__ = ["IpMode", "RedactionProfile"]


class IpMode(StrEnum):
    PSEUDONYMISE = "PSEUDONYMISE"  # default: IPs are often diagnostic
    MASK = "MASK"


class RedactionProfile(BaseModel):
    """Extra denied keys and locale PII rules on top of the built-in pipeline.

    A profile can only add redaction, never remove built-in rules.
    """

    model_config = ConfigDict(frozen=True, extra="forbid")

    extra_denied_keys: tuple[Annotated[str, Field(min_length=1, max_length=200)], ...] = ()
    """Regular expressions (case-insensitive, full match) of further denied field names."""
    national_id_rules: tuple[str, ...] = ()
    """Enabled locale national-id rules, e.g. ``nl.bsn``, ``de.idnr``."""
    env_allow_list: tuple[Annotated[str, Field(pattern=r"^[A-Za-z_][A-Za-z0-9_]*$")], ...] = ()
    """Pod ``env`` names whose values stay visible (all others are masked)."""
    ip_mode: IpMode = IpMode.PSEUDONYMISE

    @model_validator(mode="after")
    def _valid(self) -> Self:
        for expression in self.extra_denied_keys:
            try:
                re.compile(expression)
            except re.error:
                msg = "extra_denied_keys holds an invalid regular expression"
                raise ValueError(msg) from None
        unknown = [r for r in self.national_id_rules if r not in NATIONAL_ID_RULES]
        if unknown:
            msg = f"unknown national id rules: {sorted(unknown)}"
            raise ValueError(msg)
        return self
