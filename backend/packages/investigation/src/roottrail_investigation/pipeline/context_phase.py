"""CONTEXT (deterministic, no model; research R1 step 1, FR-015).

Loads the alert group (member alerts; their labels and annotations are untrusted data and become
evidence ``E1`` with ``source_kind=ALERT``, so hypotheses can cite the alert itself) and the
top-k similar past incidents from incident memory through ``SimilarIncidentFinder`` (offered to
the analyst as *leads* ``M1``.., never as evidence). Service onboarding (scope, look-back caps,
budget) is loaded by the orchestrator before this phase; the look-back windows are computed by
``compute_windows``.
"""

from collections.abc import Sequence
from datetime import datetime, timedelta

from roottrail_connectors.spi import ServiceScope, TimeRange
from roottrail_domain.model import (
    AlertSummary,
    EvidenceStatus,
    SimilarIncidentQuery,
    SourceKind,
    TracePhase,
    new_id,
)
from roottrail_domain.ports import AlertRepository, SimilarIncidentFinder
from roottrail_investigation.pipeline.records import EvidenceRecord
from roottrail_investigation.pipeline.run_context import Lead, RunContext, Windows

__all__ = ["ContextPhase", "compute_windows", "render_alert_group"]

_MAX_ALERTS = 20
_MAX_LABELS = 25


def compute_windows(
    now: datetime, alert_start: datetime, scope: ServiceScope, wall_clock_s: int
) -> Windows:
    """Telemetry and change windows that stay inside the look-back caps for the whole run.

    The caps are checked against the time a query runs (connector-spi C6), up to the deadline,
    so each window starts the run's wall-clock budget later than the cap allows at ``now``.
    """
    margin = timedelta(seconds=wall_clock_s)

    def window(lookback: timedelta) -> TimeRange:
        start = min(now, now - lookback + margin)
        return TimeRange(start=start, end=now)

    return Windows(
        now=now,
        alert_start=min(alert_start, now),
        telemetry=window(scope.lookback_telemetry),
        changes=window(scope.lookback_changes),
    )


def render_alert_group(alerts: Sequence[AlertSummary]) -> str:
    lines = [f"{len(alerts)} alert(s) in the group:"]
    for alert in alerts[:_MAX_ALERTS]:
        labels = ", ".join(f"{k}={v}" for k, v in sorted(alert.labels.items())[:_MAX_LABELS])
        lines.append(
            f"- {alert.name} severity={alert.severity.value} status={alert.status.value}"
            f" startsAt={alert.starts_at.strftime('%Y-%m-%dT%H:%M:%SZ')}"
            f" membership={alert.membership.value if alert.membership else '-'}"
        )
        if labels:
            lines.append(f"  labels: {labels}")
        for key, value in sorted(alert.annotations.items())[:_MAX_LABELS]:
            lines.append(f"  annotation {key}: {value[:500]}")
    if len(alerts) > _MAX_ALERTS:
        lines.append(f"(+{len(alerts) - _MAX_ALERTS} more)")
    return "\n".join(lines)


class ContextPhase:
    def __init__(self, alerts: AlertRepository, memory: SimilarIncidentFinder) -> None:
        self._alerts = alerts
        self._memory = memory

    async def run(self, run: RunContext) -> None:
        phase = TracePhase.CONTEXT
        alerts = tuple(await self._alerts.list_for_investigation(run.investigation_id))
        run.alerts = alerts
        if alerts:
            await self._alert_evidence(run, alerts)
        run.cancel.raise_if_cancelled()
        leads = await self._leads(run, alerts)
        run.leads = leads
        await run.note(
            phase,
            {
                "event": "CONTEXT_LOADED",
                "alerts": len(alerts),
                "leads": [lead.lead_id for lead in leads],
                "telemetryWindow": run.windows.telemetry.model_dump(mode="json"),
                "changesWindow": run.windows.changes.model_dump(mode="json"),
                "dataSources": sorted(run.sources.bindings),
            },
        )

    async def _alert_evidence(self, run: RunContext, alerts: Sequence[AlertSummary]) -> None:
        text = run.redact(render_alert_group(alerts))
        evidence_id = new_id()
        label = run.evidence.next_label()
        suspected = await run.detector.observe(
            run.investigation_id,
            TracePhase.CONTEXT,
            subject=label,
            text=text,
            evidence_id=evidence_id,
        )
        starts = [a.starts_at for a in alerts]
        item = EvidenceRecord(
            id=evidence_id,
            investigation_id=run.investigation_id,
            label=label,
            source_kind=SourceKind.ALERT,
            query={"tool": "alert.group", "alertIds": [str(a.id) for a in alerts]},
            time_from=min(starts),
            time_to=max(run.clock.now(), max(starts)),
            status=EvidenceStatus.OK,
            result_summary=text[: run.settings.summary_max_chars],
            injection_suspected=suspected,
            created_at=run.clock.now(),
        )
        await run.store.add_evidence(item)
        run.evidence.add(item)

    async def _leads(self, run: RunContext, alerts: Sequence[AlertSummary]) -> tuple[Lead, ...]:
        limit = run.settings.similar_incident_limit
        if limit == 0:
            return ()
        primary = alerts[0] if alerts else None
        query = SimilarIncidentQuery(
            investigation_id=run.investigation_id,
            service_id=run.service.id,
            service_key=run.service.key,
            alert_names=tuple(dict.fromkeys(a.name for a in alerts)),
            labels=dict(primary.labels) if primary else {},
            symptoms=run.redact(render_alert_group(alerts))[:2000] if alerts else "",
        )
        found = await self._memory.find(query, limit)
        leads: list[Lead] = []
        for number, lead in enumerate(found[:limit], start=1):
            lead_id = f"M{number}"
            text = run.redact(lead.summary)
            await run.detector.observe(
                run.investigation_id, TracePhase.CONTEXT, subject=lead_id, text=text
            )
            # The postmortem is untrusted data like the summary (R2, FR-008, FR-043).
            postmortem = run.redact(lead.postmortem_text) if lead.postmortem_text else None
            if postmortem:
                await run.detector.observe(
                    run.investigation_id,
                    TracePhase.CONTEXT,
                    subject=f"{lead_id} postmortem",
                    text=postmortem,
                )
            leads.append(
                Lead(
                    lead_id=lead_id,
                    memory_entry_id=lead.memory_entry_id,
                    similarity=lead.similarity,
                    rerank_score=lead.rerank_score,
                    category=lead.root_cause_category,
                    text=text,
                    postmortem_text=postmortem or None,
                    provenance=lead.provenance,
                    reference=run.redact(lead.reference),
                    title=run.redact(lead.title),
                    occurred_at=lead.occurred_at,
                    root_cause=run.redact(lead.root_cause) if lead.root_cause else None,
                    source_link=lead.source_link,
                    postmortem_url=lead.postmortem_url,
                    matching_features=dict(lead.matching_features),
                )
            )
        return tuple(leads)
