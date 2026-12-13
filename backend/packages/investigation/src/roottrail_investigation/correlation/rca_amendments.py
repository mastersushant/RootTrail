"""RCA amendments for late members and auto-resolve (R4, T160), run by `roottrail-worker`.

`roottrail-api` attaches an alert that arrives after its group's investigation finished (inside the
correlation window) as a `LATE` member without re-running the investigation (`AlertGrouper`), and
sets `Investigation.auto_resolved` when the whole group resolves while the investigation runs
(`AlertIntakeService`). The worker's `RcaAmender` (scheduled task `rca-amendments`) then, for each
`COMPLETED` investigation whose latest RCA version is delivered:

- writes the next `RcaReport.version` (a copy of the latest with the new late alerts appended to
  `alerts`, their ids added to `lateAlertIds`, `autoResolved`, and an "Update" section in the
  markdown);
- updates the posted RCA to that version (`RcaPublisher.amend`) and replies once in its thread
  (`RcaPublisher.reply`, implemented by `DeliveryService` via `ChatDelivery.reply`).

Amendments wait until the RCA is delivered, so a retrying delivery is never overtaken by a second
post. One amendment is written per investigation at a time (row lock, `SKIP LOCKED`), so worker
replicas never write the same version twice; a version whose update was not sent (worker crash) is
sent again after `settle`, without a second reply. Alert names are stored redacted at intake.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Any, Final, Protocol, cast
from uuid import UUID

from roottrail_domain.clock import Clock
from roottrail_domain.model import AlertStatus, Severity
from roottrail_domain.ports import RcaPublisher
from roottrail_investigation.pipeline.rca_renderer import clean_model_text

__all__ = [
    "RCA_AMENDMENT_INTERVAL",
    "RCA_AMENDMENT_TASK_NAME",
    "Amendment",
    "AmendmentStore",
    "LateAlert",
    "RcaAmender",
    "amend_report",
]

RCA_AMENDMENT_TASK_NAME: Final = "rca-amendments"
RCA_AMENDMENT_INTERVAL: Final = timedelta(seconds=15)
_NAME_MAX: Final = 200
AUTO_RESOLVED_NOTE: Final = "The alert group resolved while the investigation ran."


@dataclass(frozen=True, slots=True)
class LateAlert:
    """A `LATE` member not yet in any RCA version (name and severity as stored, redacted)."""

    id: UUID
    name: str
    severity: Severity
    status: AlertStatus
    starts_at: datetime


@dataclass(frozen=True, slots=True)
class Amendment:
    """An RCA version to send: new late alerts and/or the auto-resolved note, or neither when a
    written version's update is sent again (no reply then)."""

    investigation_id: UUID
    version: int
    late_alerts: tuple[LateAlert, ...] = ()
    auto_resolved: bool = False

    def reply(self) -> str | None:
        """The thread reply (plain text), or `None` when there is nothing new to say."""
        parts: list[str] = []
        if self.late_alerts:
            names = ", ".join(f"{_name(a.name)} ({a.severity.value})" for a in self.late_alerts)
            count = len(self.late_alerts)
            noun = "alert" if count == 1 else "alerts"
            parts.append(
                f"{count} late {noun} joined this incident after the RCA and "
                f"{'was' if count == 1 else 'were'} attached without re-running the "
                f"investigation: {names}."
            )
        if self.auto_resolved:
            parts.append(AUTO_RESOLVED_NOTE)
        if not parts:
            return None
        return f"RootTrail update (RCA version {self.version}): " + " ".join(parts)


class AmendmentStore(Protocol):
    async def pending(
        self, completed_since: datetime, settled_before: datetime, limit: int
    ) -> Sequence[UUID]:
        """`COMPLETED` investigations (completed after `completed_since`) whose latest delivery
        attempt is `DELIVERED` and either is for the latest RCA version while uncovered `LATE`
        members or an unnoted `auto_resolved` exist, or is for an older version than the latest
        one written before `settled_before`; oldest first, at most `limit`."""
        ...

    async def write_amendment(
        self, investigation_id: UUID, now: datetime, settled_before: datetime
    ) -> Amendment | None:
        """Under the investigation's row lock (`SKIP LOCKED`; `None` when another worker holds
        it), re-check and write the next RCA version (`amend_report`), or return the written but
        unsent latest version; `None` when there is nothing to do."""
        ...


def _name(name: str) -> str:
    return clean_model_text(name, _NAME_MAX).replace("|", "/") or "alert"


def amend_report(
    rendered_json: Mapping[str, Any],
    rendered_markdown: str,
    amendment: Amendment,
    amended_at: datetime,
) -> tuple[dict[str, Any], str]:
    """The `rendered_json` and `rendered_markdown` of `amendment.version`, from the latest one."""
    late = [
        {
            "id": str(a.id),
            "name": _name(a.name),
            "severity": a.severity.value,
            "status": a.status.value,
            "startsAt": a.starts_at.isoformat(),
            "membership": "LATE",
        }
        for a in amendment.late_alerts
    ]
    previous_alerts = _list(rendered_json.get("alerts"))
    previous_late = [str(i) for i in _list(rendered_json.get("lateAlertIds"))]
    report = dict(rendered_json)
    report["version"] = amendment.version
    report["alerts"] = [*previous_alerts, *late]
    report["lateAlertIds"] = [*previous_late, *(str(a.id) for a in amendment.late_alerts)]
    report["autoResolved"] = bool(rendered_json.get("autoResolved")) or amendment.auto_resolved
    report["amendments"] = [
        *_list(rendered_json.get("amendments")),
        {
            "version": amendment.version,
            "at": amended_at.isoformat(),
            "lateAlertIds": [str(a.id) for a in amendment.late_alerts],
            "autoResolved": amendment.auto_resolved,
        },
    ]
    lines = [rendered_markdown.rstrip("\n"), "", f"**Update (version {amendment.version})**"]
    lines.extend(
        f"- Late alert: {_name(a.name)} ({a.severity.value}), started "
        f"{a.starts_at:%Y-%m-%d %H:%M} UTC; attached without re-running the investigation"
        for a in amendment.late_alerts
    )
    if amendment.auto_resolved:
        lines.append(f"- {AUTO_RESOLVED_NOTE}")
    return report, "\n".join(lines).strip() + "\n"


def _list(value: object) -> list[Any]:
    return list(cast("list[Any]", value)) if isinstance(value, list) else []


class RcaAmender:
    """The worker's scheduled `rca-amendments` task (see the module docstring)."""

    def __init__(
        self,
        store: AmendmentStore,
        publisher: RcaPublisher,
        clock: Clock,
        *,
        lookback: timedelta = timedelta(days=1),
        settle: timedelta = timedelta(minutes=1),
        batch_limit: int = 20,
    ) -> None:
        self._store = store
        self._publisher = publisher
        self._clock = clock
        self._lookback = lookback
        self._settle = settle
        self._limit = batch_limit

    async def tick(self) -> None:
        await self.run_once()

    async def run_once(self) -> int:
        """Send the pending amendments; returns how many were sent."""
        now = self._clock.now()
        settled_before = now - self._settle
        sent = 0
        for investigation_id in await self._store.pending(
            now - self._lookback, settled_before, self._limit
        ):
            amendment = await self._store.write_amendment(investigation_id, now, settled_before)
            if amendment is None:
                continue
            await self._publisher.amend(investigation_id, amendment.version)
            message = amendment.reply()
            if message is not None:
                await self._publisher.reply(investigation_id, message)
            sent += 1
        return sent
