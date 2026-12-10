# ADR-023: Dual-approval assist-gate waiver

- **Status**: Accepted
- **Date**: 2026-12-10
- **Deciders**: Product owner; constitution amendment v1.3.0 approved by the tech lead and product
  lead (Governance); each waiver is approved by the tech-lead and product-lead groups
- **Covers**: P14, P19, FR-045, FR-044, FR-035; R24; constitution Principle III (v1.3.0) and
  Principle IV
- **Relations**: Extends ADR-021

## Context

A low-volume service may take months to collect 20 graded shadow-mode RCAs for the accuracy gate
(ADR-021, FR-044), which had no override (plan risk 14). Principle III, as amended in constitution
v1.3.0, allows an autonomy gate to be bypassed only by a time-limited waiver approved by both the
tech lead and the product lead (two distinct, authenticated approvals), recorded with a reason,
audited and expiring automatically, with measured accuracy still recorded and the grant still
instantly revocable. Before v1.3.0 the waiver relied on Principle IV's release waiver by analogy.

## Decision

- Approvals: `POST /api/v1/services/{key}/assist-gate/waiver-approvals` with a reason. The caller
  must belong to one of `roottrail.benchmark.waiver.approver-groups` (tech lead, product lead);
  the caller's own SSO identity and group are recorded. A second approval by the same user or for
  the same group is refused (409). Approvals are global actions, not limited to owning groups.
- States (`assist_gate_waiver`): `PENDING_APPROVAL` on the first approval; `ACTIVE` when the other
  group approves by a different user, with `expires_at = activated_at +
  roottrail.posting-mode.assist-gate.waiver.validity-days` (default **90**, allowed **1-365**,
  startup validation) and the gate figures at activation stored; `SUPERSEDED` when a renewal
  becomes active; `EXPIRED`; `CANCELLED` (P19).
- While a waiver is active, `AssistGate` reports `met=false, waiverActive=true` and
  `PostingModeService` accepts SHADOW to ASSIST with the operator's reason, writing
  `POSTING_MODE_CHANGED` with `basis=WAIVER`, the waiver id and the current figures. A waiver never
  switches a service by itself.
- `AssistWaiverExpiryTask` in `roottrail-worker` (every 5 minutes) expires waivers past
  `expires_at` (`ASSIST_GATE_WAIVER_EXPIRED`); a service in ASSIST stays only if the gate is met or
  another waiver is active, otherwise it reverts to SHADOW (actor `system`, reason
  `ASSIST_GATE_WAIVER_EXPIRED`).
- **Half-approved waivers** (P19): a `PENDING_APPROVAL` waiver with only one approval is set to
  `CANCELLED` (terminal, `end_reason = PENDING_TIMEOUT`)
  `roottrail.posting-mode.assist-gate.waiver.pending-timeout-days` (default **7**, allowed 1-30)
  after its first approval, audited as `ASSIST_GATE_WAIVER_CANCELLED`; a new waiver needs two new
  approvals.
- Every approval writes `ASSIST_GATE_WAIVER_APPROVED` with the figures. `GET
  /services/{key}/assist-gate` always shows live accuracy and graded count plus the pending or
  active waiver (approvers, reasons, expiry). ASSIST to SHADOW stays instantly available.

## Consequences

### Positive

- Low-volume services can reach assist mode under accountable, time-bound, audited approval; the
  measured accuracy stays visible and recorded.
- An old half-approval cannot be completed weeks later against changed figures.

### Negative

- Services can run in assist mode without measured accuracy for up to the validity period;
  waived services' accuracy must be watched in the KPIs.

## Alternatives considered

- *A single-approver or operator-only override for low-volume services*: rejected; Principles III
  (v1.3.0) and IV require both the tech lead and the product lead; the product owner chose the
  dual-approval waiver (plan risk 14 closed).
- *A waiver without expiry*: rejected; the exception would outlive the evidence it was based on.
- *Lowering the thresholds per service*: rejected; the pilot floor of 0.50 / 20 must hold.

## References

- [research.md R24](../../specs/001-investigate-mvp/research.md#r24-shadow--assist-accuracy-gate-principle-iii-fr-044)
- [plan.md, P14, P19 and Open risk 14](../../specs/001-investigate-mvp/plan.md#platform-deployment-and-scope-decisions-product-owner-2026-12-09-and-2026-12-10)
- [spec.md FR-044, FR-045](../../specs/001-investigate-mvp/spec.md#functional-requirements)
- [Constitution, Principle III](../../.specify/memory/constitution.md#iii-humans-set-policy-agents-do-toil-earned-autonomy)
- ADR-019 (memory-promotion waiver pattern), ADR-021
