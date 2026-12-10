# ADR-018: Intake hardening: source allow-list, per-source rate limit, per-service hourly cap

- **Status**: Accepted
- **Date**: 2026-12-09
- **Deciders**: Product owner
- **Covers**: P7, FR-041, FR-004, SC-002, SC-009; R4; follow-up FU-1; constitution Principle VII

## Context

Alert webhooks are machine endpoints reachable by alert sources. A leaked token, a misbehaving
source or an alert storm could flood intake and start many costly investigations. FR-041 (P7)
requires, per alert source, a network allow-list in addition to tokens, a rate limit and an audit
event for failed authentication, and per service an hourly investigation cap with a visible
"capped" status.

## Decision

- Alert sources are declared in Helm values (`roottrail.alert-sources.<name>`: type, token Secret,
  `allowed-cidrs`, `rate-limit`). Before parsing, a FastAPI dependency on the intake router checks:
  1. the caller address (from the trusted Ingress `X-Forwarded-For` hop) is in `allowed-cidrs`,
     else 403;
  2. the bearer token (constant-time compare, `hmac.compare_digest`), else 401;
  3. a per-source token bucket, default **10 requests/s, burst 50**, else 429 with `Retry-After`.
- Failures of 1 and 2 write a `WEBHOOK_AUTH_REJECTED` audit event, de-duplicated to one per source
  address and reason per minute; 429s are only counted in metrics. A NetworkPolicy limits ingress to
  `roottrail-api` to the Ingress controller.
- **Per-service hourly cap**: inside the advisory-locked grouping transaction, opening a new
  investigation requires `count(investigations started for the service in the last 60 min) <
  service.max_investigations_per_hour` (default **20**). At the cap the alert is still recorded,
  deduplicated and correlated, gets `intake_disposition=CAPPED` ("not investigated (capped)"),
  joins an open group if one exists, and counts as not auto-triaged.
- The rate limit is in memory per replica for the pilot, so the effective limit is
  `rate-limit x replicas` (accepted by the product owner, 2026-12-09).

## Consequences

### Positive

- Unknown networks, bad tokens and floods are rejected before parsing; cost per service is bounded.
- Capped alerts stay visible and are reflected in the KPIs.

### Negative

- The per-replica rate limit grows with replicas. Follow-up **FU-1** (owner: tech lead): move it to
  a shared Postgres-backed limit before scaling beyond the pilot replica count or services.
- Alerts above the cap are not investigated.

## Alternatives considered

The research record lists alternatives for deduplication and correlation (*topology/causal
correlation across services*: deferred; *embedding similarity for grouping*: rejected;
*delegating dedup to Alertmanager grouping alone*: rejected), none for the hardening controls
themselves. The shared rate limit is deferred, not rejected (FU-1).

## References

- [research.md R4](../../specs/001-investigate-mvp/research.md#r4-alert-fingerprint-deduplication-and-correlation)
- [plan.md, P7, Decided defaults and FU-1](../../specs/001-investigate-mvp/plan.md#decided-defaults-product-owner-2026-12-09-and-2026-12-10-configurable-tuned-in-shadow-mode)
- [spec.md FR-041](../../specs/001-investigate-mvp/spec.md#functional-requirements)
- ADR-009
