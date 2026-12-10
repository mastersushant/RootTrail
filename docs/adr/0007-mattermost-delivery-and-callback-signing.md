# ADR-007: Mattermost delivery behind a chat-delivery SPI, with signed callback context

- **Status**: Accepted
- **Date**: 2026-12-09
- **Deciders**: Product owner
- **Covers**: R13; FR-006, FR-020 to FR-023, FR-028, FR-029; spec clarification 2026-12-08
  (Mattermost only); constitution Principles III, VI and VII
- **Relations**: Extended by ADR-016 (user-bound, single-use callbacks); related: ADR-024 (which
  process calls Mattermost)

## Context

Mattermost (self-hosted) is the only chat platform at MVP; Slack and Teams must be addable later
behind a chat-delivery interface. RCAs are posted by a bot, and grading and usefulness are
collected through interactive buttons. Mattermost does not sign interactive-message requests, so
callbacks need their own authenticity check. Chat posts are the one approved write action type
(FR-006) and must be policy-checked and audited.

## Decision

- `roottrail_delivery` package with a `ChatDelivery` SPI (`roottrail_delivery.spi`, contract
  `contracts/chat-delivery-spi.md`, contract suite D1-D8) and one implementation,
  `MattermostChatDelivery` (`roottrail_delivery.mattermost`, httpx async).
- **Posting**: bot personal access token (K8s Secret); `POST /api/v4/posts` with Markdown and
  `props.attachments` carrying buttons **Acknowledge**, **Correct**, **Partially correct**,
  **Wrong**, **Useful**, **Not useful** and a link to the investigation. Updates are thread
  replies (`root_id`) or post edits (`PUT /api/v4/posts/{id}/patch`).
- **Callback signing**: RootTrail signs its own button context
  `{investigationId, action, exp, sig}` (HMAC); the handler verifies signature and expiry before
  acting. Signed button context expires after 30 days; later grading uses the web UI.
- **Actual cause entry**: grade buttons open an interactive dialog
  (`POST /api/v4/actions/dialogs/open` with the callback's `trigger_id`).
- **Retries** (FR-023): `delivery_attempt` rows, exponential backoff 5 s to 5 min, at most 12
  attempts over about 1 h, through the Postgres queue pattern in `roottrail-worker`.
- **Shadow vs. assist**: the channel is chosen from the service's posting mode at delivery time.
- **Process**: `roottrail-worker` makes the delivery, retry and reminder calls; the three callback
  follow-ups run in `roottrail-api` (ADR-024).
- **Reminders** (FR-029): hourly task; one DM to the resolver 24 h after resolution, else a reply in
  the RCA's own thread (never the incident channel for a SHADOW service).
- **Writes are policy-gated and audited**: every request passes a `roottrail_safety.policy`
  `ChatWriteGuard` with a wire allow-list (`POST /api/v4/posts`, `PUT /api/v4/posts/{id}/patch`,
  `POST /api/v4/posts/ephemeral`, `POST /api/v4/actions/dialogs/open`,
  `POST /api/v4/channels/direct`, `GET /api/v4/users/{id}`); posts only to the service's
  configured channels or a DM to its resolver, and only while the kill switch allows. Each call is
  an `EXTERNAL_CALL` audit event (`WRITE`, `approved=true` for posts); anything else is
  `EXTERNAL_CALL_BLOCKED`.

## Consequences

### Positive

- Only self-hosted Mattermost APIs; another chat platform is a new SPI implementation.
- The dialog is the supported way to collect free text from a button press.

### Negative

- Mattermost admin changes are prerequisites: bot account, channel membership, and
  `ServiceSettings.AllowedUntrustedInternalConnections` for callbacks.
- Usernames/emails must match between Mattermost and SSO for identity mapping.

## Alternatives considered

- *Slash commands for grading*: rejected; worse UX, no inline context.
- *A Mattermost plugin*: rejected for MVP; Go plugin to build, deploy and upgrade with the server;
  the REST API plus interactive messages suffice.
- *Incoming webhooks for posting*: rejected; no thread control, no bot identity for edits.

## References

- [research.md R13](../../specs/001-investigate-mvp/research.md#r13-mattermost-delivery-and-interactive-grading)
- [plan.md, Open risks 6 and 7](../../specs/001-investigate-mvp/plan.md#open-risks-and-questions-for-the-product-owner)
- [spec.md FR-006, FR-020 to FR-023, FR-028, FR-029](../../specs/001-investigate-mvp/spec.md#functional-requirements)
- [Constitution, Principle III](../../.specify/memory/constitution.md#iii-humans-set-policy-agents-do-toil-earned-autonomy)
- ADR-016, ADR-024
