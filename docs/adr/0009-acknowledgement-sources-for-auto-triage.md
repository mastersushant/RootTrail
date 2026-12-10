# ADR-009: Acknowledgement sources for the auto-triage KPI

- **Status**: Accepted
- **Date**: 2026-12-09
- **Deciders**: Product owner
- **Covers**: R20; FR-031, FR-036, SC-002; spec clarification 2026-12-09 (first human
  acknowledgement); constitution Principle IV

## Context

SC-002 (auto-triage rate) needs the time of the first human acknowledgement of each alert. The
alert sources in scope, Alertmanager and Grafana webhooks, carry no acknowledgement, and
PagerDuty/Opsgenie intake is out of scope. Principle IV requires KPIs to be computable from stored
data.

## Decision

The first human acknowledgement of an alert is the **earliest** of:

1. **Alertmanager silence** covering the alert (`ack_source=ALERTMANAGER_SILENCE`): `AckTracker`
   (`roottrail_investigation.ack`, in `roottrail-worker`) polls each configured alert source's
   silences every 30 s through the read-only `alertsource` reader (`GET /api/v2/silences`,
   including Grafana's built-in Alertmanager) for alerts received in the last 24 h. A silence counts
   if its matchers match the alert labels; the time is `max(silence.startsAt, alert.starts_at)`.
   Calls are audited as `EXTERNAL_CALL`; an unreachable API only removes this source.
2. **Mattermost Acknowledge** (`MATTERMOST_ACKNOWLEDGE`): time of the first accepted, user-bound,
   single-use **Confirm** of the button (ADR-016).
3. **Any human action on the investigation in RootTrail** (`ROOTTRAIL_ACTION`): web-UI
   acknowledge, grade, usefulness rating or re-delivery request; viewing does not count.

Each alert stores `acknowledged_at = least(silenced_at, investigation.human_action_at)` with
`ack_source` and actor. Per alert: `auto_triaged = intake_disposition = 'INVESTIGATED' AND a first
successful delivery exists AND (acknowledged_at IS NULL OR delivered_at < acknowledged_at)`;
`auto_triage_rate` = auto-triaged alerts / alerts for onboarded services. Capped alerts (ADR-018)
count as not auto-triaged. KPIs are SQL over stored data, with monthly `kpi_snapshot` rows.

## Consequences

### Positive

- The auto-triage KPI is computable from stored acknowledgement time and source per alert.
- Polling lag does not bias the KPI because the silence start time is used.

### Negative

- RootTrail needs network access and, where required, a read-only credential for each alert
  source's silences API; without it, auto-triage is overstated for teams that silence instead of
  pressing **Acknowledge**.
- Silence `createdBy` is free text, so the acknowledging person is not always known.

## Alternatives considered

- *Read-only PagerDuty/Opsgenie acknowledgement data*: rejected for MVP; intake from those tools is
  out of scope.
- *RCA viewed counts as acknowledgement*: rejected; viewing is how engineers consume the RCA, not a
  human acknowledgement of the alert, and the page can be opened while it is still running.
- *Alert resolution as acknowledgement*: rejected; auto-resolution is not a human action.

## References

- [research.md R20](../../specs/001-investigate-mvp/research.md#r20-kpi-computation-fr-031)
- [spec.md FR-031, FR-036](../../specs/001-investigate-mvp/spec.md#functional-requirements),
  [SC-002](../../specs/001-investigate-mvp/spec.md#measurable-outcomes)
- [plan.md, Open risk 8](../../specs/001-investigate-mvp/plan.md#open-risks-and-questions-for-the-product-owner)
- [Constitution, Principle IV](../../.specify/memory/constitution.md#iv-measured-not-claimed)
- ADR-016, ADR-018
