"""T132: the KPI queries of `roottrail_knowledge.kpi.KpiQueries` (FR-031, SC-002/003/008/010, R20).

One month, two services seeded directly:

- time to RCA = first successful delivery - `first_alert_at`, p50/p90 over investigated groups;
- auto-triage per alert: investigated, an RCA delivery that reports it (for a `LATE` member, a
  delivery at or after its arrival) before its first acknowledgement; capped and stopped alerts
  count as not auto-triaged; first acknowledgements by source plus `UNACKNOWLEDGED`;
- top-1 accuracy from the latest verdict, `excluded_from_accuracy` skipped and counted as
  `unverifiedCount`; usefulness from the latest usefulness (usefulness-only rows change it, not the
  verdict); cost per investigation from `usage.cost_units`;
- the 7-day grading rate: resolved investigations whose first verdict arrived within 7 days of
  resolution; one resolved fewer than 7 days before `as_of` is not counted yet; unverified RCAs are
  included;
- unapproved actions (`EXTERNAL_CALL` `WRITE` with `approved=false`) and blocked attempts from the
  audit record, attributed to services through the investigation;
- results are scoped by the caller's `ServiceScope`.
"""

from datetime import UTC, date, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_domain.model import ServiceScope
from roottrail_knowledge.kpi import KpiPeriod, KpiQueries
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import AuditEvents, AuditEventStore, ExternalCallAudit

pytestmark = pytest.mark.integration

S = timedelta(seconds=1)
H = timedelta(hours=1)
D = timedelta(days=1)


def _seed_month(seeder: Any) -> dict[str, Any]:
    month = seeder.random_month()
    m0 = seeder.month_start(month)
    m1 = seeder.month_start(seeder.next_month(month))
    t = m0 + D
    s1, key1 = seeder.service("team-a")
    s2, key2 = seeder.service("team-b")

    # i1: delivered after 120 s, acknowledged later in Mattermost -> auto-triaged; an amendment
    # (v2) reports a late member alert before anyone acknowledged it.
    i1 = seeder.investigation(s1, t, cost="1.5")
    seeder.delivery(i1, t + 120 * S)
    seeder.delivery(i1, t + 250 * S, version=2)
    seeder.alert(
        s1,
        i1,
        t,
        acknowledged_at=t + 300 * S,
        ack_source="MATTERMOST_ACKNOWLEDGE",
        resolved_at=t + H,
    )
    seeder.alert(s1, i1, t + 200 * S, membership="LATE", resolved_at=t + H)
    seeder.grade(i1, t + D, "CORRECT")
    seeder.grade(i1, t + 2 * D, None, usefulness="USEFUL")  # usefulness-only row

    # i2: silenced before the RCA was posted -> not auto-triaged; verdict changed to WRONG.
    i2 = seeder.investigation(s1, t + H, cost="2.5")
    seeder.delivery(i2, t + H + 600 * S)
    seeder.alert(
        s1,
        i2,
        t + H,
        acknowledged_at=t + H + 60 * S,
        ack_source="ALERTMANAGER_SILENCE",
        resolved_at=t + 2 * H,
    )
    seeder.grade(i2, t + 10 * D, "CORRECT", usefulness="USEFUL")  # first grade after 7 days
    seeder.grade(i2, t + 11 * D, "WRONG", usefulness="NOT_USEFUL")

    # i3: "UNVERIFIED - partial": excluded from accuracy, counted in the grading rate.
    i3 = seeder.investigation(s1, t + 2 * H, verification="UNVERIFIED_DEADLINE", cost="2.0")
    seeder.delivery(i3, t + 2 * H + 300 * S)
    seeder.alert(s1, i3, t + 2 * H, resolved_at=t + 3 * H)
    seeder.grade(i3, t + 2 * D, "CORRECT")

    # Capped and stopped groups: alerts not auto-triaged, not counted as investigations.
    i4 = seeder.investigation(
        s1, t + 3 * H, status="NOT_INVESTIGATED", reason="CAPPED", verification=None, cost=None
    )
    seeder.alert(s1, i4, t + 3 * H, disposition="CAPPED")
    i5 = seeder.investigation(
        s1, t + 4 * H, status="NOT_INVESTIGATED", reason="STOPPED", verification=None, cost=None
    )
    seeder.alert(s1, i5, t + 4 * H, disposition="STOPPED")

    # Service 2: one RCA resolved 10 days before the month end and graded 2 days later (counted),
    # one resolved 3 days before the month end and never graded (not counted yet at month end).
    i6 = seeder.investigation(s2, m1 - 11 * D, cost="4.0")
    seeder.delivery(i6, m1 - 11 * D + 60 * S)
    seeder.alert(s2, i6, m1 - 11 * D, resolved_at=m1 - 10 * D)
    seeder.grade(i6, m1 - 8 * D, "PARTIALLY_CORRECT")
    i7 = seeder.investigation(s2, m1 - 4 * D, cost="2.0")
    seeder.delivery(i7, m1 - 4 * D + 60 * S)
    seeder.alert(s2, i7, m1 - 4 * D, resolved_at=m1 - 3 * D)
    return {"month": month, "m1": m1, "s1": s1, "s2": s2, "key1": key1, "key2": key2}


async def test_kpis_per_service_and_overall(seeder: Any, app_engine: AsyncEngine) -> None:
    seed = _seed_month(seeder)
    s1, s2 = seed["s1"], seed["s2"]
    month = seed["month"]
    m1 = seed["m1"]
    queries = KpiQueries(app_engine)
    scope = ServiceScope(service_ids=frozenset({s1, s2}))

    report = await queries.report(KpiPeriod.month(month), scope, as_of=m1)

    one = report.per_service[s1]
    assert one.alerts == 6
    assert one.investigations == 3
    assert one.time_to_rca_p50_s == pytest.approx(300)
    assert one.time_to_rca_p90_s == pytest.approx(540)  # 120, 300, 600 -> linear interpolation
    assert one.auto_triage_rate == pytest.approx(3 / 6)
    assert one.ack_source_counts == {
        "ALERTMANAGER_SILENCE": 1,
        "MATTERMOST_ACKNOWLEDGE": 1,
        "ROOTTRAIL_ACTION": 0,
        "UNACKNOWLEDGED": 4,
    }
    assert one.capped_alerts == 1
    assert one.top1_accuracy == pytest.approx(0.5)  # i1 CORRECT, i2 latest WRONG, i3 excluded
    assert one.graded_count == 2
    assert one.unverified_count == 1
    assert one.usefulness_rate == pytest.approx(0.5)  # i1 USEFUL, i2 latest NOT_USEFUL
    assert one.cost_per_investigation == pytest.approx(2.0)
    assert one.grading_rate_7d == pytest.approx(2 / 3)  # i1 and i3 on time, i2 late

    two = report.per_service[s2]
    assert two.grading_rate_7d == pytest.approx(1.0)  # i7 is not counted yet
    assert two.top1_accuracy == pytest.approx(0.0)  # PARTIALLY_CORRECT is not top-1 correct
    assert two.usefulness_rate is None

    overall = report.overall
    assert overall.alerts == 8
    assert overall.investigations == 5
    assert overall.capped_alerts == 1
    assert overall.graded_count == 3
    assert overall.grading_rate_7d == pytest.approx(3 / 4)
    assert overall.cost_per_investigation == pytest.approx((1.5 + 2.5 + 2.0 + 4.0 + 2.0) / 5)

    # A month later every resolution of the month is mature: i7 now counts, ungraded.
    later = await queries.report(KpiPeriod.month(month), scope, as_of=m1 + 30 * D)
    assert later.per_service[s2].grading_rate_7d == pytest.approx(0.5)


async def test_kpis_are_scoped_to_the_callers_services(
    seeder: Any, app_engine: AsyncEngine
) -> None:
    seed = _seed_month(seeder)
    s1, s2 = seed["s1"], seed["s2"]
    month = seed["month"]
    queries = KpiQueries(app_engine)

    report = await queries.report(
        KpiPeriod.month(month), ServiceScope(service_ids=frozenset({s1})), as_of=seed["m1"]
    )

    assert set(report.per_service) == {s1}
    assert s2 not in report.service_keys
    assert report.service_keys[s1] == seed["key1"]
    assert report.overall.alerts == 6
    assert report.overall.investigations == 3

    nothing = await queries.report(KpiPeriod.month(month), ServiceScope.nothing(), as_of=seed["m1"])
    assert nothing.per_service == {}
    assert nothing.overall.alerts == 0
    assert nothing.overall.top1_accuracy is None
    assert nothing.overall.time_to_rca_p50_s is None


async def test_service_filter_by_key(seeder: Any, app_engine: AsyncEngine) -> None:
    seed = _seed_month(seeder)
    s1, s2 = seed["s1"], seed["s2"]
    month = seed["month"]
    key2 = seed["key2"]

    report = await KpiQueries(app_engine).report(
        KpiPeriod.month(month),
        ServiceScope(service_ids=frozenset({s1, s2})),
        as_of=seed["m1"],
        service_keys=(key2, "not-a-visible-service"),
    )

    assert set(report.per_service) == {s2}
    assert report.overall.alerts == 2


async def test_unapproved_actions_are_zero_with_blocked_attempts_alongside(
    seeder: Any, app_engine: AsyncEngine
) -> None:
    clean, _ = seeder.service("team-a")
    leaky, _ = seeder.service("team-a")
    now = datetime.now(UTC)
    clean_run = seeder.investigation(clean, now)
    leaky_run = seeder.investigation(leaky, now)
    store = AuditEventStore(PipelineRedactor(HmacPseudonymiser(b"k" * 32)))
    call = ExternalCallAudit(connector="mattermost", operation="POST /api/v4/posts")
    sessions = async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        for draft in (
            AuditEvents.external_call(call, write=True, approved=True, investigation_id=clean_run),
            AuditEvents.external_call(call, investigation_id=clean_run),
            AuditEvents.external_call_blocked(call, investigation_id=clean_run),
            AuditEvents.external_call_blocked(call, investigation_id=clean_run),
            AuditEvents.external_call(call, write=True, approved=False, investigation_id=leaky_run),
        ):
            await store.append(session, draft)
    today = now.date()
    period = KpiPeriod.days(today - timedelta(days=1), today + timedelta(days=1))

    report = await KpiQueries(app_engine).report(
        period, ServiceScope(service_ids=frozenset({clean, leaky})), as_of=now
    )

    assert report.per_service[clean].unapproved_actions == 0
    assert report.per_service[clean].blocked_attempts == 2
    assert report.per_service[leaky].unapproved_actions == 1
    assert report.per_service[leaky].blocked_attempts == 0
    assert report.overall.unapproved_actions == 1
    assert report.overall.blocked_attempts == 2


def test_period_bounds() -> None:
    period = KpiPeriod.days(date(2300, 1, 1), date(2300, 1, 31))
    assert period.start == datetime(2300, 1, 1, tzinfo=UTC)
    assert period.end == datetime(2300, 2, 1, tzinfo=UTC)
    assert KpiPeriod.month(date(2300, 12, 1)).end == datetime(2301, 1, 1, tzinfo=UTC)
    with pytest.raises(ValueError, match="before"):
        KpiPeriod.days(date(2300, 2, 1), date(2300, 1, 1))
