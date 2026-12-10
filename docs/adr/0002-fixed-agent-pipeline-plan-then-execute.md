# ADR-002: Fixed agent pipeline (plan-then-execute) instead of a ReAct loop

- **Status**: Accepted
- **Date**: 2026-12-09 (refuted-leader re-verification and minimum budgets confirmed
  2026-12-10, P12)
- **Deciders**: Product owner
- **Covers**: R1, P12, FR-010 to FR-014, FR-016, FR-037; constitution Principles II and VII

## Context

RootTrail must produce a ranked, evidence-cited RCA with an adversarial verification step
(Principle II, FR-010 to FR-013), under enforced budgets (FR-016), from evidence that is untrusted
text (Principle VII, FR-008). The loop design decides whether every step is auditable, replayable
on recorded evidence and bounded.

## Decision

A fixed, code-defined state machine in `roottrail_investigation.pipeline` (plain Python, not a
framework graph): INTAKE, CONTEXT, PLAN, GATHER, REFINE (rounds up to `maxRounds`, default 3),
HYPOTHESIZE, VERIFY, RANK/CALIBRATE, REPORT, DELIVER.

- Each model phase is a role (`planner`, `analyst`, `verifier`, `summarizer`) with its own prompt
  template, model route (ADR-006), structured-output schema and tool set. Only PLAN/REFINE/VERIFY
  emit typed query intents; the model never executes anything.
- GATHER is a deterministic executor: each intent is validated by `roottrail_safety.policy`
  (schema, tool allow-list, service scope, read-only, budget), executed through the connector SPI,
  redacted, stored as `EvidenceItem`s (`E1`, `E2`, ...) and summarised deterministically.
- HYPOTHESIZE emits up to 5 hypotheses with non-empty citations; RANK/CALIBRATE drops any with no
  valid citation (FR-011) and returns `INSUFFICIENT_EVIDENCE` when nothing passes the threshold.
- VERIFY tries to falsify the leader (and any hypothesis within 0.1 of it): `supported`,
  `weakened` or `refuted`. **Refuted leader** (P12): one extra pass on the new leader, bounded by
  the remaining verifier reserve and the deadline; if it cannot run or refutes it too, the outcome
  is `INSUFFICIENT_EVIDENCE`. Rank 1 of a verified RCA is always `supported` or `weakened`.
- REPORT renders from structured data; an optional summary may only reference hypothesis ids.
- Budget exhaustion before VERIFY jumps to HYPOTHESIZE and VERIFY with the evidence so far; the
  verifier and report reserves are held back (ADR-014). Confirmed minimum per-service budget:
  180 s wall clock and 30,000 tokens (reserves + 45 s, reserves + 10,000 tokens).

## Consequences

### Positive

- Every step is auditable, testable in isolation, replayable against recorded evidence (benchmark)
  and cheap to bound.
- Separating model planning from deterministic, policy-checked execution makes injection isolation
  enforceable (ADR-003); structured outputs make citation validation mechanical.

### Negative

- Less flexible than an open-ended agent; new investigation strategies need code changes to the
  phases.
- A refuted leader with no reserve left yields "insufficient evidence" rather than a weaker answer.

## Alternatives considered

- *Free-form ReAct/tool-calling loop (model picks tools directly from evidence-laden context)*:
  rejected; untrusted evidence text would steer tool calls directly, steps are unbounded, and
  replays are non-deterministic.
- *Multi-agent swarm with specialist agents per datasource talking via A2A*: rejected for MVP;
  more moving parts and cost with no accuracy evidence yet. The phase boundaries are where
  specialists can later be plugged in.
- *Single "do everything" prompt*: rejected; no adversarial step, no bounded evidence, poor
  citation discipline.

## References

- [research.md R1](../../specs/001-investigate-mvp/research.md#r1-agent-loop-design)
- [research.md R19](../../specs/001-investigate-mvp/research.md#r19-confidence-calibration)
- [plan.md, P12 and Decided defaults](../../specs/001-investigate-mvp/plan.md#platform-deployment-and-scope-decisions-product-owner-2026-12-09-and-2026-12-10)
- [spec.md FR-010 to FR-016, FR-037](../../specs/001-investigate-mvp/spec.md#functional-requirements)
- [Constitution, Principle II](../../.specify/memory/constitution.md#ii-evidence-before-answers)
- ADR-003, ADR-006, ADR-014
