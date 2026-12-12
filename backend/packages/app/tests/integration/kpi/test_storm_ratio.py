"""T132a: the SC-009 storm ratio and the assist-gate figures of `KpiQueries` (SC-009, FR-044, R24).

Storms (`roottrail.kpi.storm.window` 10 min, `.min-notifications` 20): a 10-minute window is a
storm window when the alerts of onboarded services first received in it carry at least 20
notifications; an alert's repeat notifications count in the window where it was first received.
The ratio is the investigations opened (not `NOT_INVESTIGATED`) for alerts first received in storm
windows ÷ the notifications of those alerts, per service and overall; null without storms.

Assist gate (`ShadowAccuracySource`): top-1 accuracy and graded count over the service's RCAs
first delivered in `SHADOW` mode within the look-back, latest verdict per investigation,
`excluded_from_accuracy` skipped.
"""

from datetime import timedelta
from decimal import Decimal
from typing import TYPE_CHECKING, Any

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_domain.model import ServiceScope
from roottrail_knowledge.kpi import KpiPeriod, KpiQueries, StormDefinition

if TYPE_CHECKING:
    from roottrail_domain.ports import ShadowAccuracySource

pytestmark = pytest.mark.integration

M = timedelta(minutes=1)
D = timedelta(days=1)


async def test_storm_windows_and_ratio(seeder: Any, app_engine: AsyncEngine) -> None:
    month = seeder.random_month()
    w1 = seeder.month_start(month) + D  # window starts are multiples of 10 min since 2000-01-01
    w2 = w1 + 60 * M
    w3 = w1 + 120 * M
    s1, _ = seeder.service("team-a")
    s2, _ = seeder.service("team-b")
    quiet, _ = seeder.service("team-a")

    # W1: 15 notifications of service 1 (two investigations) + 4 of a capped group and 2
    # rate-limited ones of service 2 = 21 -> a storm.
    first = seeder.investigation(s1, w1)
    second = seeder.investigation(s1, w1 + M)
    for n in range(5):
        seeder.alert(s1, first if n < 3 else second, w1 + n * M, notifications=3)
    capped = seeder.investigation(
        s2, w1, status="NOT_INVESTIGATED", reason="CAPPED", verification=None
    )
    seeder.alert(s2, capped, w1 + 2 * M, disposition="CAPPED", notifications=4)
    seeder.alert(s2, None, w1 + 3 * M, disposition="RATE_LIMITED", membership=None, notifications=2)

    # W2: 19 notifications -> no storm.
    calm = seeder.investigation(s1, w2)
    seeder.alert(s1, calm, w2, notifications=19)

    # W3: one alert first received at 9 min with 20 notifications (its repeats arrive in the next
    # window, but count here) -> a storm; the next window holds nothing of its own.
    late = seeder.investigation(s1, w3 + 9 * M)
    seeder.alert(s1, late, w3 + 9 * M, notifications=20)

    # Another service with alerts only outside storm windows.
    quiet_run = seeder.investigation(quiet, w2 + 30 * M)
    seeder.alert(quiet, quiet_run, w2 + 30 * M, notifications=1)

    queries = KpiQueries(
        app_engine, StormDefinition(window=timedelta(minutes=10), min_notifications=20)
    )
    report = await queries.report(
        KpiPeriod.month(month),
        ServiceScope(service_ids=frozenset({s1, s2, quiet})),
        as_of=seeder.month_start(seeder.next_month(month)),
    )

    one = report.per_service[s1]
    assert (one.storm_windows, one.storm_notifications, one.storm_investigations) == (2, 35, 3)
    assert one.storm_investigation_ratio == pytest.approx(3 / 35)
    two = report.per_service[s2]
    assert (two.storm_windows, two.storm_notifications, two.storm_investigations) == (1, 6, 0)
    assert two.storm_investigation_ratio == pytest.approx(0.0)
    assert report.per_service[quiet].storm_windows == 0
    assert report.per_service[quiet].storm_investigation_ratio is None
    overall = report.overall
    assert (overall.storm_windows, overall.storm_notifications) == (2, 41)
    assert overall.storm_investigations == 3
    assert overall.storm_investigation_ratio == pytest.approx(3 / 41)

    # A higher threshold leaves only the 21-notification window.
    strict = KpiQueries(app_engine, StormDefinition(min_notifications=21))
    assert (
        await strict.report(
            KpiPeriod.month(month),
            ServiceScope(service_ids=frozenset({s1, s2})),
            as_of=seeder.month_start(seeder.next_month(month)),
        )
    ).overall.storm_windows == 1


async def test_shadow_accuracy_for_the_assist_gate(seeder: Any, app_engine: AsyncEngine) -> None:
    as_of = seeder.month_start(seeder.random_month())
    service, _ = seeder.service("team-a")

    def rca(
        delivered_ago: timedelta, *, mode: str = "SHADOW", verification: str = "VERIFIED"
    ) -> Any:
        run = seeder.investigation(service, as_of - delivered_ago - M, verification=verification)
        seeder.delivery(run, as_of - delivered_ago, mode=mode)
        return run

    correct = rca(10 * D)
    seeder.grade(correct, as_of - 9 * D, "CORRECT")
    changed = rca(20 * D)  # latest verdict wins
    seeder.grade(changed, as_of - 19 * D, "CORRECT")
    seeder.grade(changed, as_of - 18 * D, "WRONG")
    unverified = rca(5 * D, verification="UNVERIFIED_KILL_SWITCH")  # excluded from accuracy
    seeder.grade(unverified, as_of - 4 * D, "CORRECT")
    assist = rca(5 * D, mode="ASSIST")  # not delivered in shadow mode
    seeder.grade(assist, as_of - 4 * D, "CORRECT")
    old = rca(100 * D)  # outside a 90-day look-back
    seeder.grade(old, as_of - 99 * D, "CORRECT")
    rca(3 * D)  # ungraded
    rated_only = rca(3 * D)  # a usefulness rating is not a grade
    seeder.grade(rated_only, as_of - 2 * D, None, usefulness="USEFUL")
    later = rca(30 * D)  # first delivered in shadow; a later ASSIST amendment does not move it
    seeder.delivery(later, as_of - 2 * D, version=2, mode="ASSIST")
    seeder.grade(later, as_of - 29 * D, "WRONG")

    source: ShadowAccuracySource = KpiQueries(app_engine)

    figures = await source.shadow_accuracy(service, 90, as_of)
    assert figures.service_id == service
    assert figures.graded_count == 3
    assert figures.top1_accuracy == pytest.approx(Decimal(1) / 3)
    assert figures.lookback_days == 90
    assert figures.as_of == as_of

    wider = await source.shadow_accuracy(service, 120, as_of)
    assert wider.graded_count == 4
    assert wider.top1_accuracy == Decimal("0.5")

    nothing = await source.shadow_accuracy(service, 1, as_of)
    assert nothing.graded_count == 0
    assert nothing.top1_accuracy is None
