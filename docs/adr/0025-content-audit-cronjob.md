# ADR-025: Sampled content audit as a separate CronJob with a SELECT-only role

- **Status**: Accepted
- **Date**: 2026-12-10
- **Deciders**: Product owner
- **Covers**: P16, SC-007, SC-012; R26, R3; constitution Principle VII (Redaction)

## Context

SC-007 requires zero secrets or personal data in stored traces, evidence and memory, checked by
periodic sampled audits; SC-012 requires the historical import to be checked before shadow mode.
The audit checks that redaction worked, so it should neither share the worker's write credentials
nor rely only on the production redaction configuration.

## Decision

- The audit runs as a separate Kubernetes **CronJob `roottrail-content-audit`**, not inside
  `roottrail-worker`, using the backend image and the one-shot command
  `roottrail-worker job content-audit` (`roottrail_app.jobs.content_audit`).
- It connects as its own CNPG managed role **`roottrail_auditor`**: `USAGE` on schema `roottrail`
  and `SELECT` only on the sampled content tables (`trace_step`, `evidence_item`,
  `incident_memory_entry`, `historical_incident`, `grade`, `rca_report`, `alert`), granted
  explicitly by one Alembic revision (no default privileges).
- Schedule `roottrail.content-audit.schedule` (default monthly, `0 4 1 * *`) plus on-demand runs
  (`kubectl create job --from=cronjob/roottrail-content-audit`) after the historical import and
  before shadow mode.
- Each run opens a read-only transaction, samples `roottrail.content-audit.sample-size` rows per
  table (default **200**; imported rows sampled in full up to 2,000 with `--scope import`), and
  scans with the production detectors plus an independent second secret/PII catalogue.
- It writes a **metadata-only report** (counts per finding type, table and row ids, detector ids;
  never the matched text) as JSON to its log and nothing to the database. A finding makes the Job
  exit non-zero, so the failed CronJob alerts through cluster monitoring; the runbook
  `docs/runbooks/secret-pii-audit.md` names reviewer, escalation and purge steps.
- Hardening: shared Job defaults (limits, non-root, read-only root file system,
  `activeDeadlineSeconds`), its own ServiceAccount `roottrail-content-audit` without Kubernetes API
  rights and with `automountServiceAccountToken: false`, only the `roottrail_auditor` Secret
  mounted, egress to Postgres only.

## Consequences

### Positive

- The audit cannot alter what it audits; a detector gap is not hidden by the same detector.
- Independent schedule, history and failure signal per run.

### Negative

- One more DB role, ServiceAccount and Job to maintain; new content tables need an explicit grant
  to be audited.
- Reports live only in the log pipeline.

## Alternatives considered

- *A scheduled task inside `roottrail-worker` as `roottrail_app`* (the previous plan): rejected by
  the product owner; the audit would run with write rights on the data it audits and share the
  worker's failure modes.
- *Writing the report to a table*: rejected; it would need write rights; the log pipeline already
  keeps Job output.
- *A manual SQL runbook only*: rejected; not repeatable, SC-007 needs periodic audits.

## References

- [research.md R26](../../specs/001-investigate-mvp/research.md#r26-sampled-content-audit-sc-007-sc-012)
- [research.md R3](../../specs/001-investigate-mvp/research.md#r3-redaction-approach)
- [plan.md, P16](../../specs/001-investigate-mvp/plan.md#platform-deployment-and-scope-decisions-product-owner-2026-12-09-and-2026-12-10)
- [spec.md SC-007, SC-012](../../specs/001-investigate-mvp/spec.md#measurable-outcomes)
- [Constitution, Principle VII](../../.specify/memory/constitution.md#vii-safe-by-default-non-negotiable)
- ADR-010
