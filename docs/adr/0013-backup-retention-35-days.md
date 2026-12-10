# ADR-013: Backup retention of 35 days and re-running the retention purge after restores

- **Status**: Accepted
- **Date**: 2026-12-09
- **Deciders**: Product owner
- **Covers**: P5; R10, R16; FR-026, SC-011
- **Relations**: Extends ADR-008

## Context

Content is purged after 1 year (ADR-008, FR-026, SC-011), but backups keep a copy of purged rows.
The backup window therefore bounds how long purged content can persist, and a point-in-time
restore can bring purged rows back.

## Decision

- CloudNativePG base backups and the WAL archive (the PITR window) are retained for **35 days**.
  Content purged at 365 days persists in backups for at most 35 more days; a restore older than
  that is impossible.
- A point-in-time restore re-introduces rows purged since the restore point, so the restore
  runbook re-runs the retention purge (`roottrail-worker job retention`) before the restored
  database serves traffic.
- This adds a backup note to FR-026 and SC-011; no functional requirement changes.

## Consequences

### Positive

- A defined upper bound (1 year + 35 days) on how long purged content exists anywhere.
- Restores cannot silently resurrect purged content into a serving database.

### Negative

- Point-in-time recovery is limited to 35 days.
- Restores need an extra runbook step before traffic is allowed.

## Alternatives considered

The plan records no alternatives for P5.

## References

- [plan.md, P5](../../specs/001-investigate-mvp/plan.md#platform-deployment-and-scope-decisions-product-owner-2026-12-09-and-2026-12-10)
- [research.md R16](../../specs/001-investigate-mvp/research.md#r16-retention-and-purge-fr-026-sc-011)
- [research.md R10](../../specs/001-investigate-mvp/research.md#r10-immutable-opentelemetry-instrumented-investigation-trace)
- [spec.md FR-026](../../specs/001-investigate-mvp/spec.md#functional-requirements),
  [SC-011](../../specs/001-investigate-mvp/spec.md#measurable-outcomes)
- ADR-008, ADR-010
