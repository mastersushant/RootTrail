# ADR-016: User-bound, single-use Mattermost callbacks; two-click Acknowledge and rating

- **Status**: Accepted
- **Date**: 2026-12-09
- **Deciders**: Product owner
- **Covers**: P7, FR-039, FR-036; R13, R14; spec clarifications 2026-12-09 (anti-replay, two
  clicks accepted); constitution Principle VII
- **Relations**: Extends ADR-007

## Context

Mattermost does not sign interactive-message requests. A signed button context (ADR-007) on a
channel post can be replayed by anyone who sees the payload, and it is not bound to the person who
clicks. FR-039 requires callbacks bound by signature to the investigation, the action and the
acting user, and usable once.

## Decision

- The buttons on the channel post are **openers** only and change nothing. Their context
  `{investigationId, action, exp, sig}` is verified, the clicking Mattermost `user_id` is resolved
  to an SSO identity (`GET /api/v4/users/{id}` to username/email) and checked against the
  service's owning groups (ADR-017).
- RootTrail then issues a **user-bound, single-use** second step: the grade dialog (whose `state`
  carries the context) or, for **Acknowledge**, **Useful** and **Not useful**, an ephemeral post
  visible only to the clicking user with one **Confirm** button.
- Second-step context: `{investigationId, action, mattermostUserId, nonce, exp, sig}` with
  `sig = HMAC-SHA256(key, investigationId|action|mattermostUserId|nonce|exp)`; the nonce is stored
  in `callback_nonce`.
- The state-changing handler verifies signature and expiry (10 min for the second step), that the
  request's `user_id` equals `mattermostUserId`, and atomically marks the nonce used. Any failure
  returns 401/409, records nothing and writes a `CALLBACK_REJECTED` audit event.
- Grades are recorded with `channel=MATTERMOST`. The acknowledgement time (FR-036) is the time of
  the accepted **Confirm** press.

## Consequences

### Positive

- Replayed or forwarded payloads cannot record grades, ratings or acknowledgements, and a user
  outside the service's owning groups cannot act.

### Negative

- **Acknowledge**, **Useful** and **Not useful** take two clicks (accepted by the product owner,
  2026-12-09; plan risk 10 closed); the grading rate (SC-008) is watched in shadow mode.
- The API must call Mattermost for user lookup, dialog open and the ephemeral Confirm (see
  ADR-024 for where those calls run).

## Alternatives considered

The research record lists no alternative to the anti-replay design itself; the delivery
alternatives (slash commands, a Mattermost plugin, incoming webhooks) are in ADR-007.

## References

- [research.md R13](../../specs/001-investigate-mvp/research.md#r13-mattermost-delivery-and-interactive-grading)
- [plan.md, P7 and Open risk 10](../../specs/001-investigate-mvp/plan.md#open-risks-and-questions-for-the-product-owner)
- [spec.md FR-036, FR-039](../../specs/001-investigate-mvp/spec.md#functional-requirements)
- [spec.md, Clarifications session 2026-12-09](../../specs/001-investigate-mvp/spec.md#session-2026-12-09)
- ADR-007, ADR-017, ADR-024
