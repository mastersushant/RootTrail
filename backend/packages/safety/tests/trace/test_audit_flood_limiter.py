"""``AuditFloodLimiter``: bounded rejection auditing (security review H1a, M2)."""

from datetime import UTC, datetime, timedelta
from typing import Final

import pytest
from opentelemetry.sdk.metrics import MeterProvider
from opentelemetry.sdk.metrics.export import InMemoryMetricReader

from roottrail_domain.clock import FixedClock
from roottrail_domain.model import AuditAction
from roottrail_safety.trace import (
    AuditEvents,
    AuditFloodLimiter,
    FloodVerdict,
    RejectionFloodSummaryAudit,
)

T0: Final = datetime(2026, 12, 11, 9, 0, tzinfo=UTC)


def test_duplicates_and_cap_within_a_window_then_one_summary() -> None:
    clock = FixedClock(T0)
    reader = InMemoryMetricReader()
    limiter = AuditFloodLimiter(
        "test", cap=3, clock=clock, meter=MeterProvider(metric_readers=[reader]).get_meter("t")
    )
    verdicts = [limiter.admit(key).verdict for key in ("a", "a", "b", "c", "d", "e")]
    assert verdicts == [
        FloodVerdict.WRITE,
        FloodVerdict.DUPLICATE,
        FloodVerdict.WRITE,
        FloodVerdict.WRITE,
        FloodVerdict.CAPPED,
        FloodVerdict.CAPPED,
    ]
    assert limiter.tracked_keys == 3
    clock.set(T0 + timedelta(seconds=59))
    assert limiter.admit("f").summary is None  # same window
    clock.set(T0 + timedelta(minutes=1))
    decision = limiter.admit("a")
    assert decision.write
    assert decision.summary is not None
    assert (decision.summary.window_start, decision.summary.suppressed) == (T0, 3)
    assert limiter.admit("b").summary is None  # one summary per window
    data = reader.get_metrics_data()
    assert data is not None
    points = [
        point
        for rm in data.resource_metrics
        for sm in rm.scope_metrics
        for metric in sm.metrics
        if metric.name == "roottrail.audit.rejections_suppressed"
        for point in metric.data.data_points  # pyright: ignore[reportAttributeAccessIssue, reportUnknownMemberType, reportUnknownVariableType]
    ]
    assert sum(p.value for p in points) == 4  # pyright: ignore[reportUnknownMemberType, reportUnknownArgumentType]


def test_forget_lets_the_next_rejection_write_again() -> None:
    limiter = AuditFloodLimiter("test", cap=5, clock=FixedClock(T0))
    assert limiter.admit("k").write
    limiter.forget("k")
    assert limiter.admit("k").write


def test_summary_builder_accepts_only_rejection_actions() -> None:
    summary = RejectionFloodSummaryAudit(endpoint="/x", window_start=T0, suppressed=2)
    draft = AuditEvents.rejection_flood_summary(AuditAction.CALLBACK_REJECTED, summary)
    assert draft.after == summary
    with pytest.raises(ValueError, match="no rejection flood summary"):
        AuditEvents.rejection_flood_summary(AuditAction.KILL_SWITCH_ACTIVATED, summary)
