# ADR-020: Post-launch postmortems attached when grading

- **Status**: Accepted
- **Date**: 2026-12-10
- **Deciders**: Product owner
- **Covers**: P10, FR-043, FR-028, FR-035; R23; constitution Principle V
- **Relations**: Extends ADR-019

## Context

Principle V requires postmortems to be captured as structured data in incident memory. Before this
decision only the one-time historical import (FR-033) brought postmortems in; postmortems written
after launch had no path into memory.

## Decision

- The resolver can attach a postmortem when grading: an optional link and/or text in the web UI
  grade form (text up to **20,000** characters) and in the Mattermost grade dialog (a `url` text
  element and a textarea up to **3,000** characters, Mattermost's textarea limit). Re-grading with
  a postmortem attaches one later (a new grade row; history kept).
- `GradeService` runs both through the redaction pipeline, including the URL's query string and
  fragment, before storing them on `grade.postmortem_url` / `grade.postmortem_text`.
- `MemoryWriter` writes a new `PENDING` `GRADED_INVESTIGATION` entry carrying the redacted
  postmortem (superseding the previous entry for that investigation) and includes the text in the
  embedded signature, so the postmortem reaches retrieval only through the promotion gate
  (ADR-019).
- When retrieved, the postmortem text reaches HYPOTHESIZE only inside the nonce-delimited data
  channel (ADR-003); the link is rendered on the similar incident.
- RootTrail **never fetches the link**: no new egress. Audit events record only a
  `postmortemAttached` flag.

## Consequences

### Positive

- One write path reused: same redaction, access control (FR-040) and promotion gate as grades.

### Negative

- Memory reflects a postmortem only as far as the resolver pastes its text (plan risk 15).

## Alternatives considered

- *Fetching the linked document*: rejected; new egress to unscoped hosts, untrusted HTML,
  credentials for wiki systems.
- *Periodic re-import of postmortems*: rejected; the import is one-time by spec, and a batch lag of
  weeks.
- *A separate postmortem endpoint and entity*: rejected for MVP; duplicates grade access control
  and memory supersession for no user benefit.

## References

- [research.md R23](../../specs/001-investigate-mvp/research.md#r23-postmortems-written-after-launch-principle-v-fr-043)
- [plan.md, P10 and Open risk 15](../../specs/001-investigate-mvp/plan.md#platform-deployment-and-scope-decisions-product-owner-2026-12-09-and-2026-12-10)
- [spec.md FR-043](../../specs/001-investigate-mvp/spec.md#functional-requirements)
- [Constitution, Principle V](../../.specify/memory/constitution.md#v-learns-from-every-incident)
- ADR-003, ADR-019
