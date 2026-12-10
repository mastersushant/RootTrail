# ADR-021: Shadow to assist accuracy gate from stored grades

- **Status**: Accepted
- **Date**: 2026-12-10
- **Deciders**: Product owner
- **Covers**: P11, FR-044, FR-022, SC-003; R24, R20; constitution Principles III and IV
- **Relations**: Extended by ADR-023

## Context

Principle III requires autonomy grants to be per action type and service, justified by measured
accuracy and revocable instantly. In this feature the only graduated grant is exposing RCAs in a
service's incident channel (assist mode) instead of a private shadow channel. Before this decision,
the switch was an operator decision only (FR-022).

## Decision

- `PostingModeService` (`investigation.catalog`) applies SHADOW to ASSIST only when `AssistGate`
  reports the gate met: top-1 accuracy >= `roottrail.posting-mode.assist-gate.min-top1-accuracy`
  (default **0.50**) over >= `min-graded` (default **20**) graded RCAs of that service delivered in
  shadow mode (`delivery_attempt.posting_mode_at_delivery = SHADOW`) within `lookback-days`
  (default **90**), using the latest verdict per investigation and skipping
  `excluded_from_accuracy` (ADR-014).
- The figures come from the `domain` port `ShadowAccuracySource`, implemented by `knowledge.kpi`
  with the same SQL as the published KPI.
- The request must carry an operator reason. If the gate is not met: 409
  `POSTING_MODE_CHANGE_REFUSED` with the figures (`AssistGateStatus`), mode unchanged, refusal
  audited. An applied switch writes `POSTING_MODE_CHANGED` with the reason and the figures.
- ASSIST to SHADOW is always applied (instant revocation).
- The startup validator rejects thresholds below 0.50 / 20 outside the `local` and `test`
  profiles: the pilot can tighten but not loosen the gate.
- `GET /services/{key}/assist-gate` returns the live figures.

## Consequences

### Positive

- The grant is measured, not claimed, tied to the shadow-exit target of SC-003 (50%) on a minimum
  sample; a human stays accountable through the reason.

### Negative

- Low-volume services may take months to reach 20 graded shadow RCAs (addressed by ADR-023).

## Alternatives considered

- *Operator decision only*: rejected; not justified by measured accuracy (Principle III).
- *Automatic switch once the gate is met*: rejected; humans set policy; teams must be ready to
  receive RCAs.
- *Lowering the thresholds per service*: rejected; the pilot floor of 0.50 / 20 must hold.
- *Accuracy over all modes*: rejected; assist-mode grades would justify the grant after the fact.

## References

- [research.md R24](../../specs/001-investigate-mvp/research.md#r24-shadow--assist-accuracy-gate-principle-iii-fr-044)
- [research.md R20](../../specs/001-investigate-mvp/research.md#r20-kpi-computation-fr-031)
- [plan.md, P11 and Decided defaults](../../specs/001-investigate-mvp/plan.md#platform-deployment-and-scope-decisions-product-owner-2026-12-09-and-2026-12-10)
- [spec.md FR-022, FR-044](../../specs/001-investigate-mvp/spec.md#functional-requirements)
- [Constitution, Principle III](../../.specify/memory/constitution.md#iii-humans-set-policy-agents-do-toil-earned-autonomy)
- ADR-014, ADR-023
