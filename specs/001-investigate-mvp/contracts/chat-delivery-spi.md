# Contract: Chat Delivery SPI v1 and Mattermost message format

**Package**: `backend/packages/delivery` (`roottrail-delivery`; sub-packages `roottrail_delivery.spi`
and `roottrail_delivery.mattermost`) | **Version**: `1.0` | Spec: FR-020 to
FR-023, FR-028, FR-029, FR-036, FR-037, FR-039, FR-040, FR-043 | Research: R13, R14, R20, R21

The investigation core produces a channel-agnostic `RcaMessage`; the delivery package chooses the
channel from the service's posting mode at delivery time and calls the `ChatDelivery`
implementation. Mattermost is the only implementation at MVP; Slack/Teams implementations can be
added later without changing the core (FR-020).

## Interface

```python
# roottrail_delivery/spi/ (abridged; FrozenModel = pydantic BaseModel, frozen=True, extra="forbid")
class ChatDelivery(Protocol):
    @property
    def platform(self) -> str: ...  # "mattermost"
    async def post(self, channel: ChannelRef, message: RcaMessage) -> DeliveryReceipt: ...
    async def update(self, original: DeliveryReceipt, message: RcaMessage) -> DeliveryReceipt: ...
    async def reply(
        self, root: DeliveryReceipt, markdown: str
    ) -> DeliveryReceipt: ...  # late alerts, auto-resolved
    async def send_direct(
        self, user: UserRef, markdown: str
    ) -> None: ...  # grade reminder (FR-029)

    # every method raises DeliveryError subclasses only


class DeliveryReceipt(FrozenModel):
    platform: str
    channel: ChannelRef
    post_id: str  # platform post id
    root_id: str | None = None  # thread root for replies


class RcaMessage(FrozenModel):
    investigation_id: uuid.UUID
    service_key: str
    mode: PostingMode
    alerts: tuple[AlertLine, ...]
    outcome: Outcome
    top_hypotheses: Annotated[tuple[HypothesisLine, ...], Field(max_length=3)]
    key_evidence: tuple[EvidenceLink, ...]
    next_steps: tuple[str, ...]
    similar: tuple[SimilarIncidentLine, ...]
    limitations: tuple[str, ...]
    verification: VerificationStatus  # VERIFIED | UNVERIFIED_* | NOT_APPLICABLE
    investigation_url: AnyUrl
    actions: tuple[InteractiveAction, ...]


class InteractiveAction(StrEnum):
    ACKNOWLEDGE = "ACKNOWLEDGE"
    GRADE_CORRECT = "GRADE_CORRECT"
    GRADE_PARTIAL = "GRADE_PARTIAL"
    GRADE_WRONG = "GRADE_WRONG"
    USEFUL = "USEFUL"
    NOT_USEFUL = "NOT_USEFUL"


class DeliveryError(Exception): ...  # base; never carries the bot token (D4)


class Retryable(DeliveryError):
    retry_after: float | None  # seconds, from 429 Retry-After


class Permanent(DeliveryError): ...
```

`Retryable` and `Permanent` are the only concrete subclasses (the closed set; other exceptions are
wrapped with `raise ... from None`). `Retryable` (5xx, timeouts, 429) is retried with exponential
backoff 5 s → 5 min, max 12 attempts; `Permanent` (403 bot not in channel, 404 channel) fails
immediately with a visible status (FR-023).

Inbound grading callbacks (the grade dialog submission and the Useful/Not useful Confirm) are
normalised by the platform adapter into a `roottrail_domain.model` `GradeSubmission(investigation_id,
channel=MATTERMOST, verdict=None, actual_root_cause=None, actual_category=None, usefulness=None,
postmortem_url=None, postmortem_text=None)` (frozen Pydantic value; raw human text) only after the
user-bound, single-use callback checks below have passed and the resolved SSO identity belongs to
one of the service's owning groups (FR-040). The adapter passes it, with the resolved `Caller` as
the grader, through the `roottrail_domain.ports` protocol `GradeRecorder.record(submission, caller)`.
The implementation, `roottrail_knowledge.grading.GradeService`, builds the `GradeCommand` from it
(the channel's text limits included: 3,000 characters of postmortem text from Mattermost, 20,000
from the web), redacts the text fields and stores the grade, so grading logic is platform-agnostic.
The clicking Mattermost user id is not part of the submission; the adapter stores it separately as
the investigation's resolver chat user (grade reminder DM, FR-029). The **Acknowledge** button is normalised into
`AcknowledgeCommand(investigation_id, platform_user_id, at)` (`at`: timezone-aware `datetime`) and
recorded by `roottrail_investigation.ack` with source `MATTERMOST_ACKNOWLEDGE`; grade and usefulness actions also
count as a human acknowledgement (`ROOTTRAIL_ACTION`). Each alert keeps the earliest acknowledgement
(FR-036, research R20).

## Mattermost mapping

`roottrail_delivery.mattermost` calls the Mattermost REST API v4 with an async httpx client, every
request passing through the injected `ChatWriteGuard`.

| Concern | Mattermost API |
|---|---|
| Identity | Bot account; personal access token from K8s Secret `roottrail-mattermost`, mounted in `roottrail-worker` (all calls) and in `roottrail-api` (only the three callback follow-ups through the `CALLBACK_ONLY` guard profile, plan P18) |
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
the dialog (verdict preselected; actual cause required unless Correct; usefulness optional;
optional postmortem link (`text` element, subtype `url`, max 2,048) and postmortem text
(`textarea`, max 3,000 characters, Mattermost's limit; longer postmortems are attached in the web
UI) (FR-043); the postmortem is redacted by `GradeService` before storage and the link is never
fetched);
**Acknowledge**, **Useful** and **Not useful** answer with an ephemeral confirmation post, visible
only to the clicking user, with one **Confirm** button. The dialog submission or the Confirm press is
the state-changing callback (FR-039).

### Callback security

Two kinds of signed context (FR-039, research R13); the HMAC key comes from a K8s Secret and is
rotatable (two keys accepted during rotation). Each signature input starts with its own domain
separator (`roottrail-opener-v1|`, `roottrail-callback-v1|`), so one kind can never verify as the
other (security review L3):

| Step | Context | Signature input | Expiry | Single-use |
|---|---|---|---|---|
| Opener (button on the channel post) | `{investigationId, action, exp, sig}` | `roottrail-opener-v1|investigationId|action|exp` | posted time + 30 days | no (opens nothing but a per-user step) |
| State-changing (dialog `state`, ephemeral **Confirm** button) | `{investigationId, action, mattermostUserId, nonce, exp, sig}` | `roottrail-callback-v1|investigationId|action|mattermostUserId|nonce|exp` | issued time + 10 min | yes: nonce stored in `callback_nonce`, marked used atomically |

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

**Which process calls Mattermost (plan P15, P18; research R13)**: `roottrail-worker` makes every
delivery, retry and reminder call. Callbacks are received by `roottrail-api`, which verifies the
signed context, nonce and expiry itself and then makes the three Mattermost calls a callback needs
directly, through `MattermostCallbackClient` (the bot token is mounted in both processes):

| Call | Method + path | Audit |
|---|---|---|
| Resolve the clicking user (SSO mapping) | `GET /api/v4/users/{id}` | `EXTERNAL_CALL` `READ` |
| Open the grade dialog with the callback's `trigger_id` | `POST /api/v4/actions/dialogs/open` | `EXTERNAL_CALL` `WRITE`, `approved=true` |
| Send the ephemeral **Confirm** to the clicking user | `POST /api/v4/posts/ephemeral` | `EXTERNAL_CALL` `WRITE`, `approved=true` |

`MattermostCallbackClient` passes every request through the `ChatWriteGuard` in its `CALLBACK_ONLY`
profile, whose allow-list is exactly these three method + path pairs: any other request (for
example `POST /api/v4/posts`) is refused before it is sent (`ReadOnlyViolation`) and audited as
`EXTERNAL_CALL_BLOCKED`. The API's NetworkPolicy allows egress to Mattermost for these calls; the
API still has no connector, model or Kubernetes access. Callbacks never use the `worker_call` queue.
If Mattermost fails or times out, the callback records nothing and issues no nonce (the user can
press the button again).

## Contract tests (reusable SPI suite)

Every `ChatDelivery` implementation MUST pass the reusable pytest base class `ChatDeliveryContractSuite`
in `backend/packages/delivery/src/roottrail_delivery/testing/contract.py` (task T091a; the `testing`
sub-package is excluded from the wheel), in the same way connectors pass `ConnectorContractSuite`
(connector-spi.md). The Mattermost implementation's test subclasses it with respx stubbing the
Mattermost API (T067); a future Slack or Teams adapter subclasses it against its own stub. The suite
covers:

| # | Guarantee |
|---|---|
| D1 | `post` returns a `DeliveryReceipt` with the platform's post id; the message carries outcome, top hypotheses with confidence, evidence links, next steps, similar incidents (with postmortem link when present), limitations and the investigation link (FR-021) |
| D2 | `update` and `reply` address the original post / thread from the receipt |
| D3 | `send_direct` targets only the given user (grade reminder, FR-029) |
| D4 | Error mapping: 5xx, timeouts and 429 → `Retryable` (429 honours `Retry-After`); 403/404 → `Permanent`; no secret (bot token) in exception messages |
| D5 | Rendering: `[SHADOW]` tag in shadow mode; the "UNVERIFIED - partial" label for `UNVERIFIED_*`; insufficient-evidence and partial-budget layouts |
| D6 | Interactive actions: every action button carries an opener context only (no nonce); the state-changing step is user-bound and single-use (FR-039) |
| D7 | Every outbound call goes through the injected write guard (`ChatWriteGuard`); a call it refuses (`ReadOnlyViolation`) performs no request and surfaces as `Permanent`; with the `CALLBACK_ONLY` profile (the API's `MattermostCallbackClient`, P18) only `GET /api/v4/users/{id}`, `POST /api/v4/actions/dialogs/open` and `POST /api/v4/posts/ephemeral` pass |
| D8 | Cancellation: a cancelled task (`asyncio` cancellation or `asyncio.timeout` expiry) raises promptly and leaves no partial post recorded as delivered |
