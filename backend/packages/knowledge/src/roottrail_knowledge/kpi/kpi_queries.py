"""`KpiQueries`: the FR-031 KPIs as SQL over stored data, and the assist-gate figures (R20, R24).

Read-only SQL as `roottrail_app`. Every figure is computed per service and overall (`GROUPING
SETS`) for a period `[start, end)`, restricted to a `ServiceScope` (the caller's visible services,
or everything for the monthly snapshots). Which rows belong to a period:

- **alerts** of onboarded services (`service_id` set, disposition not `NOT_ONBOARDED`) by
  `first_received_at`: `alerts`, `capped_alerts`, `auto_triage_rate`, `ack_source_counts` and the
  storm figures;
- **investigations** that were investigated (status not `NOT_INVESTIGATED`) by `group_opened_at`:
  `investigations`, time to RCA, `unverified_count`, cost, top-1 accuracy and usefulness;
- **resolved RCAs** by resolution time (the latest `ends_at` of the member alerts once all are
  resolved, FR-029): the 7-day grading rate;
- **audit events** by `occurred_at`, attributed to a service through `investigation_id`; with an
  unrestricted scope the overall counts also include events of no investigation.

Definitions (research R20, data-model.md KpiSnapshot):

- time to RCA = first successful delivery - `first_alert_at` (p50/p90, linear interpolation);
- an alert is auto-triaged when it was investigated and an RCA delivery that reports it (any
  delivery, or for a `LATE` member the first at or after its arrival) precedes its first
  acknowledgement (or it was never acknowledged); capped and stopped alerts are not;
- top-1 accuracy uses the latest row with a verdict per investigation and skips
  `excluded_from_accuracy`; `graded_count` is that denominator; usefulness uses the latest row
  with a usefulness rating;
- cost per investigation = mean `usage.cost_units` (missing = 0);
- unapproved actions = `EXTERNAL_CALL` `WRITE` with `approved = false`; blocked attempts =
  `EXTERNAL_CALL_BLOCKED`;
- the 7-day grading rate (SC-008) = share of resolved RCAs (outcome `RCA` or `PARTIAL_BUDGET`, at
  least one successful delivery) whose first verdict arrived within 7 days of resolution;
  resolutions fewer than 7 days before `as_of` are not counted yet; unverified RCAs are included;
- storms (SC-009): 10-minute windows (`roottrail.kpi.storm.window`, aligned to 2000-01-01 UTC)
  whose alerts carry at least `roottrail.kpi.storm.min-notifications` notifications, classified
  over all onboarded services; an alert's repeats count in the window where it was first
  received. Ratio = distinct investigations (not `NOT_INVESTIGATED`) of those alerts ÷ their
  notifications; null without storms.

`shadow_accuracy` implements the `ShadowAccuracySource` port for the assist gate (FR-044, T150a)
with the same top-1 definition over RCAs first delivered in `SHADOW` mode within the look-back.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import UTC, date, datetime, time, timedelta
from typing import TYPE_CHECKING, Any, Final
from uuid import UUID

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine

from roottrail_domain.model import ServiceScope, ShadowAccuracy

if TYPE_CHECKING:
    from decimal import Decimal

__all__ = [
    "ACK_SOURCES",
    "GRADING_WINDOW",
    "UNACKNOWLEDGED",
    "KpiPeriod",
    "KpiQueries",
    "KpiReport",
    "KpiSet",
    "StormDefinition",
]

ACK_SOURCES: Final = ("ALERTMANAGER_SILENCE", "MATTERMOST_ACKNOWLEDGE", "ROOTTRAIL_ACTION")
UNACKNOWLEDGED: Final = "UNACKNOWLEDGED"
GRADING_WINDOW: Final = timedelta(days=7)


@dataclass(frozen=True, slots=True)
class KpiPeriod:
    """A half-open period `[start, end)` of aware datetimes."""

    start: datetime
    end: datetime

    def __post_init__(self) -> None:
        if self.start.tzinfo is None or self.end.tzinfo is None:
            msg = "KPI periods use timezone-aware datetimes"
            raise ValueError(msg)
        if self.end <= self.start:
            msg = "the period start must be before its end"
            raise ValueError(msg)

    @classmethod
    def days(cls, first: date, last: date) -> "KpiPeriod":
        """The UTC days `first` to `last`, both included."""
        if last < first:
            msg = "the first day must not be after the last day (from must be before to)"
            raise ValueError(msg)
        return cls(
            datetime.combine(first, time(), UTC),
            datetime.combine(last + timedelta(days=1), time(), UTC),
        )

    @classmethod
    def month(cls, month: date) -> "KpiPeriod":
        """The UTC calendar month containing `month`."""
        first = month.replace(day=1)
        following = date(first.year + first.month // 12, first.month % 12 + 1, 1)
        return cls(datetime.combine(first, time(), UTC), datetime.combine(following, time(), UTC))


@dataclass(frozen=True, slots=True)
class StormDefinition:
    """`roottrail.kpi.storm.window` and `.min-notifications` (SC-009)."""

    window: timedelta = timedelta(minutes=10)
    min_notifications: int = 20

    def __post_init__(self) -> None:
        if self.window <= timedelta(0) or self.min_notifications < 1:
            msg = "a storm needs a positive window and at least one notification"
            raise ValueError(msg)


def _empty_ack_counts() -> dict[str, int]:
    return dict.fromkeys((*ACK_SOURCES, UNACKNOWLEDGED), 0)


@dataclass(frozen=True, slots=True)
class KpiSet:
    """The KPIs of one service or overall (data-model.md KpiSnapshot; openapi `KpiSet`)."""

    alerts: int = 0
    investigations: int = 0
    time_to_rca_p50_s: float | None = None
    time_to_rca_p90_s: float | None = None
    auto_triage_rate: float | None = None
    ack_source_counts: Mapping[str, int] = field(default_factory=_empty_ack_counts)
    top1_accuracy: float | None = None
    graded_count: int = 0
    unverified_count: int = 0
    capped_alerts: int = 0
    usefulness_rate: float | None = None
    cost_per_investigation: float | None = None
    unapproved_actions: int = 0
    blocked_attempts: int = 0
    grading_rate_7d: float | None = None
    storm_windows: int = 0
    storm_notifications: int = 0
    storm_investigations: int = 0
    storm_investigation_ratio: float | None = None

    def to_json(self) -> dict[str, Any]:
        """The openapi `KpiSet` object."""
        return {
            "alerts": self.alerts,
            "investigations": self.investigations,
            "timeToRcaP50Seconds": self.time_to_rca_p50_s,
            "timeToRcaP90Seconds": self.time_to_rca_p90_s,
            "autoTriageRate": self.auto_triage_rate,
            "firstAckBySource": dict(self.ack_source_counts),
            "top1Accuracy": self.top1_accuracy,
            "unverifiedCount": self.unverified_count,
            "cappedAlerts": self.capped_alerts,
            "gradedCount": self.graded_count,
            "usefulnessRate": self.usefulness_rate,
            "costPerInvestigation": self.cost_per_investigation,
            "unapprovedActions": self.unapproved_actions,
            "blockedAttempts": self.blocked_attempts,
            "gradingRateWithin7Days": self.grading_rate_7d,
            "stormWindows": self.storm_windows,
            "stormInvestigationRatio": self.storm_investigation_ratio,
        }


@dataclass(frozen=True, slots=True)
class KpiReport:
    """KPIs overall and per visible service (keyed by id; `service_keys` maps ids to keys)."""

    period: KpiPeriod
    overall: KpiSet
    per_service: Mapping[UUID, KpiSet]
    service_keys: Mapping[UUID, str]


# --- SQL ---------------------------------------------------------------------------------------
_SCOPE: Final = "(:all_services OR {col} = ANY(CAST(:service_ids AS uuid[])))"
_KEY = "CASE WHEN grouping({col}) = 1 THEN 'overall' ELSE CAST({col} AS text) END AS bucket"

_SERVICES = text(
    f"""
    SELECT id, key FROM roottrail.service s
     WHERE {_SCOPE.format(col="s.id")}
       AND (cardinality(CAST(:keys AS text[])) = 0 OR s.key = ANY(CAST(:keys AS text[])))
     ORDER BY s.key
    """  # noqa: S608 - constant fragments; values are bound parameters
)

_ONBOARDED_ALERTS: Final = (
    "a.service_id IS NOT NULL AND a.intake_disposition <> 'NOT_ONBOARDED' "
    "AND a.first_received_at >= :start AND a.first_received_at < :end"
)

_ALERT_KPIS = text(
    f"""
    WITH a AS (
        SELECT a.service_id, a.intake_disposition, a.acknowledged_at, a.ack_source,
               (SELECT min(d.delivered_at) FROM roottrail.delivery_attempt d
                 WHERE d.investigation_id = a.investigation_id AND d.status = 'DELIVERED'
                   AND (a.membership IS DISTINCT FROM 'LATE'
                        OR d.delivered_at >= a.first_received_at)) AS reported_at
          FROM roottrail.alert a
         WHERE {_ONBOARDED_ALERTS} AND {_SCOPE.format(col="a.service_id")}
    )
    SELECT {_KEY.format(col="service_id")},
           count(*) AS alerts,
           count(*) FILTER (WHERE intake_disposition = 'CAPPED') AS capped_alerts,
           count(*) FILTER (
               WHERE intake_disposition = 'INVESTIGATED' AND reported_at IS NOT NULL
                 AND (acknowledged_at IS NULL OR reported_at < acknowledged_at)
           ) AS auto_triaged,
           count(*) FILTER (WHERE ack_source = 'ALERTMANAGER_SILENCE') AS ack_silence,
           count(*) FILTER (WHERE ack_source = 'MATTERMOST_ACKNOWLEDGE') AS ack_mattermost,
           count(*) FILTER (WHERE ack_source = 'ROOTTRAIL_ACTION') AS ack_roottrail,
           count(*) FILTER (WHERE ack_source IS NULL) AS unacknowledged
      FROM a
     GROUP BY GROUPING SETS ((service_id), ())
    """  # noqa: S608 - constant fragments; values are bound parameters
)

_INVESTIGATIONS_IN_PERIOD: Final = (
    "i.status <> 'NOT_INVESTIGATED' AND i.group_opened_at >= :start AND i.group_opened_at < :end "
    "AND " + _SCOPE.format(col="i.service_id")
)
_FIRST_DELIVERY: Final = (
    "(SELECT min(d.delivered_at) FROM roottrail.delivery_attempt d "
    "WHERE d.investigation_id = i.id AND d.status = 'DELIVERED')"
)
_LATEST_VERDICT: Final = (
    "SELECT DISTINCT ON (g.investigation_id) g.investigation_id, g.top1_correct "
    "FROM roottrail.grade g JOIN {source} USING (investigation_id) "
    "WHERE g.verdict IS NOT NULL{extra} "
    "ORDER BY g.investigation_id, g.created_at DESC, g.id DESC"
)

_INVESTIGATION_KPIS = text(
    f"""
    WITH i AS (
        SELECT i.id AS investigation_id, i.service_id, i.excluded_from_accuracy,
               extract(epoch FROM {_FIRST_DELIVERY} - i.first_alert_at) AS ttr_s,
               coalesce(CAST(i.usage ->> 'cost_units' AS numeric), 0) AS cost
          FROM roottrail.investigation i
         WHERE {_INVESTIGATIONS_IN_PERIOD}
    ),
    v AS ({_LATEST_VERDICT.format(source="i", extra="")}),
    u AS (
        SELECT DISTINCT ON (g.investigation_id) g.investigation_id, g.usefulness
          FROM roottrail.grade g JOIN i USING (investigation_id)
         WHERE g.usefulness IS NOT NULL
         ORDER BY g.investigation_id, g.created_at DESC, g.id DESC
    )
    SELECT {_KEY.format(col="i.service_id")},
           count(*) AS investigations,
           percentile_cont(0.5) WITHIN GROUP (ORDER BY i.ttr_s) AS ttr_p50,
           percentile_cont(0.9) WITHIN GROUP (ORDER BY i.ttr_s) AS ttr_p90,
           count(*) FILTER (WHERE i.excluded_from_accuracy) AS unverified,
           avg(i.cost) AS cost,
           count(v.investigation_id) FILTER (WHERE NOT i.excluded_from_accuracy) AS graded,
           avg(CASE WHEN v.top1_correct THEN 1.0 ELSE 0.0 END)
               FILTER (WHERE v.investigation_id IS NOT NULL AND NOT i.excluded_from_accuracy)
               AS top1,
           avg(CASE WHEN u.usefulness = 'USEFUL' THEN 1.0 ELSE 0.0 END)
               FILTER (WHERE u.investigation_id IS NOT NULL) AS useful
      FROM i
      LEFT JOIN v ON v.investigation_id = i.investigation_id
      LEFT JOIN u ON u.investigation_id = i.investigation_id
     GROUP BY GROUPING SETS ((i.service_id), ())
    """  # noqa: S608 - constant fragments; values are bound parameters
)

_GRADING_RATE = text(
    f"""
    WITH r AS (
        SELECT i.id, i.service_id,
               (SELECT CASE WHEN bool_and(a.status = 'RESOLVED') THEN max(a.ends_at) END
                  FROM roottrail.alert a WHERE a.investigation_id = i.id) AS resolved_at
          FROM roottrail.investigation i
         WHERE i.outcome IN ('RCA', 'PARTIAL_BUDGET') AND i.group_opened_at < :end
           AND {_SCOPE.format(col="i.service_id")}
           AND EXISTS (SELECT 1 FROM roottrail.delivery_attempt d
                        WHERE d.investigation_id = i.id AND d.status = 'DELIVERED')
    ),
    x AS (
        SELECT r.service_id, r.resolved_at,
               (SELECT min(g.created_at) FROM roottrail.grade g
                 WHERE g.investigation_id = r.id AND g.verdict IS NOT NULL) AS first_graded_at
          FROM r
         WHERE r.resolved_at >= :start AND r.resolved_at < :end
           AND r.resolved_at + :grading_window <= :as_of
    )
    SELECT {_KEY.format(col="service_id")},
           count(*) AS resolved,
           count(*) FILTER (WHERE first_graded_at <= resolved_at + :grading_window) AS on_time
      FROM x
     GROUP BY GROUPING SETS ((service_id), ())
    """  # noqa: S608 - constant fragments; values are bound parameters
)

_AUDIT_KPIS = text(
    f"""
    SELECT {_KEY.format(col="i.service_id")},
           count(*) FILTER (
               WHERE e.action = 'EXTERNAL_CALL' AND e.classification = 'WRITE'
                 AND e.approved = false
           ) AS unapproved,
           count(*) FILTER (WHERE e.action = 'EXTERNAL_CALL_BLOCKED') AS blocked
      FROM roottrail.audit_event e
      LEFT JOIN roottrail.investigation i ON i.id = e.investigation_id
     WHERE e.action IN ('EXTERNAL_CALL', 'EXTERNAL_CALL_BLOCKED')
       AND e.occurred_at >= :start AND e.occurred_at < :end
       AND {_SCOPE.format(col="i.service_id")}
     GROUP BY GROUPING SETS ((i.service_id), ())
    """  # noqa: S608 - constant fragments; values are bound parameters
)

_STORM_KPIS = text(
    f"""
    WITH a AS (
        SELECT a.service_id, a.investigation_id, a.notification_count,
               date_bin(:window, a.first_received_at, TIMESTAMPTZ '2000-01-01 00:00:00+00') AS w
          FROM roottrail.alert a
         WHERE {_ONBOARDED_ALERTS}
    ),
    storm AS (SELECT w FROM a GROUP BY w HAVING sum(notification_count) >= :min_notifications),
    s AS (
        SELECT a.service_id, a.w, a.notification_count,
               CASE WHEN i.status <> 'NOT_INVESTIGATED' THEN i.id END AS investigation_id
          FROM a
          JOIN storm USING (w)
          LEFT JOIN roottrail.investigation i ON i.id = a.investigation_id
         WHERE {_SCOPE.format(col="a.service_id")}
    )
    SELECT {_KEY.format(col="service_id")},
           count(DISTINCT w) AS windows,
           sum(notification_count) AS notifications,
           count(DISTINCT investigation_id) AS investigations
      FROM s
     GROUP BY GROUPING SETS ((service_id), ())
    """  # noqa: S608 - constant fragments; values are bound parameters
)

_SHADOW_ACCURACY = text(
    f"""
    WITH first_delivery AS (
        SELECT DISTINCT ON (d.investigation_id) d.investigation_id, d.posting_mode_at_delivery,
               d.delivered_at
          FROM roottrail.delivery_attempt d
          JOIN roottrail.investigation i ON i.id = d.investigation_id
         WHERE i.service_id = :service_id AND NOT i.excluded_from_accuracy
           AND d.status = 'DELIVERED'
         ORDER BY d.investigation_id, d.delivered_at, d.id
    ),
    shadow AS (
        SELECT investigation_id FROM first_delivery
         WHERE posting_mode_at_delivery = 'SHADOW'
           AND delivered_at > :since AND delivered_at <= :as_of
    ),
    v AS ({_LATEST_VERDICT.format(source="shadow", extra=" AND g.created_at <= :as_of")})
    SELECT count(*) AS graded,
           avg(CASE WHEN top1_correct THEN 1 ELSE 0 END) AS top1
      FROM v
    """  # noqa: S608 - constant fragments; values are bound parameters
)


def _float(value: object) -> float | None:
    return None if value is None else float(value)  # pyright: ignore[reportArgumentType]


def _ratio(part: int, whole: int) -> float | None:
    return part / whole if whole else None


class KpiQueries:
    """The KPI queries; also the `ShadowAccuracySource` of the assist gate."""

    def __init__(self, engine: AsyncEngine, storm: StormDefinition | None = None) -> None:
        self._engine = engine
        self._storm = storm if storm is not None else StormDefinition()

    async def report(
        self,
        period: KpiPeriod,
        scope: ServiceScope,
        *,
        as_of: datetime,
        service_keys: Sequence[str] = (),
    ) -> KpiReport:
        """KPIs of `period` per service of `scope` (narrowed to `service_keys` if given) and
        overall across those services. `as_of` decides which resolutions are mature for the
        7-day grading rate (normally now)."""
        async with self._engine.connect() as conn:
            services = {
                row.id: row.key
                for row in await conn.execute(
                    _SERVICES,
                    {
                        "all_services": scope.all_services,
                        "service_ids": list(scope.service_ids),
                        "keys": list(service_keys),
                    },
                )
            }
            if not services:
                return KpiReport(period, KpiSet(), {}, {})
            narrowed = bool(service_keys) or not scope.all_services
            params: dict[str, Any] = {
                "all_services": not narrowed,
                "service_ids": list(services),
                "start": period.start,
                "end": period.end,
                "as_of": as_of,
                "grading_window": GRADING_WINDOW,
                "window": self._storm.window,
                "min_notifications": self._storm.min_notifications,
            }
            sets: dict[str, KpiSet] = {
                "overall": KpiSet(),
                **{str(sid): KpiSet() for sid in services},
            }
            await self._merge(conn, sets, _ALERT_KPIS, params, _alert_fields)
            await self._merge(conn, sets, _INVESTIGATION_KPIS, params, _investigation_fields)
            await self._merge(conn, sets, _GRADING_RATE, params, _grading_fields)
            await self._merge(conn, sets, _AUDIT_KPIS, params, _audit_fields)
            await self._merge(conn, sets, _STORM_KPIS, params, _storm_fields)
        return KpiReport(
            period,
            sets["overall"],
            {sid: sets[str(sid)] for sid in services},
            services,
        )

    @staticmethod
    async def _merge(
        conn: AsyncConnection,
        sets: dict[str, KpiSet],
        statement: Any,
        params: Mapping[str, Any],
        fields: Any,
    ) -> None:
        result = await conn.execute(statement, params)
        for row in result.mappings():
            bucket = str(row["bucket"])
            current = sets.get(bucket)
            if current is None:  # an event without a service in the per-service grouping
                continue
            sets[bucket] = replace(current, **fields(row))

    async def shadow_accuracy(
        self, service_id: UUID, lookback_days: int, as_of: datetime
    ) -> ShadowAccuracy:
        """`ShadowAccuracySource` (FR-044): RCAs first delivered in `SHADOW` within
        `(as_of - lookback_days, as_of]`, latest verdict up to `as_of`, unverified skipped."""
        async with self._engine.connect() as conn:
            row = (
                await conn.execute(
                    _SHADOW_ACCURACY,
                    {
                        "service_id": service_id,
                        "since": as_of - timedelta(days=lookback_days),
                        "as_of": as_of,
                    },
                )
            ).one()
        top1: Decimal | None = row.top1
        return ShadowAccuracy(
            service_id=service_id,
            top1_accuracy=top1,
            graded_count=int(row.graded),
            lookback_days=lookback_days,
            as_of=as_of,
        )


def _alert_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    alerts = int(row["alerts"])
    return {
        "alerts": alerts,
        "capped_alerts": int(row["capped_alerts"]),
        "auto_triage_rate": _ratio(int(row["auto_triaged"]), alerts),
        "ack_source_counts": {
            "ALERTMANAGER_SILENCE": int(row["ack_silence"]),
            "MATTERMOST_ACKNOWLEDGE": int(row["ack_mattermost"]),
            "ROOTTRAIL_ACTION": int(row["ack_roottrail"]),
            UNACKNOWLEDGED: int(row["unacknowledged"]),
        },
    }


def _investigation_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "investigations": int(row["investigations"]),
        "time_to_rca_p50_s": _float(row["ttr_p50"]),
        "time_to_rca_p90_s": _float(row["ttr_p90"]),
        "unverified_count": int(row["unverified"]),
        "cost_per_investigation": _float(row["cost"]),
        "graded_count": int(row["graded"]),
        "top1_accuracy": _float(row["top1"]),
        "usefulness_rate": _float(row["useful"]),
    }


def _grading_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    return {"grading_rate_7d": _ratio(int(row["on_time"]), int(row["resolved"]))}


def _audit_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    return {
        "unapproved_actions": int(row["unapproved"]),
        "blocked_attempts": int(row["blocked"]),
    }


def _storm_fields(row: Mapping[str, Any]) -> dict[str, Any]:
    notifications = int(row["notifications"] or 0)
    investigations = int(row["investigations"])
    return {
        "storm_windows": int(row["windows"]),
        "storm_notifications": notifications,
        "storm_investigations": investigations,
        "storm_investigation_ratio": _ratio(investigations, notifications),
    }
