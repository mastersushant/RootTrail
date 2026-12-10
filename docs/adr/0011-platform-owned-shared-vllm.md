# ADR-011: Platform-owned shared vLLM; RootTrail is a client

- **Status**: Accepted
- **Date**: 2026-12-09
- **Deciders**: Product owner
- **Covers**: P2; R7; FR-019; constitution Principle I
- **Relations**: Extends ADR-006

## Context

LLM inference must run on self-hosted models inside our boundary (Principle I, FR-019). GPU
capacity is scarce and shared across teams; serving models is a platform concern rather than a
RootTrail one.

## Decision

- vLLM is owned and run by the **platform team** as a shared in-boundary inference service,
  including its GPU capacity.
- RootTrail is a client: per-role model profiles (ADR-006) point at the platform service with
  RootTrail-specific, platform-issued API keys and per-role quotas agreed with the platform team.
- The RootTrail Helm chart ships **no vLLM and no GPU workloads**.
- The vLLM API keys are mounted only in `roottrail-worker` (ADR-024). The config validator still
  rejects model hosts outside the allowed in-cluster/private CIDRs, and the egress NetworkPolicy
  blocks the internet.

## Consequences

### Positive

- No GPU scheduling, model serving or upgrades in the RootTrail chart.
- Quotas per role make RootTrail's share of the shared service explicit.

### Negative

- GPU sizing and serving capacity are a platform-team dependency: the 10-minute time-to-RCA
  target depends on the throughput of the shared service for about 10 concurrent investigations
  within RootTrail's per-role quotas (plan risk 5).
- Model choice per role is still decided on the benchmark in the foundation phase.

## Alternatives considered

The plan records no alternative to P2 (the chart would otherwise have to ship and operate vLLM and
GPU workloads itself). ADR-006 lists the rejected gateway alternatives (LiteLLM proxy, vendor SDKs).

## References

- [plan.md, P2](../../specs/001-investigate-mvp/plan.md#platform-deployment-and-scope-decisions-product-owner-2026-12-09-and-2026-12-10)
- [plan.md, Open risk 5](../../specs/001-investigate-mvp/plan.md#open-risks-and-questions-for-the-product-owner)
- [research.md R7](../../specs/001-investigate-mvp/research.md#r7-model-abstraction-and-per-task-routing)
- [spec.md FR-019](../../specs/001-investigate-mvp/spec.md#functional-requirements)
- ADR-006, ADR-024
