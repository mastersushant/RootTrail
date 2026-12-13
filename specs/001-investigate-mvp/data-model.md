# Data Model: RootTrail Investigate MVP

**Feature**: `001-investigate-mvp` | **Date**: 2026-12-09 | **Plan**: [plan.md](./plan.md)

All persistent data lives in PostgreSQL (one database, schema `roottrail`) with the `vector`
extension. Schema changes go through Alembic migrations (research R9): revision files in
`backend/packages/app/migrations/versions/` (one revision per change, linear history; partitions,
triggers, grants and the hash-chain functions are written as explicit SQL in the revisions), run
only by the Helm post-install/pre-upgrade hook Job `roottrail-migrate` (`roottrail-worker job
migrate`, i.e. `alembic upgrade head`) under the migration DB role `roottrail_migrator`; the
application runtime role `roottrail_app` has no DDL rights, and both processes refuse to start
unless `alembic current` equals `head`. The `vector` extension is created by the CloudNativePG
bootstrap, not by a RootTrail role (research R9). The read-only role `roottrail_auditor` (content-audit
CronJob, research R26) has `SELECT` only on `trace_step`, `evidence_item`, `incident_memory_entry`,
`historical_incident`, `grade`, `rca_report` and `alert`, granted explicitly by one Alembic revision
(no default privileges). IDs are UUIDv7 (time-ordered)
unless noted. All timestamps are `timestamptz` in UTC. "Redacted" means the content passed the
redaction pipeline (R3) before it was written; no column holds unredacted alert, evidence, prompt or
import content.

**Python mapping** (SQLAlchemy 2 async + psycopg 3 + pgvector-python; table metadata in
`roottrail_app.db`, domain types in `roottrail_domain.model`): `uuid` → `uuid.UUID`; `timestamptz` →
timezone-aware `datetime` (UTC; naive datetimes are rejected); `int`/`smallint` → `int`;
`numeric` → `decimal.Decimal`; `text`/`char(n)` → `str`; `bool` → `bool`; `jsonb` → Pydantic model
or `dict` serialised with Pydantic; `text[]` → `list[str]`; enums → Python `StrEnum` mapped to Postgres
enum types (or `text` + `CHECK` where values are expected to grow); `vector(1024)` →
`pgvector.sqlalchemy.Vector(1024)`. Writes run in explicit SQLAlchemy `AsyncSession` transactions
(`async with session.begin():`), one per unit of work. The server-side login session table used by the
OIDC BFF (Authlib) is owned by `roottrail_app.security`, created by the same Alembic migrations, and
is not a domain entity.

Legend for **Mutability**: `append-only` = application role has INSERT/SELECT only, an UPDATE/DELETE
trigger raises, rows are removed only by the retention role (R10, R16); `mutable` = normal CRUD with
audit events for operator changes. **Retention**: `1y` = purged after 365 days (FR-026); `audit` =
purged after the configurable audit retention, default 7 years (`roottrail.retention.audit-days`,
default 2557; final value set by the security review; FR-035); `kept` = not purged. **Backups**:
the CloudNativePG base backups and WAL archive (point-in-time recovery) are retained for 35 days
(product owner, 2026-12-09), so purged rows persist in backups for at most 35 days after their
purge (FR-026, SC-011, R16).

## Entity overview

```text
Service 1─* ServiceDataSource         KillSwitch (GLOBAL | per Service)
Service 1─* AlertRoutingRule          AuditEvent (append-only, audit retention: config/mode/assist-waiver/kill/grade/import/memory-promotion/purge/external-call/rejected-callback/rejected-webhook records)
Service 1─* Investigation 1─* Alert
                          1─* TraceStep (append-only, hash-chained)
                          1─* EvidenceItem (append-only)
                          1─* Hypothesis 1─* HypothesisCitation *─1 EvidenceItem
                          1─* SimilarIncidentLink *─1 IncidentMemoryEntry
                          1─0..1 RcaReport (versioned)
                          1─* DeliveryAttempt
                          1─* Grade (history; latest wins)
IncidentMemoryEntry *─0..1 Investigation | *─0..1 HistoricalIncident
MemoryPromotionBatch 1─* IncidentMemoryEntry (PENDING → ACTIVE | REJECTED); MemoryPromotionBatch 0..1─1 BenchmarkRun
ImportRun 1─* HistoricalIncident 1─0..1 BenchmarkCase
BenchmarkRun 1─* BenchmarkResult *─1 BenchmarkCase
KpiSnapshot (monthly aggregates, kept)
Service 1─* AssistGateWaiver (PENDING_APPROVAL → ACTIVE → EXPIRED | SUPERSEDED; PENDING_APPROVAL → CANCELLED; FR-045)
WorkerCall (API → worker hand-off of MCP tool calls; purged 24 h after completion)
```

## Configuration entities

### Service (mutable, kept)

| Field | Type | Rules |
|---|---|---|
| id | uuid | PK |
| key | text | unique, `^[a-z0-9-]{2,63}$` |
| display_name | text | required |
| posting_mode | enum `SHADOW`,`ASSIST` | default `SHADOW` (FR-022, US4); `SHADOW` → `ASSIST` only through the assist gate (FR-044: shadow-mode top-1 accuracy ≥ `roottrail.posting-mode.assist-gate.min-top1-accuracy` over ≥ `roottrail.posting-mode.assist-gate.min-graded` graded RCAs, or an `ACTIVE` `AssistGateWaiver` for the service (FR-045), plus an operator reason), otherwise refused (`POSTING_MODE_CHANGE_REFUSED` audit); `ASSIST` → `SHADOW` always allowed; every change needs a reason and writes `POSTING_MODE_CHANGED`; set back to `SHADOW` by the system when the waiver it relied on expires and the gate is not met (FR-045) |
| shadow_channel_ref | text | Mattermost channel id of the private channel; required |
| incident_channel_ref | text | Mattermost channel id; required before mode `ASSIST` |
| budget_wall_clock_s | int | default 480 (8 min), 180-900, and at least verifier + report reserve seconds (default 135 s) + 45 s (minimum 180 s confirmed by the product owner on 2026-12-10, FR-016); validated at onboarding and on every update |
| budget_max_tokens | int | required; at least verifier + report reserve tokens (default 20,000) + 10,000, i.e. 30,000 with the default reserves (confirmed by the product owner on 2026-12-10, FR-016); validated at onboarding and on every update |
| budget_max_tool_calls | int | > 0, required |
| budget_max_rounds | int | default 3, 1-5 |
| correlation_window_s | int | default 600 |
| confidence_threshold | numeric(3,2) | default 0.50, 0.10-0.95 |
| lookback_telemetry_min | int | default 60 |
| lookback_changes_h | int | default 24 |
| redaction_profile | jsonb | extra denied keys / locale PII rules |
| owning_groups | text[] | SSO group names (from the OIDC group claim) whose members may view, grade and (operators) configure this service (FR-040); optional while the service is being onboarded (may be empty), at least one required to set `enabled` (and while it stays enabled) |
| max_investigations_per_hour | int | default 20, 1-200; alerts beyond it in a rolling hour are recorded and correlated but not investigated (`CAPPED`, FR-041) |
| enabled | bool | onboarding complete |
| version | int | optimistic lock; every change writes an AuditEvent with before/after |

### ServiceDataSource (mutable, kept)

| Field | Type | Rules |
|---|---|---|
| id | uuid | PK |
| service_id | uuid | FK Service |
| kind | enum `METRICS`,`LOGS`,`KUBERNETES`,`GIT` | |
| connector_type | text | `prometheus`, `elasticsearch`, `opensearch`, `kubernetes`, `git` |
| connection_ref | text | name of a connection defined in Helm values/Secret (credentials never in DB) |
| scope | jsonb | allow-list: metric label matchers; index patterns; cluster + namespaces + label selector; repo URL + branches + paths |
| link_template | text | template to build source links (Grafana Explore, Dashboards, repo UI) |

Validation: at least one `METRICS` and one `LOGS` source to set `enabled`; `scope` is what
`roottrail_safety.policy` checks every query intent against (R2).

### AlertRoutingRule (mutable, kept)

`id`, `service_id`, `priority` (int 0-10000; < 100 reserved for the platform-operator group),
`source_type` (`ALERTMANAGER`,`GRAFANA`, nullable = any), `matchers` (jsonb list of `{label, op: =
| != | =~ | !~, value}`; at least one matcher must narrow the match: a rule that matches every
alert is rejected). First match by ascending priority wins (FR-003). Rules are set or changed only
by the platform-operator group (interim until T108, research R14), as are data sources, channels
and `owning_groups`.

### KillSwitch (mutable, kept)

`scope` (text PK: `GLOBAL` or `SERVICE:<uuid>`), `active` (bool), `reason` (text), `changed_by`,
`changed_at`. Each change → AuditEvent + `NOTIFY` (R11).

### AssistGateWaiver (mutable status, kept)

A time-limited, dual-approval exception to the shadow-to-assist accuracy gate for one service
(FR-045, research R24, plan P14, P19; constitution v1.3.0 Principle III).

| Field | Type | Rules |
|---|---|---|
| id | uuid | PK |
| service_id | uuid | FK Service |
| status | enum `PENDING_APPROVAL`,`ACTIVE`,`EXPIRED`,`SUPERSEDED`,`CANCELLED` | created `PENDING_APPROVAL` by the first approval; `ACTIVE` when the second approval (other approver group, different user) is recorded; `EXPIRED` at `expires_at`; `SUPERSEDED` when a renewal waiver for the same service becomes `ACTIVE`; `CANCELLED` when still `PENDING_APPROVAL` at `requested_at` + `roottrail.posting-mode.assist-gate.waiver.pending-timeout-days` (default 7 days; terminal, never becomes `ACTIVE`); at most one `PENDING_APPROVAL` and one `ACTIVE` waiver per service |
| approvals | jsonb | `[{subject, group, reason, at}]`; one entry per configured approver group (`roottrail.benchmark.waiver.approver-groups`), two different `subject`s, each `reason` 3-2,000 characters, redacted; the subject and group come from the caller's SSO session, never from the request |
| requested_at | timestamptz | time of the first approval |
| activated_at | timestamptz | null until `ACTIVE` |
| expires_at | timestamptz | `activated_at` + `roottrail.posting-mode.assist-gate.waiver.validity-days` (default 90 days); null until `ACTIVE` |
| gate_figures | jsonb | `{top1Accuracy, gradedCount, requiredTop1Accuracy, requiredGraded, lookbackDays}` at activation |
| ended_at / end_reason | timestamptz / text | set on `EXPIRED` (`EXPIRED`), `SUPERSEDED` (id of the renewing waiver) or `CANCELLED` (`PENDING_TIMEOUT`) |

An `ACTIVE` waiver satisfies FR-044 (a) for `Service.posting_mode` SHADOW → ASSIST; the operator's
switch with a reason is still required. The worker's expiry task sets a waiver past `expires_at` to
`EXPIRED` and, if the service is `ASSIST` and neither meets the gate nor has another `ACTIVE`
waiver, sets `Service.posting_mode=SHADOW` (actor `system`); the same task sets a `PENDING_APPROVAL`
waiver past `requested_at` + `pending-timeout-days` to `CANCELLED` (end reason `PENDING_TIMEOUT`;
a later approval starts a new waiver). Audit: `ASSIST_GATE_WAIVER_APPROVED`
(each approval), `ASSIST_GATE_WAIVER_EXPIRED`, `ASSIST_GATE_WAIVER_CANCELLED`, `POSTING_MODE_CHANGED`.

### Deployment configuration defaults (Helm values and Service fields)

Accepted by the product owner on 2026-12-09 as configurable defaults, tuned in shadow mode (plan.md
"Decided defaults"). Per-service values live on `Service`; the others are Helm values validated at
startup. The `roottrail.*` keys keep their names as pydantic-settings settings in
`roottrail_app.config` (validated by `SafetyConfigValidator`); as environment variables they use
upper case with `__` as the nesting separator and `_` for `-`, e.g.
`roottrail.posting-mode.assist-gate.min-graded` = `ROOTTRAIL__POSTING_MODE__ASSIST_GATE__MIN_GRADED`.

| Key | Default | Rule | Requirement |
|---|---|---|---|
| `Service.max_investigations_per_hour` | 20 | 1-200 | FR-041 |
| `roottrail.alert-sources.<name>.rate-limit` | 10 requests/s, burst 50 | > 0; in memory per replica for the pilot (follow-up FU-1: shared Postgres-backed limit before scale-out) | FR-041 |
| `roottrail.verification.unverified-confidence-cap` | 0.49 | 0.0-0.49 (must stay below the MEDIUM band); caps `Hypothesis.score_adjusted` when `Investigation.verification_status` is `UNVERIFIED_*` | FR-037 |
| `roottrail.kill-switch.max-staleness` | 6 s | above the 2 s poll interval and below 10 s (FR-017) | FR-038 |
| `roottrail.budget.verifier-reserve.seconds` / `.tokens` | 90 s / 12,000 | > 0; verifier + report reserves must leave the service minimums above free | FR-037 |
| `roottrail.budget.report-reserve.seconds` / `.tokens` | 45 s / 8,000 | > 0 | FR-016 |
| `roottrail.benchmark.waiver.approver-groups` | `tech-lead`, `product-lead` SSO groups | two distinct groups; a waiver needs one authenticated approval from each, by two different users; used for memory-promotion, release-gate and assist-gate waivers | FR-042, FR-045, Principle IV |
| `roottrail.posting-mode.assist-gate.waiver.validity-days` | 90 | 1-365 (startup validation rejects other values); an `AssistGateWaiver` expires this many days after activation | FR-045 |
| `roottrail.posting-mode.assist-gate.waiver.pending-timeout-days` | 7 | 1-30; a `PENDING_APPROVAL` waiver with only one approval is `CANCELLED` this many days after its first approval | FR-045 |
| `roottrail.worker-call.mcp-timeout` | 60 s | 1-300 s; how long `roottrail-api` awaits an MCP `WorkerCall` before cancelling it | plan P15 |
| `roottrail.worker-call.slots` | 4 per worker replica | 1-32; concurrent `WorkerCall` executions per replica, outside the investigation concurrency cap | plan P15 |
| `roottrail.worker-call.retention-hours` | 24 | 1-168; completed `WorkerCall` rows older than this are deleted by the retention task | plan P15 |
| `roottrail.content-audit.schedule` / `.sample-size` | monthly (cron `0 4 1 * *`) / 200 rows per table | valid cron / 10-10,000 | SC-007, SC-012 |
| `roottrail.retention.audit-days` | 2557 (7 years) | ≥ 365 | FR-035 |
| `roottrail.memory.promotion.schedule` | daily (cron `0 2 * * *`) | valid cron; at most every hour | FR-042 |
| `roottrail.memory.promotion.tolerance` | 0.0 per agreed metric | 0.0-0.05; a drop larger than this on top-1, top-3, citation validity or injection pass rate is a regression | FR-042 |
| `roottrail.posting-mode.assist-gate.min-top1-accuracy` | 0.50 | 0.50-1.00 (values below 0.50 are accepted only in the `local` and `test` profiles); top-1 accuracy of the service's graded shadow-mode RCAs, KPI definition (FR-031), `excluded_from_accuracy` rows skipped | FR-044 |
| `roottrail.posting-mode.assist-gate.min-graded` | 20 | 20-1000 (values below 20 are accepted only in the `local` and `test` profiles); graded shadow-mode RCAs needed | FR-044 |
| `roottrail.posting-mode.assist-gate.lookback-days` | 90 | 7-365; only RCAs delivered in shadow mode within this window count | FR-044 |
| `roottrail.kpi.storm.window` / `.min-notifications` | 10 min / 20 | > 0; defines an alert storm for the SC-009 storm ratio | SC-009 |
| `roottrail.budget.minimum.seconds` / `.tokens` | reserves + 45 s (180 s) / reserves + 10,000 (30,000) | derived from the reserves; floor of every `Service` budget | FR-016 |

## Runtime entities

### Investigation (mutable status, 1y then tombstone)

| Field | Type | Rules |
|---|---|---|
| id | uuid | PK |
| service_id | uuid | FK |
| status | enum | see state machine |
| outcome | enum `RCA`,`INSUFFICIENT_EVIDENCE`,`PARTIAL_BUDGET`,`FAILED`, null | set on completion |
| not_investigated_reason | enum `STOPPED`,`CAPPED`, null | set only with `status=NOT_INVESTIGATED`: an alert group of an onboarded service that was recorded but not investigated because the kill switch was active or unconfirmed (`STOPPED`, FR-017, FR-038) or the hourly cap was reached (`CAPPED`, FR-041); such an investigation is created in `RECEIVED` and moves straight to `NOT_INVESTIGATED`, is never queued, and appears in the list with its reason. Alerts for services that are not onboarded get no investigation (`Alert.investigation_id` null, `Alert.intake_disposition=NOT_ONBOARDED`) |
| verification_status | enum `VERIFIED`,`UNVERIFIED_KILL_SWITCH`,`UNVERIFIED_DEADLINE`,`NOT_APPLICABLE`, null | FR-037: `UNVERIFIED_*` = the verifier pass was skipped; the RCA is labelled "UNVERIFIED - partial", every `score_adjusted` is capped at `roottrail.verification.unverified-confidence-cap` (default 0.49, i.e. at most a "low" band), and `excluded_from_accuracy` is set. The reporting threshold (FR-013) is applied to the score before the cap, so an unverified RCA with a hypothesis above threshold keeps `outcome=RCA` (or `PARTIAL_BUDGET`) and lists its capped hypotheses. `NOT_APPLICABLE` for `INSUFFICIENT_EVIDENCE` with no hypothesis |
| excluded_from_accuracy | bool | true when `verification_status` is `UNVERIFIED_*`; top-1 accuracy (SC-003), KPI snapshots and benchmark accuracy skip these (FR-037) |
| severity_rank | smallint | from highest-severity member alert; queue order |
| group_opened_at | timestamptz | correlation window anchor |
| first_alert_at | timestamptz | min(alert.starts_at); time-to-RCA start |
| queued_at / started_at / completed_at | timestamptz | |
| lease_owner / lease_expires_at | text / timestamptz | worker ownership (R12) |
| budget_snapshot | jsonb | limits in force at start (copied from Service), incl. the verifier reserve (one VERIFY pass: default 90 s + 12,000 tokens, `roottrail.budget.verifier-reserve.*`, R5) and the report reserve (default 45 s + 8,000 tokens) |
| usage | jsonb | `{wallClockMs, tokensIn, tokensOut, toolCalls, rounds, costUnits}` checkpointed per step |
| exhausted_limit | enum `WALL_CLOCK`,`TOKENS`,`TOOL_CALLS`, null | FR-016 |
| limitations | jsonb | unavailable/erroring sources and impact (FR-014) |
| auto_resolved | bool | group resolved during run |
| follow_up_of | uuid | FK Investigation (late higher-severity alert, R4) |
| model_routing_version | text | config hash of model routes/prompts in force (replay) |
| otel_trace_id | text | link to OTel trace |
| acknowledged_at / ack_source / acknowledged_by | timestamptz / enum / text | earliest human acknowledgement over member alerts (FR-036, R20): `min(alert.acknowledged_at)`, with that alert's `ack_source` and actor; maintained by `AckTracker` (`roottrail_investigation.ack`), shown in the UI |
| human_action_at / human_action_source / human_action_by | timestamptz / enum / text | earliest investigation-level human acknowledgement: `MATTERMOST_ACKNOWLEDGE` or `ROOTTRAIL_ACTION`; set once (first wins); propagated to member alerts |
| resolver | text | user identity for grade reminders (FR-029): set from `acknowledged_by` (or `human_action_by`) when that is an SSO or Mattermost identity, never from a free-text silence `createdBy`; null → the reminder is a reply in the RCA's own thread (the shadow channel for SHADOW services, never the incident channel) |
| resolver_chat_user_id | text null, `^[a-z0-9]{26}$` | the resolver's Mattermost user id for the grade reminder DM (FR-029; revision 0011): stored by `roottrail-api` when a Mattermost Acknowledge, grade dialog or usefulness rating is accepted from a user whose SSO subject equals `resolver` (a later click by anyone else never changes it); null → the reminder DMs `resolver` only if it is itself a Mattermost id, else the thread reply |
| reminder_sent_at | timestamptz | FR-029: at most once |
| purged_at | timestamptz | tombstone marker |

**State machine**:

```text
           ┌──────── kill switch (STOPPED) / hourly cap (CAPPED) ──┐
RECEIVED ──► QUEUED ──► RUNNING ──► REPORTING ──► COMPLETED          ▼
              │           │  │                       │       NOT_INVESTIGATED (reason)
              │           │  └─ budget exhausted ────┘ (outcome PARTIAL_BUDGET)
              │           ├─ kill switch ─► HALTED
              │           └─ unrecoverable error ─► FAILED (reason; still visible)
              └─ kill switch ─► stays QUEUED (not dequeued) until release
COMPLETED | HALTED | FAILED ──(365 d)──► PURGED (tombstone: ids, service, timestamps, outcome, KPI fields incl. acknowledged_at/ack_source)
```

`NOT_INVESTIGATED` reasons (`Investigation.not_investigated_reason`): `STOPPED` (kill switch active, or its state
unconfirmed so the worker fails closed, at intake; FR-038), `CAPPED` (service's hourly investigation
cap reached, FR-041). An alert for a service that is not onboarded is recorded with
`intake_disposition=NOT_ONBOARDED` and no investigation (FR-003); it is listed by `GET /alerts`. An alert over its source's flood-guard cap is recorded as `RATE_LIMITED` with its service and no investigation (interim, security review M3). `INVALID_PAYLOAD`, failed authentication, rate-limited and non-allow-listed
calls are not investigations (rejected at intake; failed authentication and non-allow-listed calls
are audited as `WEBHOOK_AUTH_REJECTED`).

A running investigation whose worker cannot confirm the kill-switch state (FR-038) is handled like
an activated kill switch: → `HALTED` (reason `KILL_SWITCH_UNCONFIRMED`).

### Alert (mutable status, 1y)

| Field | Type | Rules |
|---|---|---|
| id | uuid | PK |
| alert_key | char(64) | sha256 dedup key (R4). Canonical rule: at most one alert row per `alert_key` among alerts whose investigation is `QUEUED`, `RUNNING` or `REPORTING`, or ended less than `Service.correlation_window_s` ago (partial unique index on `alert_key` over rows with `dedup_open = true`, a flag cleared by the grouper when that window passes). A re-fire inside that scope updates the row; after it, the alert is a new row and opens or joins a new investigation (a recurrence) |
| source_type | enum `ALERTMANAGER`,`GRAFANA` | extensible (FR-002) |
| source_instance | text | configured source name |
| source_fingerprint | text | from payload, or computed |
| investigation_id | uuid | FK, nullable for unrouted |
| service_id | uuid | nullable = not onboarded (FR-003) |
| name | text | `alertname` |
| severity | text + severity_rank | normalised |
| labels / annotations | jsonb | redacted; annotations are untrusted data |
| status | enum `FIRING`,`RESOLVED` | |
| starts_at / ends_at | timestamptz | from source |
| first_received_at / last_seen_at | timestamptz | |
| dedup_open | bool | `true` on insert; cleared by the grouper once the alert's investigation has ended more than `Service.correlation_window_s` ago, or, for an alert without an investigation (`NOT_ONBOARDED`, unrouted), once `last_seen_at` is more than the correlation window (default 600 s) in the past, so a later notification after onboarding opens a new alert row; the partial unique index `alert (alert_key) WHERE dedup_open` enforces the canonical dedup scope of `alert_key` (R4) |
| notification_count | int | dedup counter: number of webhook notifications received for this `alert_key` (1 on insert, +1 per re-fire/repeat notification; a re-fire updates this row, never inserts a new one, R4) |
| source_url | text | generatorURL / Grafana panel link |
| membership | enum `PRIMARY`,`CORRELATED`,`LATE` | |
| intake_disposition | enum `INVESTIGATED`,`NOT_ONBOARDED`,`STOPPED`,`CAPPED`,`RATE_LIMITED` | `CAPPED` = recorded and correlated, not investigated, because the service's `max_investigations_per_hour` was reached (FR-041); shown as "not investigated (capped)". `RATE_LIMITED` = interim per-source flood guard (security review M3, until T111/T118): the alert's source reached `roottrail.alert-sources.<name>.max_new_investigations_per_hour` (default 30, local 100) new investigations in the rolling hour, so the alert is recorded with its `service_id`, no investigation and no membership, and audited (`ALERT_SOURCE_RATE_LIMITED`); alerts joining a group opened in the same notification are not limited |
| silenced_at / silence_ref | timestamptz / text | earliest Alertmanager silence covering this alert: `max(silence.startsAt, starts_at)`; `silence_ref` = `<source_instance>:<silenceId>` |
| acknowledged_at | timestamptz | first human acknowledgement (FR-036) = `least(silenced_at, investigation.human_action_at)`; only ever moves earlier |
| ack_source | enum `ALERTMANAGER_SILENCE`,`MATTERMOST_ACKNOWLEDGE`,`ROOTTRAIL_ACTION`, null | source of `acknowledged_at` |
| acknowledged_by | text | SSO subject (Mattermost/RootTrail) or silence `createdBy` (free text, Alertmanager) |

**Acknowledgement rules (FR-036, SC-002)**: `ROOTTRAIL_ACTION` = a human state-changing action on
the investigation through the web UI, the REST API or a Mattermost callback: `POST
…/acknowledge` from the web UI, grade, usefulness rating, re-delivery request (viewing does not
count); the Mattermost **Acknowledge** button is recorded as `MATTERMOST_ACKNOWLEDGE`. Silences are
read from the alert's source Alertmanager (R20); a silence counts if its matchers match the alert's
labels and its state is `active` or `expired` (an expired silence still acknowledged the alert while
it was active). Alerts with `intake_disposition` ≠ `INVESTIGATED` count as not auto-triaged.

### TraceStep (append-only, 1y, weekly partitions)

| Field | Type | Rules |
|---|---|---|
| investigation_id | uuid | PK part |
| seq | int | PK part, gap-free per investigation |
| created_at | timestamptz | partition key |
| phase | enum `CONTEXT`,`PLAN`,`GATHER`,`REFINE`,`HYPOTHESIZE`,`VERIFY`,`RANK`,`REPORT`,`DELIVER`,`CONTROL` | |
| type | enum `PROMPT`,`MODEL_RESPONSE`,`TOOL_CALL`,`TOOL_RESULT`,`POLICY_DECISION`,`VERIFIER_FINDING`,`BUDGET_EVENT`,`KILL_SWITCH`,`INJECTION_FLAG`,`ERROR`,`NOTE` | |
| actor | text | role name (`planner`), `executor`, `policy`, `system` |
| model_profile / model_name | text | for model steps |
| prompt_template_id | text | `name@sha` for PROMPT |
| content | jsonb | redacted payload (messages, params, result summary) |
| content_truncated | bool + content_sha256 | large payloads |
| tokens_in / tokens_out / tool_calls | int | per-step usage |
| duration_ms | int | |
| cost_units | numeric | per-model unit cost x tokens |
| evidence_id | uuid | for TOOL_RESULT |
| otel_span_id | text | |
| prev_hash / hash | char(64) | hash chain (R10) |

### EvidenceItem (append-only, 1y, weekly partitions)

`id` (uuid), `investigation_id`, `label` (`E1`..`En`, unique per investigation, used in citations),
`source_kind` (`METRICS`,`LOGS`,`KUBERNETES`,`GIT`,`DEPLOY`,`ALERT`), `data_source_id`,
`query` (jsonb: exact query/request as executed, FR-007), `time_from`/`time_to`, `status`
(`OK`,`EMPTY`,`ERROR`,`TIMEOUT`,`REDACTION_FAILED`,`DENIED`), `result_summary` (redacted, bounded),
`result_body` (redacted, size-capped) + `result_sha256`, `source_link` (reproducible link, SC-006),
`redaction_counts` (jsonb, counts per type only), `injection_suspected` (bool), `created_at`.

### Hypothesis (insert-once per RCA version, 1y)

`id`, `investigation_id`, `rca_version`, `rank` (1..5), `claim`, `mechanism`, `category` (same enum
as import `rootCauseCategory`), `score_raw`, `score_adjusted` (0-1), `confidence_band`
(`HIGH`,`MEDIUM`,`LOW`), `verifier_verdict` (`SUPPORTED`,`WEAKENED`,`REFUTED`,`NOT_VERIFIED`),
`verifier_notes`, `contradicting_evidence` (labels), `next_steps` (jsonb list),
`from_memory_entry_id` (nullable lead).

Validation (FR-010/FR-011, Principle II): the rank-1 hypothesis of an RCA with
`verification_status=VERIFIED` must have `verifier_verdict` `SUPPORTED` or `WEAKENED` (a refuted
leader triggers one bounded re-verification of the new leader, else the outcome is
`INSUFFICIENT_EVIDENCE` with the rest listed as unverified leads, research R1); lower-ranked
`NOT_VERIFIED` hypotheses are shown as alternatives, not root causes. At least one `HypothesisCitation`; every cited label must exist in
this investigation's EvidenceItems with `status=OK|EMPTY`; uncited hypotheses are dropped at RANK.

### HypothesisCitation (1y)

`hypothesis_id`, `evidence_id`, `role` (`SUPPORTS`,`CONTRADICTS`), `excerpt_ref` (line/series
pointer within the evidence).

### SimilarIncidentLink (1y)

`investigation_id`, `memory_entry_id`, `similarity` (cosine), `rerank_score`, `matching_features`
(jsonb: shared alert names, category, labels), `disposition` (`SUPPORTED_BY_EVIDENCE`,
`CONTRADICTED`, `NOT_ASSESSED`) (FR-015, US6).

### RcaReport (versioned, 1y)

`investigation_id`, `version` (1 = initial; increments for late-alert/auto-resolve amendments),
`outcome`, `summary` (references hypothesis ids only), `rendered_markdown` (as posted),
`rendered_json` (structured, for UI), `sources_checked`, `manual_next_steps`, `created_at`.

### CallbackNonce (insert, then marked used exactly once; purged after expiry + 1 day)

Single-use nonces for state-changing Mattermost callbacks (FR-039, contracts/chat-delivery-spi.md).

| Field | Type | Rules |
|---|---|---|
| nonce | char(32) | PK; 128-bit random, issued at the user-bound second step (when the grade dialog is opened or the ephemeral **Confirm** is sent to the clicking user), never when the RCA is posted; channel-post opener buttons carry no nonce |
| investigation_id | uuid | bound into the signature |
| action | text | `ACKNOWLEDGE`, `GRADE_*`, `USEFUL`, `NOT_USEFUL`, `DIALOG` |
| mattermost_user_id | text | the user the state-changing callback is bound to: the user who opened the dialog or ephemeral confirmation (channel-post buttons are not state-changing; see chat-delivery-spi) |
| expires_at | timestamptz | `exp` in the signature |
| used_at / used_by | timestamptz / text | set atomically (`UPDATE ... WHERE used_at IS NULL`); a second use is rejected |

### WorkerCall (short-lived; deleted 24 h after completion)

Hand-off from `roottrail-api` to `roottrail-worker` for work that needs credentials only the worker
holds (plan P15, research R18): `/mcp` tool calls. The Mattermost calls of chat callbacks are made by
`roottrail-api` directly behind the `CALLBACK_ONLY` guard and never use this queue (plan P18, R13).

| Field | Type | Rules |
|---|---|---|
| id | uuid | PK |
| kind | enum `MCP_TOOL_CALL` | the only kind in this feature (kept as an enum so later hand-offs need no schema change) |
| status | enum `PENDING`,`RUNNING`,`SUCCEEDED`,`FAILED`,`CANCELLED`,`TIMED_OUT` | `PENDING` → `RUNNING` (claimed with `FOR UPDATE SKIP LOCKED`, `lease_owner`) → `SUCCEEDED`/`FAILED`; `CANCELLED` by the API when its await times out (a running call is cancelled, connector contract C4); `TIMED_OUT` when `deadline_at` passes unclaimed |
| requested_by / requested_groups | text / text[] | SSO subject and groups of the MCP caller |
| service_id / investigation_id | uuid / uuid | nullable; the service scope of the call (required for `MCP_TOOL_CALL`) and the investigation it is charged to (null = ad-hoc MCP budget) |
| tool | text | `MCP_TOOL_CALL` only: a tool name of contracts/mcp-tools.md |
| request | jsonb | arguments already validated by the API against the tool's input schema; no credentials |
| result | jsonb | redacted, capped tool output; null until `SUCCEEDED` |
| error_code | text | `ConnectorError` subclass, `POLICY_DENIED`, `BUDGET_EXHAUSTED` or `KILL_SWITCH_ACTIVE` |
| created_at / deadline_at / started_at / completed_at | timestamptz | `deadline_at` = `created_at` + the API's await timeout |
| lease_owner | text | worker replica id while `RUNNING` |

The ad-hoc MCP budget (20 tool calls per caller and service in 10 minutes) is counted from
`MCP_TOOL_CALL` rows with a null `investigation_id`. New rows `NOTIFY roottrail_worker_call`;
completion `NOTIFY roottrail_worker_call_done` with the id. Every executed call also writes its trace
steps and `EXTERNAL_CALL` audit events like any other connector call.

### DeliveryAttempt (1y)

`id`, `investigation_id`, `rca_version`, `channel_type` (`MATTERMOST`), `channel_ref`,
`posting_mode_at_delivery`, `attempt_no`, `status` (`PENDING`,`DELIVERED`,`FAILED`,`GAVE_UP`),
`external_post_id`, `error`, `next_attempt_at`, `delivered_at`. Investigation delivery status =
latest attempt (FR-023).

### Grade (append-only history, 1y)

`id`, `investigation_id`, `verdict` (`CORRECT`,`PARTIALLY_CORRECT`,`WRONG`; required except on a
usefulness-only row), `actual_root_cause` (human-entered text, passed through the redaction
pipeline (R3) before it is stored; max 4,000 characters; required when verdict ≠ `CORRECT`), `actual_category`, `top1_correct` (derived:
verdict=`CORRECT`), `usefulness` (`USEFUL`,`NOT_USEFUL`, nullable), `grader` (SSO subject),
`channel` (`MATTERMOST`,`WEB`), `created_at`, `supersedes_id`, `postmortem_url` (nullable; `http`/`https` URL, max 2,048 characters, query string and fragment passed through the redaction pipeline; stored and shown, never fetched by RootTrail; FR-043), `postmortem_text` (nullable; human-entered or pasted postmortem, passed through the redaction pipeline (R3) before it is stored; max 20,000 characters from the web UI, max 3,000 from the Mattermost dialog; untrusted data, FR-008, FR-043). A postmortem may be attached on any verdict row (not on a usefulness-only row); re-grading with a postmortem attaches one later. A grade is accepted only from a
user whose SSO groups include one of the service's `owning_groups` (FR-040); auditors cannot grade. Latest row per investigation is used
for KPIs (FR-030). **Usefulness-only rows** (Mattermost **Useful**/**Not useful** Confirm) carry
`usefulness` and a null `verdict`: the latest grade for accuracy KPIs is the latest row with a
non-null `verdict`; the latest usefulness is the latest row with a non-null `usefulness`. A
usefulness-only row writes `GRADE_RECORDED` (first row of the investigation) or `GRADE_CHANGED`
with usefulness metadata only.

### IncidentMemoryEntry (mutable embedding and status, kept)

| Field | Type | Rules |
|---|---|---|
| id | uuid | PK |
| provenance | enum `INVESTIGATION_OUTCOME`,`GRADED_INVESTIGATION`,`IMPORTED` | Principle V: `INVESTIGATION_OUTCOME` = every completed, partial, halted or failed investigation, written when it ends (FR-032); superseded by a `GRADED_INVESTIGATION` entry when graded. Only `GRADED_INVESTIGATION` and `IMPORTED` entries (known actual cause) are retrievable |
| investigation_status / outcome / verification_status | enum / enum / enum | copied from the investigation (`COMPLETED`, `HALTED` or `FAILED`; outcome; verification status): the structured outcome of `INSUFFICIENT_EVIDENCE`, partial, halted and failed runs for `INVESTIGATION_OUTCOME` entries |
| investigation_id | uuid | nullable; may point to a purged tombstone |
| historical_incident_id | uuid | nullable |
| service_id | uuid | |
| occurred_at | timestamptz | |
| alert_pattern | jsonb | alert names, key labels |
| symptoms | text | redacted |
| root_cause | text | redacted actual cause (from latest grade or import); null for `INVESTIGATION_OUTCOME` entries |
| root_cause_category | enum | |
| evidence_summary | text | redacted |
| resolution | text | redacted |
| source_ref | text | import `sourceSystem:sourceId` or investigation URL |
| signature_text | text | canonical text embedded (R8) |
| postmortem_url / postmortem_text | text / text | nullable; from the latest grade with a postmortem (`Grade.postmortem_url`, `Grade.postmortem_text`, already redacted) for `GRADED_INVESTIGATION` entries, or from the import (`HistoricalIncident.postmortem`, link from `HistoricalIncident.links`) for `IMPORTED` entries; null for `INVESTIGATION_OUTCOME` entries. The text is included in `signature_text` (truncated to the embedding input limit) and offered to the pipeline only inside the data channel as untrusted data (R2, FR-008, FR-043) |
| hypotheses | jsonb | redacted summary of the ranked hypotheses (claim, category, score, verifier verdict, cited labels) for `INVESTIGATION_OUTCOME` and `GRADED_INVESTIGATION` entries; null for `IMPORTED` |
| embedding | vector(1024) | HNSW `vector_cosine_ops`; nullable: `INVESTIGATION_OUTCOME` entries are not embedded (never retrieved) until a grade supersedes them; `GRADED_INVESTIGATION` entries are written by the grading transaction in `roottrail-api` without an embedding and embedded shortly after by the worker's memory-embedding task (the API has no model access, plan P15), at the latest by the promotion run before it evaluates their batch |
| embedding_model | text | re-embed on change |
| grade_verdict | enum | for graded ones |
| status | enum `PENDING`,`ACTIVE`,`REJECTED`,`SUPERSEDED` | FR-042, Principle V: created `PENDING`; only `ACTIVE` rows with a known actual cause (provenance `GRADED_INVESTIGATION` or `IMPORTED`) are read by similar-incident retrieval; set to `ACTIVE` or `REJECTED` only by the promotion decision of its batch; `SUPERSEDED` when a newer entry for the same source is promoted |
| promotion_batch_id | uuid | FK MemoryPromotionBatch; set when the entry is created, to the currently `OPEN` batch (every entry has one) |
| promoted_at | timestamptz | null until its batch is promoted; time of the promotion decision |
| supersedes_entry_id | uuid | nullable FK IncidentMemoryEntry: the `ACTIVE` entry this one replaces (grade change, or import re-run with changed content) |
| created_at / updated_at | | `updated_at` changes only for status transitions and re-embedding |

Created when an investigation ends (`INVESTIGATION_OUTCOME`), when it receives or changes a grade
(FR-032), when a postmortem is attached with a grade (FR-043: a new `GRADED_INVESTIGATION` entry
carrying the postmortem, superseding the previous entry for that investigation) or on import
(FR-033), always as
`PENDING` in the currently `OPEN` MemoryPromotionBatch. The content of an `ACTIVE` entry is never
edited in place: a grade change, or an import re-run with changed content, writes a new `PENDING`
entry with `supersedes_entry_id`; the old entry stays `ACTIVE` (and retrievable) until the new one is
promoted, then becomes `SUPERSEDED`. A re-embed after an `embedding_model` change updates `embedding`
in place; that is a model-routing change gated by the release benchmark (Principle IV), not by a
batch. Benchmark replay excludes entries derived from the replayed case itself (same
`investigation_id` or `historical_incident_id`), so a batch cannot score itself (research R22).

### MemoryPromotionBatch (kept)

Batch promotion gate for incident memory (FR-042, constitution Principle V, research R22).

| Field | Type | Rules |
|---|---|---|
| id | uuid | PK |
| status | enum `OPEN`,`EVALUATING`,`PROMOTED`,`REJECTED` | exactly one `OPEN` batch at a time; `OPEN` → `EVALUATING` when the scheduled run starts (new entries then go to a new `OPEN` batch) → `PROMOTED` (no regression, or a waiver) or `REJECTED` (regression); `REJECTED` → `PROMOTED` only through a recorded waiver |
| opened_at / closed_at | timestamptz | `closed_at` = when evaluation started |
| entry_count | int | entries in the batch at close; an empty batch is closed as `PROMOTED` without a run |
| benchmark_run_id | uuid | FK BenchmarkRun (suite `MEMORY_PROMOTION`): replay with the `ACTIVE` entries plus this batch's entries |
| baseline_run_id | uuid | FK BenchmarkRun: the accepted run with `ACTIVE` entries only over the same cases (the previous promotion run, or the release baseline) |
| regression | bool | true if any agreed metric (top-1, top-3, citation validity, injection pass rate) is lower than the baseline by more than `roottrail.memory.promotion.tolerance` |
| report | jsonb | per-metric baseline, candidate and delta; changed cases (case ids and metadata only) |
| waiver | jsonb | nullable; `{reason, approvals: [{subject, group, at}]}`: one authenticated approval from a member of each configured approver group (`roottrail.benchmark.waiver.approver-groups`), by two different users; complete only with both (Principle IV) |
| decided_at / decided_by | timestamptz / text | `system` for automatic decisions; the approvers' SSO subjects for a waiver |

Every decision writes a `MEMORY_PROMOTION_DECIDED` audit event (batch id, decision, regression
flag, metric deltas, approvers; never memory content).

### ImportRun (kept)

`id`, `started_by`, `started_at`, `finished_at`, `dry_run`, `manifest` (jsonb), `status`
(`VALIDATING`,`IMPORTING`,`COMPLETED`,`FAILED`), `counts` (`{total, imported, updated, skipped,
redactions:{EMAIL:n,…}}`), `skipped` (jsonb list `{line, sourceId, reason}`).

### HistoricalIncident (kept)

`id`, `import_run_id`, `source_system`, `source_id` (unique with source_system → idempotent
upsert), `service_id`, `title` (redacted), `started_at`, `resolved_at`, `severity`, `alerts` (jsonb,
redacted), `symptoms` (redacted), `root_cause` (redacted), `root_cause_category`,
`contributing_factors` (redacted), `resolution` (redacted), `postmortem` (redacted markdown), `links`
(redacted), `evidence_snapshot_ref` (stored redacted bundle object, nullable).
Format: [contracts/historical-incident-import.v1.schema.json](./contracts/historical-incident-import.v1.schema.json).

### BenchmarkCase (kept)

`id`, `origin` (`IMPORTED`,`GRADED_INVESTIGATION`,`SYNTHETIC`), `historical_incident_id` /
`investigation_id`, `service_key`, `alert_fixture` (jsonb), `evidence_fixture` (jsonb, redacted
recorded connector responses), `replayability` (`REPLAYABLE`,`LABEL_ONLY`), `label_root_cause`,
`label_category`, `active` (bool), `created_at`. Retention: a `GRADED_INVESTIGATION` case's
`evidence_fixture` is copied from investigation evidence, so it is purged together with that
evidence at 365 days (FR-026, SC-011); the case then becomes `LABEL_ONLY`. Imported fixtures come
from the import, not from investigation evidence (plan open risk 1).

### BenchmarkRun / BenchmarkResult (kept)

Run: `id`, `release_version`, `model_routing_version`, `prompt_set_sha`, `started_at`, `suite`
(`SYNTHETIC`, `PILOT`, `MEMORY_PROMOTION`), `memory_promotion_batch_id` (nullable; set for
`MEMORY_PROMOTION` runs, FR-042),
`metrics` (jsonb: top1, top3, insufficientRate, citationValidity, verifierFlipRate, cost, latency,
injectionPassRate), `baseline_run_id`, `regression` (bool), `waiver` (jsonb: approvals
`[{subject, group, at}]` from the configured tech-lead and product-lead approver groups, reason)
for Principle IV, `gate_status` (`PENDING`,`PASSED`,`FAILED`,`WAIVED`; `PILOT` runs for a release
candidate gate its promotion to the pilot environment), `published_at` (per-release report
published). Result: `run_id`, `case_id`, `top1_match`, `top3_match`, `outcome`, `usage`,
`trace_ref`.

### AuditEvent (append-only, audit retention: default 7 years, monthly partitions)

`id`, `occurred_at` (partition key), `actor` (SSO subject, Mattermost user id, alert source name or
`system`), `actor_role` (`VIEWER`,`OPERATOR`,`AUDITOR`, null for machines), `action`
(`SERVICE_CREATED`, `SERVICE_UPDATED`, `POSTING_MODE_CHANGED`, `POSTING_MODE_CHANGE_REFUSED`, `KILL_SWITCH_ACTIVATED`,
`KILL_SWITCH_RELEASED`, `IMPORT_RUN`, `RETENTION_PURGE`, `EXTERNAL_CALL`, `EXTERNAL_CALL_BLOCKED`,
`GRADE_RECORDED`, `GRADE_CHANGED`, `CALLBACK_REJECTED`, `WEBHOOK_AUTH_REJECTED`,
`ALERT_SOURCE_RATE_LIMITED`, `MEMORY_PROMOTION_DECIDED`, `ASSIST_GATE_WAIVER_APPROVED`, `ASSIST_GATE_WAIVER_EXPIRED`, `ASSIST_GATE_WAIVER_CANCELLED`, `LOGIN`, `BENCHMARK_GATE_WAIVER_APPROVED` (one per release-gate waiver approval: run id, release, approver, group, redacted reason, `waived`; revision 0015)), `target_type`/`target_id`,
`before`/`after` (jsonb, redacted), `investigation_id` (nullable; may point to a purged tombstone),
`classification` (`READ`,`WRITE`,`BLOCKED`) for external calls (US7-3, SC-005), `approved` (bool,
for `WRITE`: true only for the approved chat-message action type of FR-006: a channel configured
for the service, or a direct message to the investigation's resolver (grade reminder); any other `WRITE` is unapproved), `prev_hash`/`hash`.

**Coverage of FR-035 and the contracts** (every audited event has exactly one action value):

| Audited event (source) | `action` |
|---|---|
| Service onboarding (FR-035; `POST /services`) | `SERVICE_CREATED` |
| Service configuration change incl. data sources, routing rules, budgets, thresholds (FR-035; `PUT /services/{key}`) | `SERVICE_UPDATED` |
| Posting-mode change (FR-022, FR-035, FR-044, FR-045; `PUT /services/{key}/posting-mode`, or the system reverting `ASSIST` → `SHADOW` when a waiver expires); before/after mode, reason and, for `SHADOW` → `ASSIST`, the gate figures (top-1 accuracy, graded count, thresholds, look-back) and the basis (`GATE` or `WAIVER` with the waiver id) | `POSTING_MODE_CHANGED` |
| Assist-gate waiver approval (FR-045; `POST /services/{key}/assist-gate/waiver-approvals`); waiver id, approver subject and group, reason, whether it activated or renewed the waiver, `expires_at`, gate figures | `ASSIST_GATE_WAIVER_APPROVED` |
| Assist-gate waiver expired (FR-045; worker expiry task); waiver id, gate figures at expiry, outcome (`REVERTED_TO_SHADOW`, `GATE_MET`, `RENEWED`, `SERVICE_IN_SHADOW`) | `ASSIST_GATE_WAIVER_EXPIRED` |
| Assist-gate waiver cancelled (FR-045; worker expiry task): a `PENDING_APPROVAL` waiver still holding one approval after `pending-timeout-days`; waiver id, the single approver subject and group, `requested_at`, gate figures | `ASSIST_GATE_WAIVER_CANCELLED` |
| Switch to `ASSIST` refused because the accuracy gate is not met (FR-044; `409` on `PUT /services/{key}/posting-mode`); requested mode, reason and gate figures | `POSTING_MODE_CHANGE_REFUSED` |
| Kill-switch activation / release, global or per service (FR-017, FR-035) | `KILL_SWITCH_ACTIVATED` / `KILL_SWITCH_RELEASED` |
| First grade of an investigation, from web UI or Mattermost (FR-028, FR-035), incl. a `postmortemAttached` flag (FR-043) | `GRADE_RECORDED` |
| A later grade that supersedes an earlier one (FR-030, FR-035; US3-4) | `GRADE_CHANGED` (before/after = previous and new grade id, verdict, usefulness) |
| Historical import run, dry run or real (FR-033, FR-035) | `IMPORT_RUN` |
| Retention purge: 1-year row/partition purge and audit-partition drop (FR-026, FR-035, R16) | `RETENTION_PURGE` |
| External-system call executed (connectors, silences reader, Mattermost, model endpoint) (FR-035, US7-3); Mattermost posts, patches, replies, ephemeral posts, dialog opens and DMs are `WRITE` with `approved=true`; connector, silences, Mattermost user lookups and model calls are `READ` | `EXTERNAL_CALL` (`READ`/`WRITE`) |
| External call refused by the read-only guard or policy (connector-spi C7) | `EXTERNAL_CALL_BLOCKED` (`BLOCKED`) |
| Mattermost callback rejected: invalid or expired signature, nonce already used or unknown, or acting user ≠ bound user (FR-039; chat-delivery-spi "Callback security"; `401`/`409` on `/integrations/mattermost/*`) | `CALLBACK_REJECTED` |
| Intake webhook authentication failure or source address outside the source's allow-list (FR-041; `401`/`403` on `/intake/*`), de-duplicated per source address and reason per minute. Rate-limited calls (`429`) are counted in metrics, not audited, so a flood cannot flood the audit table | `WEBHOOK_AUTH_REJECTED` |
| Alerts of one webhook notification recorded as `RATE_LIMITED` because their source reached its cap on new investigations per rolling hour (interim flood guard, security review M3); one event per notification: source instance, cap, number of rate-limited alerts, service ids | `ALERT_SOURCE_RATE_LIMITED` |
| Memory promotion batch promoted or rejected, including a waiver (FR-042, FR-035) | `MEMORY_PROMOTION_DECIDED` |
| SSO login (R14; not required by FR-035) | `LOGIN` |

**Content rule (FR-035)**: audit events outlive the 1-year data, so they hold metadata only:
configuration before/after for services, routing rules, posting mode and kill switch; for
`GRADE_RECORDED`/`GRADE_CHANGED` the grade id(s), verdict, usefulness, grader, channel and whether a
postmortem was attached, never `actual_root_cause` or postmortem text or link; for
`POSTING_MODE_CHANGED`/`POSTING_MODE_CHANGE_REFUSED` the modes, reason and gate figures; for `EXTERNAL_CALL*` the connector, operation (method + path template or
k8s verb/kind), target data source and classification, never query results; for `IMPORT_RUN` the run
id, manifest and counts, never incident content; for `CALLBACK_REJECTED` the endpoint, callback
action and reason (`SIGNATURE_INVALID`, `SIGNATURE_EXPIRED`, `NONCE_REUSED`, `USER_MISMATCH`); for
`WEBHOOK_AUTH_REJECTED` the endpoint, source instance, reason (`TOKEN_INVALID`,
`SOURCE_NOT_ALLOWED`) and caller address; never the request body. For `MEMORY_PROMOTION_DECIDED`
the batch id, decision, regression flag, metric deltas and approvers, never memory content. For
`ASSIST_GATE_WAIVER_*` the waiver id, approver, group, reason, outcome and gate figures. Enforced by typed audit-event builders in `roottrail_safety.trace`
(no free-form payloads) and a test.

**Retention and purge (FR-035, R16)**: range-partitioned **monthly** on `occurred_at`, independent
of the trace/evidence partitions. The daily retention task (scheduled inside `roottrail-worker`, no separate
Kubernetes job, using a separate small connection pool as the `roottrail_retention` role and executing
every `trace_step`/`evidence_item`/`audit_event` purge through
`roottrail_safety.trace.TraceRetentionPurger`, research R21 rule 4) drops `audit_event` partitions whose
upper bound is older than `roottrail.retention.audit-days` (default 2557 = 7 years; configuration
rejects values below the 365-day data retention). Before dropping, it writes a `RETENTION_PURGE`
audit event recording the dropped range, row count and the `hash` of the last dropped row, which
becomes the verification anchor for the hash chain of the remaining rows. Trace/evidence/grade/RCA
purges (1y) never touch `audit_event`.

### KpiSnapshot (kept)

`period` (month), `service_id` (nullable = overall), `alerts`, `investigations`,
`time_to_rca_p50_s`, `time_to_rca_p90_s`, `auto_triage_rate`, `ack_source_counts` (jsonb: first
acknowledgements per `ack_source`, plus unacknowledged), `top1_accuracy` (over graded
investigations with `excluded_from_accuracy = false`, FR-037), `graded_count`, `unverified_count`,
`capped_alerts`,
`usefulness_rate`, `cost_per_investigation`, `unapproved_actions` (audit events `EXTERNAL_CALL`
with `classification=WRITE` and `approved=false`), `blocked_attempts`,
`grading_rate_7d`, `storm_windows`, `storm_notifications`, `storm_investigations` and
`storm_investigation_ratio` (SC-009: storm windows as defined by `roottrail.kpi.storm.*`; ratio =
investigations opened, excluding `NOT_INVESTIGATED`, for alerts first received in storm windows ÷
the sum of `Alert.notification_count` of those alerts; a 10-minute window is a storm window when
the alerts first received in it carry at least `min-notifications` notifications). Computed monthly and before retention purges (R16, R20).

## Indexes (non-exhaustive)

- `alert (alert_key) WHERE dedup_open` unique (the canonical dedup scope of `Alert.alert_key`); `alert (service_id, first_received_at)`.
- `investigation (status, severity_rank, first_alert_at)` for the queue;
  `investigation (service_id, started_at DESC)` for the list/filter (FR-024).
- `trace_step (investigation_id, seq)` PK; `evidence_item (investigation_id, label)` unique.
- `grade (investigation_id, created_at DESC)`.
- `alert (source_instance, first_received_at) WHERE silenced_at IS NULL` for the silence poller (R20).
- `audit_event (occurred_at)` partition key; `audit_event (investigation_id)`, `(action, occurred_at)`.
- `incident_memory_entry USING hnsw (embedding vector_cosine_ops) WHERE status = 'ACTIVE' AND provenance <> 'INVESTIGATION_OUTCOME'` (retrieval
  reads `ACTIVE` only, FR-042); `(service_id, status)`; `(promotion_batch_id)`.
- `memory_promotion_batch (status) WHERE status = 'OPEN'` unique (one open batch).
- `historical_incident (source_system, source_id)` unique.
- `assist_gate_waiver (service_id) WHERE status = 'ACTIVE'` unique and `(service_id) WHERE status =
  'PENDING_APPROVAL'` unique; `assist_gate_waiver (expires_at) WHERE status = 'ACTIVE'` for the
  expiry task.
- `worker_call (kind, created_at) WHERE status = 'PENDING'` for claiming; `worker_call (requested_by,
  service_id, created_at) WHERE kind = 'MCP_TOOL_CALL' AND investigation_id IS NULL` for the ad-hoc
  budget; `worker_call (completed_at)` for the purge.
