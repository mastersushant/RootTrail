"""Records one webhook notification in one transaction (FR-001..FR-004, R4).

Called by `roottrail-api` in the intake request. Inside a single transaction it routes every alert
(FR-003), takes the grouping locks of the services involved (sorted by lock key, so concurrent
deliveries cannot deadlock), deduplicates known alert keys (`Deduplicator`, T158), groups new
alerts of onboarded services by the per-service correlation windows (`AlertGrouper`, T159: joined
as `CORRELATED`, attached to a finished group as `LATE`, or a new `QUEUED` investigation, enqueued
in the same transaction, possibly a `follow_up_of` a finished group) and records alerts of services
that are not onboarded as `NOT_ONBOARDED`.

Resolution (T160): a resolved notification updates its alert; when it leaves every member of an
investigation that is `RUNNING` or `REPORTING` resolved, `Investigation.auto_resolved` is set (the
pipeline's report notes it; if the RCA was already rendered, the worker's `RcaAmender` adds the
note as a new `RcaReport.version` and replies in the RCA thread, as it does for `LATE` members).

Kill switch (T106; FR-017, FR-038), checked on arrival: `kill_switch` is the API replica's
`KillSwitchGuard`, and its state is snapshotted when the notification arrives (`arrival()`, before
any database access), not when the transaction holds its locks. A new alert of an onboarded service
whose global or service switch was active at arrival, or whose state the replica could not confirm
then (fail closed), is recorded `STOPPED`, even if the database recovers before the write: the
grouper puts its group in a `NOT_INVESTIGATED` investigation (reason `STOPPED`, never queued,
T111a) and it takes no part in the flood guard below. The grouper's hourly cap gives `CAPPED` the
same way (T111). The decision is taken once per service per notification, so one notification's
group never splits.

Interim flood guard (security review M3, until the per-service cap T111 and the per-source rate
limit T118): a `SourcePolicy` caps the investigations that alerts of one source may open per
rolling hour. Under the source's advisory lock the investigations its alerts opened (as `PRIMARY`)
in the last hour are counted; a new alert that would open one more beyond the cap is recorded as
`RATE_LIMITED` with its service and no investigation (joining an existing group, opened in the
same notification or earlier within the correlation window, is still allowed), and one
`ALERT_SOURCE_RATE_LIMITED` audit event per notification records how many. The policy's
`services` allow-list limits which services the source's alerts may be routed to (rules of other
services are skipped).
"""

from collections.abc import Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import StrEnum, unique
from typing import Final, Protocol
from uuid import UUID

from roottrail_domain.clock import Clock
from roottrail_domain.model import AlertMembership, AlertStatus, IntakeDisposition, new_id
from roottrail_investigation.correlation.alert_grouper import AlertGrouper, service_lock_key
from roottrail_investigation.correlation.alert_store import NewAlert
from roottrail_investigation.correlation.deduplicator import Deduplicator, Repeat, alert_key
from roottrail_investigation.intake.alert_record import NormalisedAlert
from roottrail_investigation.intake.alert_router import AlertRouter
from roottrail_investigation.intake.intake_store import IntakeUnitOfWork
from roottrail_safety.trace import AlertSourceRateLimitedAudit, AuditEvents

FLOOD_WINDOW: Final = timedelta(hours=1)


class KillSwitchView(Protocol):
    """A frozen kill-switch state (`KillSwitchSnapshot`)."""

    def is_blocked(self, service_id: UUID | None = None) -> bool:
        """True when the service's (or the global) switch is active or the state unconfirmed."""
        ...


class IntakeKillSwitch(Protocol):
    """`KillSwitchGuard`: `snapshot()` freezes the replica's state (monotonic staleness)."""

    def snapshot(self) -> KillSwitchView: ...


class _NeverBlocked:
    def is_blocked(self, service_id: UUID | None = None) -> bool:
        del service_id
        return False

    def snapshot(self) -> KillSwitchView:
        return self


@unique
class IntakeDispositionResult(StrEnum):
    """Per-alert result of an intake call (contracts/openapi.yaml `IntakeAccepted`)."""

    INVESTIGATED = "INVESTIGATED"
    NOT_ONBOARDED = "NOT_ONBOARDED"
    STOPPED = "STOPPED"
    CAPPED = "CAPPED"
    RATE_LIMITED = "RATE_LIMITED"
    DEDUPLICATED = "DEDUPLICATED"


@dataclass(frozen=True, slots=True)
class SourcePolicy:
    """Per-alert-source limits (`roottrail.alert-sources.<name>`, security review M3)."""

    max_new_investigations_per_hour: int
    services: frozenset[str] = field(default_factory=frozenset[str])
    """Service keys the source may route to; empty = every service."""


@dataclass(frozen=True, slots=True)
class IntakeResult:
    alert_id: UUID
    disposition: IntakeDispositionResult
    investigation_id: UUID | None


class AlertIntakeService:
    def __init__(
        self,
        unit_of_work: IntakeUnitOfWork,
        clock: Clock,
        *,
        deduplicator: Deduplicator | None = None,
        grouper: AlertGrouper | None = None,
        kill_switch: IntakeKillSwitch | None = None,
    ) -> None:
        self._unit_of_work = unit_of_work
        self._clock = clock
        self._deduplicator = deduplicator or Deduplicator()
        self._grouper = grouper or AlertGrouper()
        self._kill_switch: IntakeKillSwitch = kill_switch or _NeverBlocked()

    def arrival(self) -> KillSwitchView:
        """The kill-switch state now; take it when the request arrives (check on arrival)."""
        return self._kill_switch.snapshot()

    async def ingest(
        self,
        alerts: Sequence[NormalisedAlert],
        policy: SourcePolicy | None = None,
        *,
        arrival: KillSwitchView | None = None,
    ) -> list[IntakeResult]:
        """Record the alerts of one notification (all from one source); one result per alert, in
        payload order. Without a `policy` nothing is capped or filtered (tests, tools). `arrival`:
        the kill-switch state when the request arrived (`arrival()`); taken now when omitted."""
        switch = arrival or self.arrival()
        if not alerts:
            return []
        received_at = self._clock.now()
        source = alerts[0].source_instance
        if any(alert.source_instance != source for alert in alerts):
            msg = "one notification comes from one alert source"
            raise ValueError(msg)
        allowed = policy.services if policy is not None else frozenset[str]()
        results: list[IntakeResult] = []
        async with self._unit_of_work() as store:
            router = AlertRouter(await store.load_routing_rules())
            routed = [
                (alert, router.route(alert.source_type, alert.match_labels, allowed))
                for alert in alerts
            ]
            remaining: int | None = None
            if policy is not None:
                await store.lock_source(source)
                opened = await store.count_new_investigations(source, received_at - FLOOD_WINDOW)
                remaining = max(policy.max_new_investigations_per_hour - opened, 0)
            for service_id in sorted(
                {service_id for _, service_id in routed}, key=service_lock_key
            ):
                await store.lock_service(service_id)
            batch = self._grouper.new_batch(received_at)
            stopped: dict[UUID, bool] = {}
            limited: list[UUID] = []
            for alert, service_id in routed:
                key = alert_key(alert.source_type, alert.source_instance, alert.source_fingerprint)
                known = await self._deduplicator.deduplicate(
                    store, key, Repeat(alert.status, alert.ends_at, received_at)
                )
                if known is not None:
                    if alert.status is AlertStatus.RESOLVED and known.investigation_id is not None:
                        await store.mark_auto_resolved(known.investigation_id)
                    results.append(
                        IntakeResult(
                            known.id, IntakeDispositionResult.DEDUPLICATED, known.investigation_id
                        )
                    )
                    continue
                alert_id = new_id(received_at)
                if service_id is None:
                    await store.insert_alert(
                        _new_alert(alert, key, alert_id, received_at, None, None, None)
                    )
                    results.append(
                        IntakeResult(alert_id, IntakeDispositionResult.NOT_ONBOARDED, None)
                    )
                    continue
                if service_id not in stopped:
                    stopped[service_id] = switch.is_blocked(service_id)
                placement = await batch.place(
                    store,
                    service_id,
                    alert.severity,
                    alert.starts_at,
                    stopped=stopped[service_id],
                    may_open=remaining is None or remaining > 0,
                )
                if placement is None:  # the source's flood guard: it would open one more
                    await store.insert_alert(
                        _new_alert(
                            alert,
                            key,
                            alert_id,
                            received_at,
                            service_id,
                            None,
                            None,
                            IntakeDisposition.RATE_LIMITED,
                        )
                    )
                    limited.append(service_id)
                    results.append(
                        IntakeResult(alert_id, IntakeDispositionResult.RATE_LIMITED, None)
                    )
                    continue
                await store.insert_alert(
                    _new_alert(
                        alert,
                        key,
                        alert_id,
                        received_at,
                        service_id,
                        placement.investigation_id,
                        placement.membership,
                        placement.disposition,
                    )
                )
                if placement.queued and remaining is not None:
                    remaining -= 1
                results.append(
                    IntakeResult(
                        alert_id,
                        IntakeDispositionResult(placement.disposition.value),
                        placement.investigation_id,
                    )
                )
            if limited and policy is not None:
                await store.append_audit(
                    AuditEvents.alert_source_rate_limited(
                        AlertSourceRateLimitedAudit(
                            source_instance=source,
                            limit_per_hour=policy.max_new_investigations_per_hour,
                            rate_limited_alerts=len(limited),
                            services=tuple(sorted(set(limited), key=str)),
                        )
                    )
                )
            if batch.queued_any:
                await store.notify_queued()
        return results


def _new_alert(
    alert: NormalisedAlert,
    key: str,
    alert_id: UUID,
    received_at: datetime,
    service_id: UUID | None,
    investigation_id: UUID | None,
    membership: AlertMembership | None,
    disposition: IntakeDisposition | None = None,
) -> NewAlert:
    return NewAlert(
        id=alert_id,
        alert_key=key,
        source_type=alert.source_type,
        source_instance=alert.source_instance,
        source_fingerprint=alert.source_fingerprint,
        investigation_id=investigation_id,
        service_id=service_id,
        name=alert.name,
        severity=alert.severity,
        labels=alert.labels,
        annotations=alert.annotations,
        status=alert.status,
        starts_at=alert.starts_at,
        ends_at=alert.ends_at,
        received_at=received_at,
        source_url=alert.source_url,
        membership=membership,
        intake_disposition=disposition
        or (
            IntakeDisposition.NOT_ONBOARDED
            if service_id is None
            else IntakeDisposition.INVESTIGATED
        ),
    )
