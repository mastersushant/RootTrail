# Data Model: RootTrail Investigate MVP

**Feature**: `001-investigate-mvp` | **Date**: 2026-12-09 | **Plan**: [plan.md](./plan.md)

All persistent data lives in PostgreSQL (one database, schema `roottrail`) with the `vector`
extension. Schema changes go through Flyway migrations (research R9), which live in the `app`
module and run only in the Helm pre-install/pre-upgrade migration Job under the migration DB role;
the application runtime role has no DDL rights. IDs are UUIDv7 (time-ordered)
unless noted. All timestamps are `timestamptz` in UTC. "Redacted" means the content passed the
redaction pipeline (R3) before it was written; no column holds unredacted alert, evidence, prompt or
import content.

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
Service 1─* AlertRoutingRule          AuditEvent (append-only, audit retention: config/mode/kill/grade/import/purge/external-call/rejected-callback records)
Service 1─* Investigation 1─* Alert
                          1─* TraceStep (append-only, hash-chained)
                          1─* EvidenceItem (append-only)
                          1─* Hypothesis 1─* HypothesisCitation *─1 EvidenceItem
                          1─* SimilarIncidentLink *─1 IncidentMemoryEntry
                          1─0..1 RcaReport (versioned)
                          1─* DeliveryAttempt
                          1─* Grade (history; latest wins)
IncidentMemoryEntry *─0..1 Investigation | *─0..1 HistoricalIncident
ImportRun 1─* HistoricalIncident 1─0..1 BenchmarkCase
BenchmarkRun 1─* BenchmarkResult *─1 BenchmarkCase
KpiSnapshot (monthly aggregates, kept)
```

## Configuration entities

### Service (mutable, kept)

| Field | Type | Rules |
|---|---|---|
| id | uuid | PK |
| key | text | unique, `^[a-z0-9-]{2,63}$` |
| display_name | text | required |
| posting_mode | enum `SHADOW`,`ASSIST` | default `SHADOW` (FR-022, US4) |
| shadow_channel_ref | text | Mattermost channel id of the private channel; required |
| incident_channel_ref | text | Mattermost channel id; required before mode `ASSIST` |
| budget_wall_clock_s | int | default 480 (8 min), 60-900 |
| budget_max_tokens | int | > 0, required |
| budget_max_tool_calls | int | > 0, required |
| budget_max_rounds | int | default 3, 1-5 |
| correlation_window_s | int | default 600 |
| confidence_threshold | numeric(3,2) | default 0.50, 0.10-0.95 |
| lookback_telemetry_min | int | default 60 |
| lookback_changes_h | int | default 24 |
| redaction_profile | jsonb | extra denied keys / locale PII rules |
| owning_groups | text[] | SSO group names (from the OIDC group claim) whose members may view, grade and (operators) configure this service (FR-040); at least one required to set `enabled` |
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

Validation: at least one `METRICS` and one `LOGS` source to set `enabled`; `scope` is what the policy
package of the `safety` module checks every query intent against (R2).

### AlertRoutingRule (mutable, kept)

`id`, `service_id`, `priority` (int), `source_type` (`ALERTMANAGER`,`GRAFANA`, nullable = any),
`matchers` (jsonb list of `{label, op: = | != | =~ | !~, value}`). First match by priority wins
(FR-003).

### KillSwitch (mutable, kept)

`scope` (text PK: `GLOBAL` or `SERVICE:<uuid>`), `active` (bool), `reason` (text), `changed_by`,
`changed_at`. Each change → AuditEvent + `NOTIFY` (R11).

### Deployment configuration defaults (Helm values and Service fields)

Accepted by the product owner on 2026-12-09 as configurable defaults, tuned in shadow mode (plan.md
"Decided defaults"). Per-service values live on `Service`; the others are Helm values validated at
startup.

| Key | Default | Rule | Requirement |
|---|---|---|---|
| `Service.max_investigations_per_hour` | 20 | 1-200 | FR-041 |
| `roottrail.alert-sources.<name>.rate-limit` | 10 requests/s, burst 50 | > 0; in memory per replica for the pilot (follow-up FU-1: shared Postgres-backed limit before scale-out) | FR-041 |
| `roottrail.verification.unverified-confidence-cap` | 0.49 | 0.0-0.95; caps `Hypothesis.score_adjusted` when `Investigation.verification_status` is `UNVERIFIED_*` | FR-037 |
| `roottrail.kill-switch.max-staleness` | 6 s | above the 2 s poll interval and below 10 s (FR-017) | FR-038 |
| `roottrail.budget.verifier-reserve.seconds` / `.tokens` | 90 s / 12,000 | > 0 and less than the service's wall-clock and token budgets | FR-037 |
| `roottrail.retention.audit-days` | 2557 (7 years) | ≥ 365 | FR-035 |

## Runtime entities

### Investigation (mutable status, 1y then tombstone)

| Field | Type | Rules |
|---|---|---|
| id | uuid | PK |
| service_id | uuid | FK |
| status | enum | see state machine |
| outcome | enum `RCA`,`INSUFFICIENT_EVIDENCE`,`PARTIAL_BUDGET`,`FAILED`, null | set on completion |
| verification_status | enum `VERIFIED`,`UNVERIFIED_KILL_SWITCH`,`UNVERIFIED_DEADLINE`,`NOT_APPLICABLE`, null | FR-037: `UNVERIFIED_*` = the verifier pass was skipped; the RCA is labelled "UNVERIFIED - partial", every `score_adjusted` is capped at `roottrail.verification.unverified-confidence-cap` (default 0.49, i.e. at most a "low" band), and `excluded_from_accuracy` is set. `NOT_APPLICABLE` for `INSUFFICIENT_EVIDENCE` with no hypothesis |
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
| acknowledged_at / ack_source / acknowledged_by | timestamptz / enum / text | earliest human acknowledgement over member alerts (FR-036, R20): `min(alert.acknowledged_at)`, with that alert's `ack_source` and actor; maintained by `AckTracker` (`investigation.ack`), shown in the UI |
| human_action_at / human_action_source / human_action_by | timestamptz / enum / text | earliest investigation-level human acknowledgement: `MATTERMOST_ACKNOWLEDGE` or `ROOTTRAIL_ACTION`; set once (first wins); propagated to member alerts |
| resolver | text | user identity for grade reminders |
| reminder_sent_at | timestamptz | FR-029: at most once |
| purged_at | timestamptz | tombstone marker |

**State machine**:

```text
           ┌──────────── kill switch / not onboarded ──────────────┐
RECEIVED ──► QUEUED ──► RUNNING ──► REPORTING ──► COMPLETED          ▼
              │           │  │                       │       NOT_INVESTIGATED (reason)
              │           │  └─ budget exhausted ────┘ (outcome PARTIAL_BUDGET)
              │           ├─ kill switch ─► HALTED
              │           └─ unrecoverable error ─► FAILED (reason; still visible)
              └─ kill switch ─► stays QUEUED (not dequeued) until release
COMPLETED | HALTED | FAILED ──(365 d)──► PURGED (tombstone: ids, service, timestamps, outcome, KPI fields incl. acknowledged_at/ack_source)
```

`NOT_INVESTIGATED` reasons: `SERVICE_NOT_ONBOARDED`, `STOPPED` (kill switch active, or its state
unconfirmed so the worker fails closed, at intake; FR-038), `CAPPED` (service's hourly investigation
cap reached, FR-041). `INVALID_PAYLOAD`, failed authentication, rate-limited and non-allow-listed
calls are not investigations (rejected at intake; failed authentication and non-allow-listed calls
are audited as `CALLBACK_REJECTED`).

A running investigation whose worker cannot confirm the kill-switch state (FR-038) is handled like
an activated kill switch: → `HALTED` (reason `KILL_SWITCH_UNCONFIRMED`).

### Alert (mutable status, 1y)

| Field | Type | Rules |
|---|---|---|
| id | uuid | PK |
| alert_key | char(64) | sha256 dedup key (R4); unique per open group |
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
| notification_count | int | dedup counter: number of webhook notifications received for this `alert_key` (1 on insert, +1 per re-fire/repeat notification; a re-fire updates this row, never inserts a new one, R4) |
| source_url | text | generatorURL / Grafana panel link |
| membership | enum `PRIMARY`,`CORRELATED`,`LATE` | |
| intake_disposition | enum `INVESTIGATED`,`NOT_ONBOARDED`,`STOPPED`,`CAPPED` | `CAPPED` = recorded and correlated, not investigated, because the service's `max_investigations_per_hour` was reached (FR-041); shown as "not investigated (capped)" |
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

Validation (FR-010/FR-011): at least one `HypothesisCitation`; every cited label must exist in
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

### CallbackNonce (append-only use record, purged after expiry + 1 day)

Single-use nonces for state-changing Mattermost callbacks (FR-039, contracts/chat-delivery-spi.md).

| Field | Type | Rules |
|---|---|---|
| nonce | char(32) | PK; 128-bit random, issued per button/dialog when the RCA is posted |
| investigation_id | uuid | bound into the signature |
| action | text | `ACKNOWLEDGE`, `GRADE_*`, `USEFUL`, `NOT_USEFUL`, `DIALOG` |
| mattermost_user_id | text | the user the state-changing callback is bound to: the user who opened the dialog or ephemeral confirmation (channel-post buttons are not state-changing; see chat-delivery-spi) |
| expires_at | timestamptz | `exp` in the signature |
| used_at / used_by | timestamptz / text | set atomically (`UPDATE ... WHERE used_at IS NULL`); a second use is rejected |

### DeliveryAttempt (1y)

`id`, `investigation_id`, `rca_version`, `channel_type` (`MATTERMOST`), `channel_ref`,
`posting_mode_at_delivery`, `attempt_no`, `status` (`PENDING`,`DELIVERED`,`FAILED`,`GAVE_UP`),
`external_post_id`, `error`, `next_attempt_at`, `delivered_at`. Investigation delivery status =
latest attempt (FR-023).

### Grade (append-only history, 1y)

`id`, `investigation_id`, `verdict` (`CORRECT`,`PARTIALLY_CORRECT`,`WRONG`), `actual_root_cause`
(redacted text; required when verdict ≠ `CORRECT`), `actual_category`, `top1_correct` (derived:
verdict=`CORRECT`), `usefulness` (`USEFUL`,`NOT_USEFUL`, nullable), `grader` (SSO subject),
`channel` (`MATTERMOST`,`WEB`), `created_at`, `supersedes_id`. A grade is accepted only from a
user whose SSO groups include one of the service's `owning_groups` (FR-040); auditors cannot grade. Latest row per investigation is used
for KPIs (FR-030); usefulness may be recorded alone (button) and is merged into the latest grade
view.

### IncidentMemoryEntry (mutable embedding, kept)

| Field | Type | Rules |
|---|---|---|
| id | uuid | PK |
| provenance | enum `GRADED_INVESTIGATION`,`IMPORTED` | Principle V |
| investigation_id | uuid | nullable; may point to a purged tombstone |
| historical_incident_id | uuid | nullable |
| service_id | uuid | |
| occurred_at | timestamptz | |
| alert_pattern | jsonb | alert names, key labels |
| symptoms | text | redacted |
| root_cause | text | redacted actual cause (from latest grade or import) |
| root_cause_category | enum | |
| evidence_summary | text | redacted |
| resolution | text | redacted |
| source_ref | text | import `sourceSystem:sourceId` or investigation URL |
| signature_text | text | canonical text embedded (R8) |
| embedding | vector(1024) | HNSW `vector_cosine_ops` |
| embedding_model | text | re-embed on change |
| grade_verdict | enum | for graded ones |
| created_at / updated_at | | updated when a grade changes |

Created/updated when an investigation receives (or changes) a grade (FR-032) or on import (FR-033).

### ImportRun (kept)

`id`, `started_by`, `started_at`, `finished_at`, `dry_run`, `manifest` (jsonb), `status`
(`VALIDATING`,`IMPORTING`,`COMPLETED`,`FAILED`), `counts` (`{total, imported, updated, skipped,
redactions:{EMAIL:n,…}}`), `skipped` (jsonb list `{line, sourceId, reason}`).

### HistoricalIncident (kept)

`id`, `import_run_id`, `source_system`, `source_id` (unique with source_system → idempotent
upsert), `service_id`, `title`, `started_at`, `resolved_at`, `severity`, `alerts` (jsonb),
`symptoms`, `root_cause`, `root_cause_category`, `contributing_factors`, `resolution`, `postmortem`
(redacted markdown), `links`, `evidence_snapshot_ref` (stored redacted bundle object, nullable).
Format: [contracts/historical-incident-import.v1.schema.json](./contracts/historical-incident-import.v1.schema.json).

### BenchmarkCase (kept)

`id`, `origin` (`IMPORTED`,`GRADED_INVESTIGATION`,`SYNTHETIC`), `historical_incident_id` /
`investigation_id`, `service_key`, `alert_fixture` (jsonb), `evidence_fixture` (jsonb, redacted
recorded connector responses), `replayability` (`REPLAYABLE`,`LABEL_ONLY`), `label_root_cause`,
`label_category`, `active` (bool), `created_at`.

### BenchmarkRun / BenchmarkResult (kept)

Run: `id`, `release_version`, `model_routing_version`, `prompt_set_sha`, `started_at`, `suite`,
`metrics` (jsonb: top1, top3, insufficientRate, citationValidity, verifierFlipRate, cost, latency,
injectionPassRate), `baseline_run_id`, `regression` (bool), `waiver` (jsonb: approvers, reason) for
Principle IV. Result: `run_id`, `case_id`, `top1_match`, `top3_match`, `outcome`, `usage`,
`trace_ref`.

### AuditEvent (append-only, audit retention: default 7 years, monthly partitions)

`id`, `occurred_at` (partition key), `actor` (SSO subject, Mattermost user id, alert source name or
`system`), `actor_role` (`VIEWER`,`OPERATOR`,`AUDITOR`, null for machines), `action`
(`SERVICE_CREATED`, `SERVICE_UPDATED`, `POSTING_MODE_CHANGED`, `KILL_SWITCH_ACTIVATED`,
`KILL_SWITCH_RELEASED`, `IMPORT_RUN`, `RETENTION_PURGE`, `EXTERNAL_CALL`, `EXTERNAL_CALL_BLOCKED`,
`GRADE_RECORDED`, `GRADE_CHANGED`, `CALLBACK_REJECTED`, `LOGIN`), `target_type`/`target_id`,
`before`/`after` (jsonb, redacted), `investigation_id` (nullable; may point to a purged tombstone),
`classification` (`READ`,`WRITE`,`BLOCKED`) for external calls (US7-3, SC-005), `prev_hash`/`hash`.

**Coverage of FR-035 and the contracts** (every audited event has exactly one action value):

| Audited event (source) | `action` |
|---|---|
| Service onboarding (FR-035; `POST /services`) | `SERVICE_CREATED` |
| Service configuration change incl. data sources, routing rules, budgets, thresholds (FR-035; `PUT /services/{key}`) | `SERVICE_UPDATED` |
| Posting-mode change (FR-022, FR-035; `PUT /services/{key}/posting-mode`) | `POSTING_MODE_CHANGED` |
| Kill-switch activation / release, global or per service (FR-017, FR-035) | `KILL_SWITCH_ACTIVATED` / `KILL_SWITCH_RELEASED` |
| First grade of an investigation, from web UI or Mattermost (FR-028, FR-035) | `GRADE_RECORDED` |
| A later grade that supersedes an earlier one (FR-030, FR-035; US3-4) | `GRADE_CHANGED` (before/after = previous and new grade id, verdict, usefulness) |
| Historical import run, dry run or real (FR-033, FR-035) | `IMPORT_RUN` |
| Retention purge: 1-year row/partition purge and audit-partition drop (FR-026, FR-035, R16) | `RETENTION_PURGE` |
| External-system call executed (connectors, silences reader, Mattermost, model endpoint) (FR-035, US7-3) | `EXTERNAL_CALL` (`READ`/`WRITE`) |
| External call refused by the read-only guard or policy (connector-spi C7) | `EXTERNAL_CALL_BLOCKED` (`BLOCKED`) |
| Mattermost callback rejected: invalid or expired signature, nonce already used or unknown, or acting user ≠ bound user (FR-039; chat-delivery-spi "Callback security"; `401`/`409` on `/integrations/mattermost/*`); intake webhook authentication failure or source address outside the source's allow-list (FR-041; `401`/`403` on `/intake/*`). Rate-limited calls (`429`) are counted in metrics, not audited, so a flood cannot flood the audit table | `CALLBACK_REJECTED` |
| SSO login (R14; not required by FR-035) | `LOGIN` |

**Content rule (FR-035)**: audit events outlive the 1-year data, so they hold metadata only:
configuration before/after for services, routing rules, posting mode and kill switch; for
`GRADE_RECORDED`/`GRADE_CHANGED` the grade id(s), verdict, usefulness, grader and channel, never
`actual_root_cause` text; for `EXTERNAL_CALL*` the connector, operation (method + path template or
k8s verb/kind), target data source and classification, never query results; for `IMPORT_RUN` the run
id, manifest and counts, never incident content; for `CALLBACK_REJECTED` the endpoint, source
instance or callback action, reason (`SIGNATURE_INVALID`, `SIGNATURE_EXPIRED`, `NONCE_REUSED`,
`USER_MISMATCH`, `TOKEN_INVALID`, `SOURCE_NOT_ALLOWED`) and
the caller address, never the request body. Enforced by typed audit-event builders in `safety` (no
free-form payloads) and a test.

**Retention and purge (FR-035, R16)**: range-partitioned **monthly** on `occurred_at`, independent
of the trace/evidence partitions. The daily `RetentionJob` drops `audit_event` partitions whose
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
`usefulness_rate`, `cost_per_investigation`, `unapproved_actions`, `blocked_attempts`,
`grading_rate_7d`. Computed monthly and before retention purges (R16, R20).

## Indexes (non-exhaustive)

- `alert (alert_key) WHERE status='FIRING'`; `alert (service_id, first_received_at)`.
- `investigation (status, severity_rank, first_alert_at)` for the queue;
  `investigation (service_id, started_at DESC)` for the list/filter (FR-024).
- `trace_step (investigation_id, seq)` PK; `evidence_item (investigation_id, label)` unique.
- `grade (investigation_id, created_at DESC)`.
- `alert (source_instance, first_received_at) WHERE silenced_at IS NULL` for the silence poller (R20).
- `audit_event (occurred_at)` partition key; `audit_event (investigation_id)`, `(action, occurred_at)`.
- `incident_memory_entry USING hnsw (embedding vector_cosine_ops)`; `(service_id)`.
- `historical_incident (source_system, source_id)` unique.
