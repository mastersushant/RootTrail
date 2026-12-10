# ADR-014: Verifier reserve before GATHER; "UNVERIFIED - partial" label and confidence cap

- **Status**: Accepted
- **Date**: 2026-12-09 (minimum budgets confirmed 2026-12-10, P12)
- **Deciders**: Product owner; constitution amendment v1.1.0 approved by the tech lead and product
  lead (Governance)
- **Covers**: P8, P12; FR-013, FR-016, FR-037; R1, R5, R17, R19, R20; constitution Principle II
  (v1.1.0)

## Context

Principle II requires adversarial verification of every RCA. Without a reservation, evidence
gathering could exhaust the budget and skip VERIFY. Some cases (kill switch, hard deadline) can
still prevent verification; the product owner chose to deliver a clearly labelled partial result
in those cases, which needed a constitution amendment (v1.1.0).

## Decision

- **Reserves**: at investigation start a **verifier reserve** (default 90 s wall clock + 12,000
  tokens + the verifier's falsification tool calls; `roottrail.budget.verifier-reserve.{seconds,
  tokens}`, copied into `investigation.budget_snapshot`) and a **report reserve** (45 s, 8,000
  tokens) are deducted. PLAN, GATHER, REFINE and HYPOTHESIZE see only `budget - verifierReserve -
  reportReserve`; ordinary budget exhaustion never skips VERIFY.
- **Budget ledger**: `BudgetLedger` (`roottrail_safety.budget`) is the only path to spend;
  reserve-then-settle for tokens, a counter for tool calls, `asyncio.timeout()` deadlines.
- **Minimum service budget** (P12, confirmed 2026-12-10): 180 s wall clock and 30,000 tokens with
  the default reserves (in general reserves + 45 s and reserves + 10,000 tokens), validated at
  onboarding and on every change.
- **Unverified**: only the kill switch (or its fail-closed equivalent) or the hard wall-clock
  deadline can still skip VERIFY. Then `verification_status=UNVERIFIED_KILL_SWITCH|
  UNVERIFIED_DEADLINE`, every adjusted score is capped at
  `roottrail.verification.unverified-confidence-cap` (default 0.49, band at most LOW; values of
  0.5 or more rejected at startup; the reporting threshold is applied before the cap), the RCA is
  labelled **"UNVERIFIED - partial"** and `excluded_from_accuracy` is set: it is left out of
  top-1 accuracy KPIs and benchmark accuracy and counted separately (`unverified_count`).
- A deadline-unverified RCA is posted with the label; a kill-switch-unverified one is `HALTED` and
  shown only in the UI.

## Consequences

### Positive

- Verification runs for every RCA except kill-switch and hard-deadline cases, and those are
  visibly labelled, low-confidence and kept out of accuracy figures.

### Negative

- Less budget for evidence gathering; services cannot be configured below the minimum budget.
- Unverified RCAs reduce the graded sample for accuracy KPIs and the assist gate (ADR-021).

## Alternatives considered

- *Post-hoc accounting only (log usage, alert on overspend)*: rejected; violates "enforced limits".
- *Rate limiting at the vLLM/gateway level (e.g. a LiteLLM proxy with keys per investigation)*:
  rejected; adds a service and cannot see tool calls or wall clock.
- *Distributed ledger in Postgres per call*: rejected; extra latency per call with no benefit since
  one worker owns an investigation.

## References

- [research.md R5](../../specs/001-investigate-mvp/research.md#r5-budget-enforcement-mechanism)
- [research.md R1](../../specs/001-investigate-mvp/research.md#r1-agent-loop-design)
- [research.md R19](../../specs/001-investigate-mvp/research.md#r19-confidence-calibration)
- [plan.md, P8, P12 and Decided defaults](../../specs/001-investigate-mvp/plan.md#platform-deployment-and-scope-decisions-product-owner-2026-12-09-and-2026-12-10)
- [spec.md FR-013, FR-016, FR-037](../../specs/001-investigate-mvp/spec.md#functional-requirements)
- [Constitution, Principle II](../../.specify/memory/constitution.md#ii-evidence-before-answers)
- ADR-002, ADR-015
