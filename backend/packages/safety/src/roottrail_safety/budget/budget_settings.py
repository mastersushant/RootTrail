"""Budget reserves (``roottrail.budget.*``) and the per-service minimums derived from them (FR-016,
FR-037, research R5). ``roottrail_app.config`` fills ``BudgetSettings`` from the settings keys
``roottrail.budget.verifier-reserve.seconds`` / ``.tokens`` / ``.tool-calls`` and
``roottrail.budget.report-reserve.seconds`` / ``.tokens``.

R5's verifier reserve includes "the verifier's falsification tool calls" but names no number;
``verifier_reserve_tool_calls`` defaults to 3 (one falsification query per top hypothesis, at most
three hypotheses reach VERIFY), to be tuned with the seconds/tokens from the benchmark's p95 VERIFY
cost. R5 gives the report reserve no tool calls (REPORT and DELIVER make no connector calls)."""

from typing import Annotated, Final

from pydantic import BaseModel, ConfigDict, Field

from roottrail_domain.model import BudgetLimits

__all__ = [
    "MAIN_PHASE_MIN_SECONDS",
    "MAIN_PHASE_MIN_TOKENS",
    "MAIN_PHASE_MIN_TOOL_CALLS",
    "BudgetSettings",
]

MAIN_PHASE_MIN_SECONDS: Final = 45
"""Seconds left for PLAN..HYPOTHESIZE above the reserves (product owner 2026-12-10)."""
MAIN_PHASE_MIN_TOKENS: Final = 10_000
MAIN_PHASE_MIN_TOOL_CALLS: Final = 1
"""At least one GATHER tool call above the verifier's reserved tool calls."""


class BudgetSettings(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")

    verifier_reserve_seconds: Annotated[int, Field(gt=0)] = 90
    verifier_reserve_tokens: Annotated[int, Field(gt=0)] = 12_000
    report_reserve_seconds: Annotated[int, Field(gt=0)] = 45
    report_reserve_tokens: Annotated[int, Field(gt=0)] = 8_000
    verifier_reserve_tool_calls: Annotated[int, Field(gt=0)] = 3
    """``roottrail.budget.verifier-reserve.tool-calls`` (R5 gives no number; default 3)."""

    @property
    def minimum_seconds(self) -> int:
        """``roottrail.budget.minimum.seconds``: floor of every ``Service.budget_wall_clock_s``."""
        return self.verifier_reserve_seconds + self.report_reserve_seconds + MAIN_PHASE_MIN_SECONDS

    @property
    def minimum_tokens(self) -> int:
        """``roottrail.budget.minimum.tokens``: the floor of every ``Service.budget_max_tokens``."""
        return self.verifier_reserve_tokens + self.report_reserve_tokens + MAIN_PHASE_MIN_TOKENS

    @property
    def minimum_tool_calls(self) -> int:
        """The floor of every ``Service.budget_max_tool_calls``."""
        return self.verifier_reserve_tool_calls + MAIN_PHASE_MIN_TOOL_CALLS

    def check_limits(self, limits: BudgetLimits) -> None:
        """Raise ``ValueError`` when a service budget leaves the reserves no room (onboarding and
        every update)."""
        if limits.wall_clock_s < self.minimum_seconds:
            msg = f"budget_wall_clock_s must be at least {self.minimum_seconds}"
            raise ValueError(msg)
        if limits.max_tokens < self.minimum_tokens:
            msg = f"budget_max_tokens must be at least {self.minimum_tokens}"
            raise ValueError(msg)
        if limits.max_tool_calls < self.minimum_tool_calls:
            msg = f"budget_max_tool_calls must be at least {self.minimum_tool_calls}"
            raise ValueError(msg)
