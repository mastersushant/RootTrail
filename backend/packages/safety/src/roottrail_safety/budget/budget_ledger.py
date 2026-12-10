"""``BudgetLedger``: the only path to spend an investigation's budget (research R5, FR-016, FR-037).

Single owner (the worker running the investigation), in memory, on one event loop: every method is
synchronous, so check-and-update is atomic between ``await`` points even with parallel GATHER calls.

* Reserves: the verifier reserve (default 90 s + 12,000 tokens + 3 tool calls) and the report
  reserve (45 s + 8,000 tokens) are held back from PLAN, GATHER, REFINE and HYPOTHESIZE (and
  every other phase before VERIFY); VERIFY may spend the verifier reserve; REPORT and DELIVER the
  report reserve.
* Tokens: reserve-then-settle. ``reserve_tokens`` books ``prompt + max_tokens`` with ``max_tokens``
  clamped to what is left, so one response cannot overshoot; ``settle`` replaces the booking by the
  actual usage.
* Tool calls: counted before each connector call; refused when exhausted. The verifier's
  falsification tool calls are held back from every phase before VERIFY, so GATHER can never
  exhaust ``max_tool_calls`` and skip verification (FR-037).
* Wall clock: ``call_timeout`` = ``min(per-call timeout, deadline - now - reserves held back)``.
"""

import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from decimal import Decimal
from typing import Any

from roottrail_domain.clock import Clock
from roottrail_domain.model import BudgetLimits, ExhaustedLimit, TracePhase, Usage
from roottrail_safety.budget.budget_settings import BudgetSettings

__all__ = ["BudgetExhausted", "BudgetLedger", "TokenReservation"]

_REPORT_PHASES = frozenset({TracePhase.REPORT, TracePhase.DELIVER})


class BudgetExhausted(Exception):  # noqa: N818 - domain name used across the spec (R5)
    """A limit is exhausted; ``limit`` names it (``Investigation.exhausted_limit``)."""

    def __init__(self, limit: ExhaustedLimit, phase: TracePhase) -> None:
        super().__init__(f"budget exhausted: {limit.value} in {phase.value}")
        self.limit = limit
        self.phase = phase


@dataclass(frozen=True, slots=True)
class TokenReservation:
    id: uuid.UUID
    phase: TracePhase
    prompt_tokens: int
    max_tokens: int
    """The clamped completion limit to send to the model."""

    @property
    def booked(self) -> int:
        return self.prompt_tokens + self.max_tokens


class BudgetLedger:
    def __init__(
        self,
        limits: BudgetLimits,
        settings: BudgetSettings,
        clock: Clock,
        *,
        started_at: datetime | None = None,
    ) -> None:
        settings.check_limits(limits)
        self._limits = limits
        self._settings = settings
        self._clock = clock
        self._started_at = started_at or clock.now()
        self._deadline = self._started_at + timedelta(seconds=limits.wall_clock_s)
        self._tokens_in = 0
        self._tokens_out = 0
        self._tool_calls = 0
        self._rounds = 0
        self._cost = Decimal(0)
        self._open: dict[uuid.UUID, TokenReservation] = {}
        self._exhausted: ExhaustedLimit | None = None

    # -- reserves ----------------------------------------------------------------------------

    def _held_back_tokens(self, phase: TracePhase) -> int:
        if phase in _REPORT_PHASES:
            return 0
        if phase is TracePhase.VERIFY:
            return self._settings.report_reserve_tokens
        return self._settings.report_reserve_tokens + self._settings.verifier_reserve_tokens

    def _held_back_tool_calls(self, phase: TracePhase) -> int:
        if phase in _REPORT_PHASES or phase is TracePhase.VERIFY:
            return 0
        return self._settings.verifier_reserve_tool_calls

    def _held_back_seconds(self, phase: TracePhase) -> int:
        if phase in _REPORT_PHASES:
            return 0
        if phase is TracePhase.VERIFY:
            return self._settings.report_reserve_seconds
        return self._settings.report_reserve_seconds + self._settings.verifier_reserve_seconds

    # -- tokens ------------------------------------------------------------------------------

    @property
    def tokens_used(self) -> int:
        return self._tokens_in + self._tokens_out

    @property
    def tokens_booked(self) -> int:
        return sum(r.booked for r in self._open.values())

    def tokens_available(self, phase: TracePhase) -> int:
        free = self._limits.max_tokens - self.tokens_used - self.tokens_booked
        return max(0, free - self._held_back_tokens(phase))

    def reserve_tokens(
        self, phase: TracePhase, prompt_tokens: int, max_tokens: int
    ) -> TokenReservation:
        """Book ``prompt + max_tokens`` (clamped); raise ``BudgetExhausted(TOKENS)`` when even the
        prompt plus one completion token does not fit."""
        if prompt_tokens < 0 or max_tokens < 1:
            msg = "prompt_tokens >= 0 and max_tokens >= 1"
            raise ValueError(msg)
        available = self.tokens_available(phase)
        if available < prompt_tokens + 1:
            raise self._exhaust(ExhaustedLimit.TOKENS, phase)
        reservation = TokenReservation(
            id=uuid.uuid4(),
            phase=phase,
            prompt_tokens=prompt_tokens,
            max_tokens=min(max_tokens, available - prompt_tokens),
        )
        self._open[reservation.id] = reservation
        return reservation

    def settle(
        self,
        reservation: TokenReservation,
        *,
        tokens_in: int,
        tokens_out: int,
        cost_units: Decimal = Decimal(0),
    ) -> None:
        """Replace the booking by the actual usage reported by the model endpoint."""
        if self._open.pop(reservation.id, None) is None:
            msg = "unknown or already settled reservation"
            raise ValueError(msg)
        self._tokens_in += max(0, tokens_in)
        self._tokens_out += max(0, tokens_out)
        self._cost += cost_units

    def release(self, reservation: TokenReservation) -> None:
        """Drop a booking whose call never happened (e.g. refused before sending)."""
        self._open.pop(reservation.id, None)

    # -- tool calls and rounds ---------------------------------------------------------------

    def tool_calls_available(self, phase: TracePhase) -> int:
        free = self._limits.max_tool_calls - self._tool_calls
        return max(0, free - self._held_back_tool_calls(phase))

    def reserve_tool_call(self, phase: TracePhase) -> None:
        if self.tool_calls_available(phase) < 1:
            raise self._exhaust(ExhaustedLimit.TOOL_CALLS, phase)
        self.remaining(phase)  # the wall clock must allow a call, too
        self._tool_calls += 1

    def start_round(self) -> bool:
        """``False`` once ``max_rounds`` rounds have run (the loop then stops refining)."""
        if self._rounds >= self._limits.max_rounds:
            return False
        self._rounds += 1
        return True

    # -- wall clock --------------------------------------------------------------------------

    @property
    def deadline(self) -> datetime:
        return self._deadline

    def phase_deadline(self, phase: TracePhase) -> datetime:
        return self._deadline - timedelta(seconds=self._held_back_seconds(phase))

    def remaining(self, phase: TracePhase) -> timedelta:
        """Time ``phase`` may still spend; raises ``BudgetExhausted(WALL_CLOCK)`` at zero."""
        left = self.phase_deadline(phase) - self._clock.now()
        if left <= timedelta(0):
            raise self._exhaust(ExhaustedLimit.WALL_CLOCK, phase)
        return left

    def call_timeout(self, phase: TracePhase, per_call: timedelta) -> timedelta:
        return min(per_call, self.remaining(phase))

    # -- accounting --------------------------------------------------------------------------

    @property
    def exhausted_limit(self) -> ExhaustedLimit | None:
        return self._exhausted

    def _exhaust(self, limit: ExhaustedLimit, phase: TracePhase) -> BudgetExhausted:
        if self._exhausted is None:
            self._exhausted = limit
        return BudgetExhausted(limit, phase)

    def usage(self) -> Usage:
        """``Investigation.usage``, checkpointed per step."""
        elapsed = self._clock.now() - self._started_at
        return Usage(
            wall_clock_ms=max(0, int(elapsed.total_seconds() * 1000)),
            tokens_in=self._tokens_in,
            tokens_out=self._tokens_out,
            tool_calls=self._tool_calls,
            rounds=self._rounds,
            cost_units=self._cost,
        )

    def snapshot(self) -> dict[str, Any]:
        """``Investigation.budget_snapshot``: the limits and reserves in force at start."""
        return {
            "wallClockS": self._limits.wall_clock_s,
            "maxTokens": self._limits.max_tokens,
            "maxToolCalls": self._limits.max_tool_calls,
            "maxRounds": self._limits.max_rounds,
            "verifierReserve": {
                "seconds": self._settings.verifier_reserve_seconds,
                "tokens": self._settings.verifier_reserve_tokens,
                "toolCalls": self._settings.verifier_reserve_tool_calls,
            },
            "reportReserve": {
                "seconds": self._settings.report_reserve_seconds,
                "tokens": self._settings.report_reserve_tokens,
            },
            "startedAt": self._started_at.isoformat(),
        }
