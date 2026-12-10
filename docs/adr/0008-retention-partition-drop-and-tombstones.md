# ADR-008: Retention by partition drop and tombstones, with separate audit-event retention

- **Status**: Accepted
- **Date**: 2026-12-09
- **Deciders**: Product owner
- **Covers**: R16, R10; FR-026, FR-035, SC-011; spec clarifications 2026-12-08 (1-year retention)
  and 2026-12-09 (audit events 7 years)
- **Relations**: Extended by ADR-013 (backup retention)

## Context

Traces, evidence, grades and RCAs are kept for 1 year, then purged (FR-026, SC-011: at most 7 days
late). Incident memory derived from them may be kept longer. Audit events must be retained for a
separate, configurable period, default 7 years, final value set by the security review (FR-035).
The trace tables are append-only for the application role, so row-wise deletes conflict with the
grants and cause bloat on the largest tables.

## Decision

- `trace_step` and `evidence_item` are range-partitioned **weekly** on `created_at`. A daily
  `RetentionJob` (in `roottrail_app.jobs`, scheduled inside `roottrail-worker`, no separate
  CronJob) drops partitions whose upper bound is older than 365 days, so the lag is at most 7 days.
- Smaller tables (`hypothesis`, `rca_report`, `grade`, `delivery_attempt`, `alert`) are purged
  row-wise in batches; completed `worker_call` rows are deleted 24 hours after completion
  (`roottrail.worker-call.retention-hours`).
- The `investigation` row becomes a **tombstone** (`status=PURGED`; ids, service, timestamps,
  outcome category and KPI fields kept, all content nulled). Monthly `kpi_snapshot` rows are
  computed before purge. `incident_memory_entry` and `benchmark_case` are not purged.
- Purges and partition drops of `trace_step`, `evidence_item` and `audit_event` go only through
  `roottrail_safety.trace` (`TraceRetentionPurger`), using a separate connection pool as
  `roottrail_retention`, the only role allowed to drop partitions or delete rows.
- **Audit events**: `audit_event` is partitioned **monthly** on `occurred_at` and dropped after
  `roottrail.retention.audit-days` (default 2557 days = 7 years; startup validation rejects a value
  below 365). Before a drop a `RETENTION_PURGE` audit event records the range, row count and last
  dropped hash, anchoring chain verification. Audit events carry metadata only, never trace,
  evidence or RCA content. Purges are audited.

## Consequences

### Positive

- Partition drops avoid bloat and vacuum load and keep the append-only grants intact.
- Memory entries and KPI aggregates still resolve after purge.
- The 7-year audit retention does not keep content beyond 1 year.

### Negative

- KPI history beyond 1 year relies on monthly snapshots because grades are purged.
- Audit-event lag is up to one month (harmless: the requirement is a minimum).
- Redacted benchmark cases and memory outlive the 1-year data (open item for the security and
  risk partner).

## Alternatives considered

- *`DELETE` in batches only*: rejected; bloat and vacuum load on large tables, conflicts with
  append-only grants.
- *pg_partman*: acceptable later; the job is small enough to own now.
- Audit events: *purging with the trace data after 1 year* (rejected by the product owner on
  2026-12-09: records policy needs longer audit retention); *exporting to WORM object storage or a
  SIEM* (deferred: no such in-boundary target is defined for the pilot); *keeping audit events
  forever* (rejected: no stated need, and unbounded growth).

## References

- [research.md R16](../../specs/001-investigate-mvp/research.md#r16-retention-and-purge-fr-026-sc-011)
- [research.md R10](../../specs/001-investigate-mvp/research.md#r10-immutable-opentelemetry-instrumented-investigation-trace)
- [spec.md FR-026, FR-035](../../specs/001-investigate-mvp/spec.md#functional-requirements),
  [SC-011](../../specs/001-investigate-mvp/spec.md#measurable-outcomes)
- [plan.md, Open risks 1 and 2](../../specs/001-investigate-mvp/plan.md#open-risks-and-questions-for-the-product-owner)
- ADR-004, ADR-013
