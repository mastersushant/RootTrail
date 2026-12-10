# ADR-019: Batch promotion gate for incident memory

- **Status**: Accepted
- **Date**: 2026-12-09
- **Deciders**: Product owner (waivers approved by the tech lead and product lead)
- **Covers**: P9, FR-042, FR-015, FR-032, FR-033; R22, R8, R17; constitution Principles IV and V
- **Relations**: Extended by ADR-020

## Context

Principle V requires learned artifacts, including similar-incident examples, to reach production
only through the benchmark gate (Principle IV). Incident memory changes daily (graded
investigations, FR-032) and once in bulk (historical import, FR-033); a benchmark run per entry
would be too costly, and gating with software releases too slow.

## Decision

- **Write path**: `MemoryWriter` and the importer create `incident_memory_entry` rows with
  `status=PENDING` in the single `OPEN` `memory_promotion_batch`. An `ACTIVE` entry is never edited:
  a change writes a new `PENDING` entry with `supersedes_entry_id`; the old one stays retrievable
  until the new one is promoted, then becomes `SUPERSEDED`.
- **Read path**: retrieval reads `status=ACTIVE` only, provenance `GRADED_INVESTIGATION` or
  `IMPORTED` (partial HNSW index).
- **Gate**: Helm CronJob `roottrail-memory-promotion` (`roottrail.memory.promotion.schedule`,
  default daily `0 2 * * *`) runs the `roottrail-eval` image with `--suite memory-promotion`. It
  closes the `OPEN` batch and opens a new one (an empty batch is `PROMOTED` without a run); replays
  the pilot cases twice under the same `model_routing_version` (baseline `ACTIVE` only; candidate
  `ACTIVE` plus the batch; leave-one-out); compares top-1, top-3, citation validity and injection
  pass rate (unverified cases excluded). A drop larger than `roottrail.memory.promotion.tolerance`
  (default 0.0) is a regression. It records `benchmark_run` (`suite=MEMORY_PROMOTION`) and the
  report: no regression gives `PROMOTED` (entries `ACTIVE`), a regression gives `REJECTED`. Each
  decision writes `MEMORY_PROMOTION_DECIDED` (metadata only).
- **Waiver**: a rejected batch is promoted only when both the tech-lead and product-lead approver
  groups have approved, by two different authenticated users
  (`POST /api/v1/admin/memory-batches/{id}/waiver-approvals`).
- **Failure**: if a run cannot complete, nothing is promoted; entries move to the current `OPEN`
  batch.
- The comparability check is unchanged: an active lead becomes a hypothesis only with current
  evidence (FR-015).

## Consequences

### Positive

- Memory cannot silently regress RCA quality; paired runs isolate the memory effect from model
  drift; leave-one-out keeps the score honest.

### Negative

- Similar-incident leads lag new grades and imports by up to one cycle plus run time (about a day;
  accepted, plan risk 13). After the one-time import the operator may start the CronJob by hand so
  imported memory is active before shadow mode.

## Alternatives considered

- *No gate, relying on the evidence comparability check alone*: rejected; violates Principle V's
  benchmark rule.
- *A benchmark run per entry*: rejected; cost and latency of a full replay per grade.
- *Gating memory only with each software release*: rejected; memory changes daily, releases are
  rarer, so leads would lag by weeks.
- *Manual review of each entry*: rejected; not measured, does not scale.
- *Promoting automatically and rolling back on a later regression*: rejected; un-gated content would
  already have influenced investigations.

## References

- [research.md R22](../../specs/001-investigate-mvp/research.md#r22-incident-memory-promotion-gate-principle-v-fr-042)
- [research.md R8](../../specs/001-investigate-mvp/research.md#r8-embeddings-similar-incident-retrieval-and-the-comparability-check)
- [plan.md, P9 and Open risk 13](../../specs/001-investigate-mvp/plan.md#platform-deployment-and-scope-decisions-product-owner-2026-12-09-and-2026-12-10)
- [spec.md FR-042](../../specs/001-investigate-mvp/spec.md#functional-requirements)
- [Constitution, Principle V](../../.specify/memory/constitution.md#v-learns-from-every-incident)
- ADR-020
