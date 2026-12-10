# Contract: Chat Delivery SPI v1 and Mattermost message format

**Module**: `api/delivery` (packages `spi` and `mattermost`) | **Version**: `1.0` | Spec: FR-020 to
FR-023, FR-028, FR-029, FR-036, FR-037, FR-039, FR-040 | Research: R13, R14, R20, R21

The investigation core produces a channel-agnostic `RcaMessage`; the delivery module chooses the
channel from the service's posting mode at delivery time and calls the `ChatDelivery`
implementation. Mattermost is the only implementation at MVP; Slack/Teams implementations can be
added later without changing the core (FR-020).

## Interface

```java
public interface ChatDelivery {
    String platform();                                           // "mattermost"
    DeliveryReceipt post(ChannelRef channel, RcaMessage message) throws DeliveryException;
    DeliveryReceipt update(DeliveryReceipt original, RcaMessage message) throws DeliveryException;
    DeliveryReceipt reply(DeliveryReceipt root, String markdown) throws DeliveryException;  // late alerts, auto-resolved
    void sendDirect(UserRef user, String markdown) throws DeliveryException;                // grade reminder (FR-029)
}

public record RcaMessage(UUID investigationId, String serviceKey, PostingMode mode,
        List<AlertLine> alerts, Outcome outcome, List<HypothesisLine> topHypotheses /* ≤3 */,
        List<EvidenceLink> keyEvidence, List<String> nextSteps, List<SimilarIncidentLine> similar,
        List<String> limitations, VerificationStatus verification /* VERIFIED | UNVERIFIED_* | NOT_APPLICABLE */,
        URI investigationUrl, List<InteractiveAction> actions) {}

public enum InteractiveAction { ACKNOWLEDGE, GRADE_CORRECT, GRADE_PARTIAL, GRADE_WRONG, USEFUL, NOT_USEFUL }

public sealed class DeliveryException extends Exception permits Retryable, Permanent {}
```

`Retryable` (5xx, timeouts, 429) is retried with exponential backoff 5 s → 5 min, max 12 attempts;
`Permanent` (403 bot not in channel, 404 channel) fails immediately with a visible status (FR-023).

Inbound grading callbacks are normalised by the platform adapter into
`GradeCommand(investigationId, verdict?, actualCause?, category?, usefulness?, platformUserId,
channel=MATTERMOST)` only after the user-bound, single-use callback checks below have passed and the
resolved SSO identity belongs to one of the service's owning groups (FR-040) and passed through the `domain` port `GradeRecorder` to the `grading` package
of the `knowledge` module, so grading logic is platform-agnostic. The **Acknowledge** button is
normalised into `AcknowledgeCommand(investigationId, platformUserId, at)` and recorded by the `ack`
package of `investigation` with source `MATTERMOST_ACKNOWLEDGE`; grade and usefulness actions also
count as a human acknowledgement (`ROOTTRAIL_ACTION`). Each alert keeps the earliest acknowledgement
(FR-036, research R20).

## Mattermost mapping

| Concern | Mattermost API |
|---|---|
| Identity | Bot account; personal access token from K8s Secret `roottrail-mattermost` |
| Post RCA | `POST /api/v4/posts` `{channel_id, message, props: {attachments: [...]}}` |
| Update RCA | `PUT /api/v4/posts/{post_id}/patch` |
| Thread reply | `POST /api/v4/posts` with `root_id` |
| Direct message | `POST /api/v4/channels/direct` `[botUserId, userId]` then post |
| Resolve user | `GET /api/v4/users/{user_id}` → username/email → SSO subject mapping |
| Button | attachment `actions[]: {id, name, type: "button", integration: {url, context}}` |
| Free-text grade | `POST /api/v4/actions/dialogs/open` `{trigger_id, url, dialog}` |

### Message layout (Markdown message + one attachment)

```text
:mag: RootTrail RCA - <service> - <alertname> (<severity>)   [SHADOW] tag when shadow mode
Outcome: Likely root cause (HIGH 0.82) | Insufficient evidence | Partial (budget: tokens)
         | :warning: UNVERIFIED - partial (verification skipped: deadline) - confidence capped (FR-037)
1. <claim> - HIGH 0.82 - verifier: supported  [E3] [E7] [E9]
2. <claim> - MEDIUM 0.55 - verifier: weakened [E2]
Key evidence: [E3 deploy abc123 at 10:02](link) · [E7 5xx rate](grafana link) · [E9 log signature](link)
Next steps: ...
Similar incidents: INC-1234 (imported, 2026-03) - matched: alertname, category=deploy
Limits: logs source timed out after 20 s
[Open full investigation](https://roottrail.internal/investigations/<id>)
Buttons: [Acknowledge] [Correct] [Partially correct] [Wrong] [Useful] [Not useful]
```

Buttons on the channel post are **openers** and change nothing by themselves. Grade buttons open
the dialog (verdict preselected; actual cause required unless Correct; usefulness optional);
**Acknowledge**, **Useful** and **Not useful** answer with an ephemeral confirmation post, visible
only to the clicking user, with one **Confirm** button. The dialog submission or the Confirm press is
the state-changing callback (FR-039).

### Callback security

Two kinds of signed context (FR-039, research R13); the HMAC key comes from a K8s Secret and is
rotatable (two keys accepted during rotation):

| Step | Context | Signature input | Expiry | Single-use |
|---|---|---|---|---|
| Opener (button on the channel post) | `{investigationId, action, exp, sig}` | `investigationId|action|exp` | posted time + 30 days | no (opens nothing but a per-user step) |
| State-changing (dialog `state`, ephemeral **Confirm** button) | `{investigationId, action, mattermostUserId, nonce, exp, sig}` | `investigationId|action|mattermostUserId|nonce|exp` | issued time + 10 min | yes: nonce stored in `callback_nonce`, marked used atomically |

The state-changing handler accepts the callback only if the signature is valid, `exp` has not
passed, the request's Mattermost `user_id` equals `mattermostUserId`, the nonce exists and is
unused, and the resolved SSO identity may grade this service (FR-040). Any failure → 401 (signature,
expiry, user mismatch) or 409 (nonce already used), nothing is recorded, and a `CALLBACK_REJECTED`
audit event (reason `SIGNATURE_INVALID`, `SIGNATURE_EXPIRED`, `USER_MISMATCH` or `NONCE_REUSED`;
metadata only; data-model AuditEvent) is written. An opener with an invalid or expired signature is
rejected and audited the same way. The nonce is created only when the state-changing step is issued
to the clicking user (dialog opened or ephemeral **Confirm** sent); channel-post openers carry no
nonce. (Intake webhook failures are audited separately as `WEBHOOK_AUTH_REJECTED`.) The callback URL must be reachable from Mattermost; Mattermost
config `ServiceSettings.AllowedUntrustedInternalConnections` must include the RootTrail host.
