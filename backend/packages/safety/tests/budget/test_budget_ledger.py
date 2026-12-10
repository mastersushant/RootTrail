"""BudgetLedger (FR-016, FR-037, R5): reserve-then-settle, clamping, tool calls, deadlines, and
reserves that PLAN/GATHER/REFINE/HYPOTHESIZE can never consume."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest

from roottrail_domain.clock import FixedClock
from roottrail_domain.model import BudgetLimits, ExhaustedLimit, TracePhase
from roottrail_safety.budget import BudgetExhausted, BudgetLedger, BudgetSettings

START = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
SETTINGS = BudgetSettings()
MAIN_PHASES = (TracePhase.PLAN, TracePhase.GATHER, TracePhase.REFINE, TracePhase.HYPOTHESIZE)


def _ledger(
    *, seconds: int = 480, tokens: int = 50_000, tool_calls: int = 5, rounds: int = 3
) -> tuple[BudgetLedger, FixedClock]:
    clock = FixedClock(START)
    limits = BudgetLimits(
        wall_clock_s=seconds, max_tokens=tokens, max_tool_calls=tool_calls, max_rounds=rounds
    )
    return BudgetLedger(limits, SETTINGS, clock), clock


def test_defaults_and_minimums() -> None:
    assert (SETTINGS.verifier_reserve_seconds, SETTINGS.verifier_reserve_tokens) == (90, 12_000)
    assert (SETTINGS.report_reserve_seconds, SETTINGS.report_reserve_tokens) == (45, 8_000)
    assert SETTINGS.verifier_reserve_tool_calls == 3
    assert SETTINGS.minimum_seconds == 180
    assert SETTINGS.minimum_tokens == 30_000
    assert SETTINGS.minimum_tool_calls == 4
    with pytest.raises(ValueError, match="budget_max_tokens"):
        _ledger(tokens=29_999)
    with pytest.raises(ValueError, match="budget_wall_clock_s"):
        _ledger(seconds=179)
    with pytest.raises(ValueError, match="budget_max_tool_calls"):
        _ledger(tool_calls=3)


def test_reserve_then_settle() -> None:
    ledger, _ = _ledger()
    reservation = ledger.reserve_tokens(TracePhase.PLAN, prompt_tokens=1_000, max_tokens=2_000)
    assert ledger.tokens_booked == 3_000
    assert ledger.tokens_available(TracePhase.PLAN) == 50_000 - 20_000 - 3_000
    ledger.settle(reservation, tokens_in=1_000, tokens_out=500, cost_units=Decimal("1.5"))
    assert ledger.tokens_booked == 0
    assert ledger.tokens_used == 1_500
    usage = ledger.usage()
    assert (usage.tokens_in, usage.tokens_out, usage.cost_units) == (1_000, 500, Decimal("1.5"))
    with pytest.raises(ValueError, match="settled"):
        ledger.settle(reservation, tokens_in=1, tokens_out=1)


def test_max_tokens_is_clamped_to_the_remaining_budget() -> None:
    ledger, _ = _ledger(tokens=30_000)  # 10,000 free for the main phases
    reservation = ledger.reserve_tokens(TracePhase.GATHER, prompt_tokens=4_000, max_tokens=50_000)
    assert reservation.max_tokens == 6_000
    assert ledger.tokens_available(TracePhase.GATHER) == 0
    with pytest.raises(BudgetExhausted) as raised:
        ledger.reserve_tokens(TracePhase.GATHER, prompt_tokens=0, max_tokens=1)
    assert raised.value.limit is ExhaustedLimit.TOKENS
    assert ledger.exhausted_limit is ExhaustedLimit.TOKENS


@pytest.mark.parametrize("phase", MAIN_PHASES)
def test_reserves_never_consumable_by_main_phases(phase: TracePhase) -> None:
    ledger, _ = _ledger(tokens=30_000)
    reservation = ledger.reserve_tokens(phase, prompt_tokens=9_000, max_tokens=100_000)
    ledger.settle(reservation, tokens_in=9_000, tokens_out=reservation.max_tokens)
    with pytest.raises(BudgetExhausted):
        ledger.reserve_tokens(phase, prompt_tokens=1, max_tokens=1)
    # The verifier reserve is still there for VERIFY, the report reserve for REPORT.
    verify = ledger.reserve_tokens(TracePhase.VERIFY, prompt_tokens=2_000, max_tokens=100_000)
    assert verify.booked == 12_000
    ledger.settle(verify, tokens_in=2_000, tokens_out=10_000)
    with pytest.raises(BudgetExhausted):
        ledger.reserve_tokens(TracePhase.VERIFY, prompt_tokens=1, max_tokens=1)
    report = ledger.reserve_tokens(TracePhase.REPORT, prompt_tokens=3_000, max_tokens=100_000)
    assert report.booked == 8_000


@pytest.mark.parametrize("phase", MAIN_PHASES)
def test_wall_clock_reserves_never_consumable_by_main_phases(phase: TracePhase) -> None:
    ledger, clock = _ledger(seconds=480)
    assert ledger.remaining(phase) == timedelta(seconds=480 - 135)
    clock.advance(timedelta(seconds=480 - 135))
    with pytest.raises(BudgetExhausted) as raised:
        ledger.remaining(phase)
    assert raised.value.limit is ExhaustedLimit.WALL_CLOCK
    assert ledger.remaining(TracePhase.VERIFY) == timedelta(seconds=90)
    clock.advance(timedelta(seconds=90))
    with pytest.raises(BudgetExhausted):
        ledger.remaining(TracePhase.VERIFY)
    assert ledger.remaining(TracePhase.REPORT) == timedelta(seconds=45)


def test_call_timeout_is_bounded_by_the_deadline() -> None:
    ledger, clock = _ledger(seconds=480)
    assert ledger.call_timeout(TracePhase.GATHER, timedelta(seconds=30)) == timedelta(seconds=30)
    clock.advance(timedelta(seconds=335))
    assert ledger.call_timeout(TracePhase.GATHER, timedelta(seconds=30)) == timedelta(seconds=10)
    clock.advance(timedelta(seconds=10))
    with pytest.raises(BudgetExhausted):
        ledger.call_timeout(TracePhase.GATHER, timedelta(seconds=30))


def test_tool_call_exhaustion() -> None:
    ledger, _ = _ledger(tool_calls=5)
    ledger.reserve_tool_call(TracePhase.GATHER)
    ledger.reserve_tool_call(TracePhase.REFINE)
    with pytest.raises(BudgetExhausted) as raised:
        ledger.reserve_tool_call(TracePhase.GATHER)
    assert raised.value.limit is ExhaustedLimit.TOOL_CALLS
    assert ledger.usage().tool_calls == 2
    for _ in range(3):
        ledger.reserve_tool_call(TracePhase.VERIFY)
    with pytest.raises(BudgetExhausted) as raised:
        ledger.reserve_tool_call(TracePhase.VERIFY)
    assert raised.value.limit is ExhaustedLimit.TOOL_CALLS
    assert ledger.usage().tool_calls == 5


@pytest.mark.parametrize("phase", MAIN_PHASES)
def test_verifier_tool_call_reserve_never_consumable_by_main_phases(phase: TracePhase) -> None:
    """R5: the verifier reserve includes its falsification tool calls (FR-037), so GATHER can
    never exhaust ``max_tool_calls`` before VERIFY."""
    ledger, _ = _ledger(tool_calls=4)
    assert ledger.tool_calls_available(phase) == 1
    ledger.reserve_tool_call(phase)
    with pytest.raises(BudgetExhausted) as raised:
        ledger.reserve_tool_call(phase)
    assert raised.value.limit is ExhaustedLimit.TOOL_CALLS
    assert ledger.tool_calls_available(TracePhase.VERIFY) == 3
    for _ in range(3):
        ledger.reserve_tool_call(TracePhase.VERIFY)
    assert ledger.tool_calls_available(TracePhase.REPORT) == 0


def test_rounds_and_snapshot() -> None:
    ledger, _ = _ledger(rounds=2)
    assert ledger.start_round()
    assert ledger.start_round()
    assert not ledger.start_round()
    snapshot = ledger.snapshot()
    assert snapshot["verifierReserve"] == {"seconds": 90, "tokens": 12_000, "toolCalls": 3}
    assert snapshot["reportReserve"] == {"seconds": 45, "tokens": 8_000}
