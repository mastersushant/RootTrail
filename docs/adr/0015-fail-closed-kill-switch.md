# ADR-015: Fail-closed kill switch with a staleness limit

- **Status**: Accepted
- **Date**: 2026-12-09
- **Deciders**: Product owner
- **Covers**: P7, FR-038, FR-017; R11; constitution Principle VII (Kill switch)
- **Relations**: Extends ADR-004

## Context

The kill switch is signalled through PostgreSQL `LISTEN`/`NOTIFY` with a polling fallback
(ADR-004). If a replica loses its database connection it cannot see an activation; a network
partition could therefore hide a kill switch. FR-038 (security hardening in the MVP, P7) requires
the switch to fail closed, while still halting within the 10 s of FR-017.

## Decision

- `KillSwitchState` (`roottrail_safety.killswitch`) records `confirmedAt`, the last time the
  replica read the `kill_switch` table or received a `NOTIFY` on a live connection.
- If `now - confirmedAt` exceeds `roottrail.kill-switch.max-staleness` (default **6 s**; must be
  < 10 s so FR-017 still holds) or the read fails, the state is `UNCONFIRMED` and is treated exactly
  like an active global kill switch at every enforcement point: no dequeue; intake records new
  alerts as `STOPPED` when it can write at all; running investigations are cancelled and finalised
  as `HALTED` (reason `KILL_SWITCH_UNCONFIRMED`) once the database is reachable again. Until then
  the worker stops all model and connector calls and its lease expires.
- The worker resumes only after a successful read.
- The `roottrail-eval` harness Jobs use the same `KillSwitchGuard` (LISTEN plus poll, fail closed
  on staleness) around their model and embedding calls; an active global switch ends their run as
  failed, with nothing promoted or gated as passed.
- A `roottrail_safety.killswitch` test cuts the DB connection (testcontainers pause) and asserts no
  model or connector call happens after the staleness limit.

## Consequences

### Positive

- A database partition cannot hide an activation.
- No deployment needed; sub-second propagation in the normal path.

### Negative

- A database outage of more than 6 s halts all agent activity, including investigations that
  would otherwise have completed.

## Alternatives considered

- *Kubernetes ConfigMap + reload*: rejected; propagation can take ~1 min.
- *Scaling the deployment to zero*: rejected; needs cluster write rights and loses UI/intake.
- *Redis pub/sub*: rejected; new infra.

## References

- [research.md R11](../../specs/001-investigate-mvp/research.md#r11-kill-switch)
- [plan.md, P7 and Decided defaults](../../specs/001-investigate-mvp/plan.md#platform-deployment-and-scope-decisions-product-owner-2026-12-09-and-2026-12-10)
- [spec.md FR-017, FR-038](../../specs/001-investigate-mvp/spec.md#functional-requirements)
- [Constitution, Principle VII](../../.specify/memory/constitution.md#vii-safe-by-default-non-negotiable)
- ADR-004, ADR-014
