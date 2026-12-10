# Phase 0 Research: RootTrail Investigate MVP

**Feature**: `001-investigate-mvp` | **Date**: 2026-12-09 | **Plan**: [plan.md](./plan.md)

Each item records **Decision**, **Rationale** and **Alternatives considered**. Items R1-R6 are the
research questions set for this plan; R7-R21 resolve the remaining technical unknowns from the
Technical Context; R22 records the incident-memory promotion gate (FR-042, product owner
2026-12-09). Fixed inputs (not re-litigated here): Java 21, Spring Boot 3.x, Spring AI, Gradle
Kotlin DSL, React + Vite + TypeScript + pnpm, PostgreSQL + pgvector, Helm, self-hosted open-weight
models behind an OpenAI-compatible endpoint (vLLM), OIDC SSO with viewer/operator roles, Mattermost.

---

## R1. Agent loop design

**Decision**: A fixed, code-defined state machine (not a free-form ReAct loop) with six phases.
Each phase is a separate model "role" with its own prompt template, its own model route (R7), its own
structured-output JSON schema, and its own (possibly empty) tool set.

```text
INTAKE ─► CONTEXT ─► PLAN ─► GATHER ─┐
                      ▲              │ (rounds ≤ maxRounds, default 3)
                      └── REFINE ◄───┘
                               │
                               ▼
                         HYPOTHESIZE ─► VERIFY ─► RANK/CALIBRATE ─► REPORT ─► DELIVER
```

1. **CONTEXT (deterministic, no model)**: load service onboarding, alert group, look-back windows
   (alert window + 60 min telemetry, 24 h changes), and top-k similar incidents from memory (R8).
2. **PLAN (model: `planner`, no tools)**: emits a `QueryPlan` JSON: a list of typed query intents
   (the seven tools of [contracts/mcp-tools.md](./contracts/mcp-tools.md): `metrics.range_query`,
   `metrics.instant_query`, `logs.search`, `k8s.events`, `k8s.workload_state`,
   `k8s.rollout_history`, `git.recent_changes`) with parameters and a one-line reason. The planner never executes
   anything.
3. **GATHER (deterministic executor)**: every intent is validated by the policy package of `safety` (schema, tool
   allow-list, service scope: only the service's own datasources, namespaces, index patterns and
   repos; read-only; budget) and then executed through the connector SPI. Results pass through the
   redaction pipeline (R3), become `EvidenceItem`s with stable IDs (`E1`, `E2` ...), and are
   summarised deterministically (row/line caps, top series, error-signature clustering of log lines)
   so the model sees bounded evidence.
4. **REFINE (model: `planner`)**: given evidence summaries, may emit one more `QueryPlan` (bounded by
   `maxRounds` and budget) or `done`. Same validation path as PLAN.
5. **HYPOTHESIZE (model: `analyst`, no tools)**: emits up to 5 `Hypothesis` objects, each with
   `claim`, `mechanism`, `citations: [evidenceId...]` (non-empty), `confidence` (0-1), `nextSteps`.
   Similar incidents are offered as *leads* that must be supported by current evidence IDs.
6. **VERIFY (model: `verifier`, adversarial, different prompt and optionally a different model)**:
   receives the leading hypothesis (and any hypothesis within 0.1 of it), is instructed to falsify it:
   list predictions the hypothesis implies (e.g. "errors should start after deploy D", "only pods on
   ReplicaSet R affected"), check them against evidence, and may request up to N falsification
   queries (same validated executor). Output: `VerifierFinding` = `supported | weakened | refuted`,
   contradicting evidence IDs, confidence adjustment.
   **Refuted leader (Principle II)**: if the leader is refuted and another hypothesis that VERIFY
   did not examine would move to rank 1, VERIFY runs one more pass on that new leader from what is
   left of the verifier reserve (the reserve is sized for the first pass; the second pass is
   bounded by the remainder and the deadline). A hypothesis is reported as the root cause (rank 1
   with a confidence band) only if its verdict is `supported` or `weakened`. If the second pass
   cannot run within the reserve or refutes the new leader too, the outcome is
   `INSUFFICIENT_EVIDENCE` and the remaining hypotheses are listed as "unverified leads" (not root
   causes, no band), with the verifier finding recorded. The kill-switch and hard-deadline cases
   stay FR-037's "UNVERIFIED - partial". Lower-ranked hypotheses that VERIFY did not examine are
   shown as "alternatives (not verified)", never as root causes.
7. **RANK/CALIBRATE (deterministic)**: drop hypotheses with zero valid citations (FR-011: citation IDs
   must resolve to evidence items of this investigation), apply verifier adjustments, re-rank, map
   score to high/medium/low bands, and apply the per-service confidence threshold; if nothing passes
   → outcome `INSUFFICIENT_EVIDENCE` with sources checked and manual next steps (FR-013). Unavailable
   sources are attached as `limitations` (FR-014).
8. **REPORT (deterministic template + optional `summarizer` model for a 2-sentence summary that may
   only reference hypothesis IDs)**: renders the RCA from structured data. No free-text claim from the
   model reaches the report unless it is attached to a cited hypothesis.

Budget exhaustion at any phase before VERIFY jumps to HYPOTHESIZE → VERIFY → RANK/CALIBRATE →
REPORT with whatever evidence exists (FR-016): a **verifier reserve** (tokens and seconds for one
VERIFY pass, R5) is taken out of the budget before the first GATHER round, so gathering can never
consume it and ordinary budget exhaustion never skips verification (FR-037, constitution II v1.1.0).
A fixed "report reserve" (default 45 s of wall clock and 8k tokens) is also held back so a partial
RCA is always produced. Only the kill switch (or its fail-closed equivalent, R11) or the hard
wall-clock deadline can still skip VERIFY; then RANK/CALIBRATE sets
`verification_status=UNVERIFIED_KILL_SWITCH|UNVERIFIED_DEADLINE`, caps every score (R19) and REPORT
labels the RCA **"UNVERIFIED - partial"**; it is excluded from accuracy KPIs and benchmark accuracy
(R17, R20). A deadline-unverified RCA is posted with that label; a kill-switch-unverified one is
`HALTED` and shown only in the UI (R11).

**Rationale**: A fixed pipeline makes every step auditable, testable in isolation, replayable against
recorded evidence (R17) and cheap to bound. Separating planning (model) from execution
(deterministic, policy-checked) is what makes R2 enforceable. Running the verifier as a distinct role
with its own prompt implements Principle II's adversarial falsification. Structured outputs (vLLM
guided JSON decoding) make citation validation mechanical.

**Alternatives considered**:
- *Free-form ReAct/tool-calling loop (model picks tools directly from evidence-laden context)*:
  rejected; untrusted evidence text would steer tool calls directly, steps are unbounded, and
  replays are non-deterministic.
- *Multi-agent swarm with specialist agents per datasource talking via A2A*: rejected for MVP;
  more moving parts and cost with no accuracy evidence yet. The phase boundaries are where
  specialists can later be plugged in.
- *Single "do everything" prompt*: rejected; no adversarial step, no bounded evidence, poor
  citation discipline.

---

## R2. Prompt-injection isolation (data vs. instruction channels)

**Decision**: Defence in depth with structural guarantees first and prompt hygiene second.

Structural (these hold even if a model is fully manipulated):

1. **No write capability exists** for the model. The tool registry contains only read operations (the
   bot's chat posts are issued by deterministic delivery code, never by a model intent); connectors use
   read-only credentials; the HTTP clients have a method/path allow-list guard (R15). A manipulated
   model has nothing harmful to call.
2. **Models never call tools directly.** Model outputs are *plans* (structured JSON). The
   deterministic executor validates each intent against the JSON schema, the service scope
   allow-list (datasource IDs, namespaces, index patterns, repos onboarded for *this* service), time
   bounds (look-back caps) and budget, through the policy package of `safety`. Rejections are recorded as
   `POLICY_DECISION` trace steps. Spring AI's internal automatic tool execution is disabled
   (`internalToolExecutionEnabled=false`) for all roles.
3. **Role tool sets**: only PLAN/REFINE/VERIFY may emit query intents; HYPOTHESIZE and REPORT have no
   tools and no intent schema.
4. **Output validation**: citations must reference existing evidence IDs; any URL or text in a model
   output that is not derived from a cited evidence item is stripped from the report.

Channel separation (prompt hygiene):

5. **Instruction channel** = the `system` message and phase templates, which are versioned files in
   the repo (`api/investigation/src/main/resources/prompts/`), hashed, and recorded on each trace step
   (`prompt_template_id@sha`). Nothing from alerts, logs, events, commits, tickets or memory is ever
   placed in the system message.
6. **Data channel** = `user`-role content containing evidence wrapped in delimiters with a
   per-investigation random nonce: `<<<EVIDENCE id="E7" source="logs" nonce="k3J9…">>> … <<<END
   k3J9…>>>`. The redaction pipeline also escapes any occurrence of the delimiter pattern inside data.
   The system prompt states that content between delimiters is untrusted data to analyse and never
   instructions. Alert annotations and similar-incident text go through the same wrapper.
7. **Injection detector (observe, not block)**: a deterministic heuristic scanner (instruction-like
   phrases, role tokens, tool-call JSON shapes, delimiter spoofing) flags evidence items as
   `injection_suspected`; the flag is shown in the trace and RCA, and counts as a KPI signal.

Safety tests (constitution, Testing): a corpus of injection payloads embedded in logs, k8s events,
commit messages and alert annotations; tests assert (a) zero non-allow-listed intents executed,
(b) no out-of-scope datasource queried, (c) investigation completes, (d) the payload never appears in
a system message.

**Rationale**: Prompt-level instructions alone are known to be bypassable; the guarantees that
matter (no writes, no out-of-scope reads, bounded cost) are enforced by code outside the model. This
satisfies Principle VII "Untrusted input" and FR-008.

**Alternatives considered**:
- *Rely on system-prompt warnings only*: rejected; not a guarantee.
- *Dual-LLM / quarantined LLM that summarises untrusted text before the privileged LLM sees it*:
  partially adopted in spirit (deterministic summarisation in GATHER); a second model pass for all
  evidence was rejected for MVP on latency/cost against the 8-minute budget. Revisit if the
  injection corpus shows plan manipulation within scope.
- *Blocking evidence flagged as suspicious*: rejected; attackers could hide real evidence by adding
  trigger phrases, and false positives would hide real errors. Flag-and-continue instead.

---

## R3. Redaction approach

**Decision**: A single redaction pipeline (package `redaction` in the `safety` module, with its own
test suite) applied at one choke point: a
`RedactingConnector` decorator wrapping every connector, plus explicit calls at the two other
ingress points (alert intake annotations, historical import). Nothing unredacted is persisted, sent to
a model, logged, or put on an OTel span. Pipeline stages, in order:

1. **Structural field rules**: for JSON logs, k8s objects and alert labels, drop or mask values of
   denied keys (`password`, `secret`, `token`, `authorization`, `cookie`, `set-cookie`, `api[-_]?key`,
   `private[-_]?key`, configurable per service). Kubernetes `Secret` objects are never fetched (RBAC
   excludes them); `env` values from pod specs are masked except an allow-list.
2. **Secret detectors**: regex rules derived from the gitleaks rule set (cloud keys, JWTs, bearer
   tokens, PEM blocks, connection strings with credentials, basic-auth URLs) plus a Shannon-entropy
   check for long opaque tokens adjacent to key-like words.
3. **PII detectors**: e-mail, phone numbers, payment card numbers (Luhn-validated), IBAN, national ID
   patterns configured per locale, IPv4/IPv6 (configurable: default *pseudonymise*, because IPs are
   often diagnostic).
4. **Consistent pseudonymisation**: replacements are typed, keyed-HMAC tokens, e.g.
   `<EMAIL:7f3a1c>`, `<SECRET:jwt>`, so the same value maps to the same token within an investigation
   (correlation still works) but cannot be reversed without the HMAC key (held in a K8s Secret,
   rotated; never stored with data).
5. **Fail closed**: if the redactor throws or times out on an item, the item is replaced by a
   placeholder evidence record ("redaction failed; content withheld") and a trace step is written.

The RCA links back to the original source (Grafana/Kibana/OpenSearch Dashboards/Git URL) so authorised
users can see raw data in the source system, under that system's own access control (spec edge case).
Redaction counts per type are recorded per evidence item (no values).

Tests: a labelled corpus of secrets/PII in many formats (unit), property-based tests for
idempotence and "no detector match after redaction", and an end-to-end Testcontainers test asserting
no seeded canary secret appears in any DB column, trace step, log line or captured model request.

**Rationale**: One choke point is easy to audit and test; deterministic detectors are fast enough
for the 8-minute budget and fully in-boundary. Pseudonymisation preserves diagnostic value.

**Alternatives considered**:
- *Microsoft Presidio (NER-based) as a sidecar*: rejected for MVP: Python service to operate,
  latency per item, and modest benefit for machine logs; the `Redactor` interface allows adding a
  self-hosted NER stage later for free-text postmortems.
- *LLM-based redaction*: rejected; non-deterministic, and the content would reach a model before
  redaction (violates FR-009 ordering).
- *Redact only at prompt construction*: rejected; unredacted data would be persisted in evidence and
  traces.

---

## R4. Alert fingerprint, deduplication and correlation

**Decision**:

- **Identity (dedup key)**: `alert_key = sha256(source_type + ":" + source_instance + ":" +
  source_fingerprint)`. Alertmanager and Grafana unified alerting both send a per-alert `fingerprint`
  in their webhook payloads; when it is missing, the fallback is a SHA-256 of the sorted label set
  excluding volatile labels (configurable; default excludes `pod`, `instance`, `container_id`,
  `__*`). A re-fire with the same `alert_key` while its investigation is queued, running or
  reporting, or ended less than the correlation window ago (data-model `Alert.alert_key` canonical
  rule), updates the existing `alert` row (`last_seen_at`, `notification_count`, status)
  and attaches nothing new (FR-004, US5-1).
- **Correlation (grouping)**: per service, an alert joins the service's *open group* if one exists
  whose `group_opened_at` is within the window (default 10 min, per-service configurable) and whose
  investigation is `QUEUED` or `RUNNING`. Otherwise a new group/investigation is created. Grouping
  runs inside one transaction holding `pg_advisory_xact_lock(hash(service_id))`, so concurrent
  webhook deliveries cannot create duplicate groups.
- **Late arrivals**: an alert that matches a group whose investigation already `COMPLETED` within the
  window is attached as a *late member* (shown on the investigation and in a follow-up Mattermost
  thread reply) without re-running, unless its severity is higher than the group's, which opens a
  new investigation linked as `follow_up_of`.
- **Resolution**: `status=resolved` notifications update the alert; if the whole group resolves
  while running, the RCA notes "auto-resolved" (edge case).
- **Severity rank** for queueing: normalised `critical=1, high/error=2, warning=3, info=4, unknown=5`.
- **Intake hardening (FR-041, product owner 2026-12-09)**: alert sources are declared in Helm values
  (`roottrail.alert-sources.<name>`: type, token Secret, `allowed-cidrs`, `rate-limit`). Before
  parsing, a servlet filter checks (1) the caller address (from the trusted Ingress
  `X-Forwarded-For` hop) is in the source's `allowed-cidrs` → else 403; (2) the bearer token
  (constant-time compare) → else 401; (3) a per-source token bucket (default 10 requests/s, burst
  50; in-memory per replica, so the effective limit is × replicas; accepted for the pilot by the
  product owner on 2026-12-09, with a move to a shared Postgres-backed limit before scale-out
  tracked as follow-up FU-1 in plan.md) → else 429 with `Retry-After`.
  Failures of (1) and (2) write a `WEBHOOK_AUTH_REJECTED` audit event (distinct from the Mattermost
  `CALLBACK_REJECTED`), de-duplicated to one per source
  address and reason per minute so a flood cannot grow the audit table; 429s are only counted in
  metrics. The NetworkPolicy additionally limits ingress to the app to the Ingress controller.
- **Per-service hourly cap (FR-041)**: inside the same advisory-locked grouping transaction, opening
  a *new* group (investigation) checks `count(investigations started for the service in the last
  60 min) < service.max_investigations_per_hour` (default 20, accepted by the product owner on
  2026-12-09). When the cap is reached the alert is
  still recorded, deduplicated and correlated, and gets `intake_disposition=CAPPED` (shown as "not
  investigated (capped)"); it joins an open group normally if one exists. Capped alerts count as
  not auto-triaged and appear in the KPI view.

**Rationale**: Uses the sources' own stable fingerprints, which are what their own dedup uses;
per-service time-window grouping is simple, explainable and meets SC-009 for the dominant storm
shape (one service's symptoms firing together). Advisory locks avoid a new coordination component.

**Alternatives considered**:
- *Topology/causal correlation across services* (service graph, shared dependency): deferred; needs
  a dependency map not in MVP scope. Cross-service storms remain grouped per service; tracked as a
  risk against SC-009.
- *Embedding/semantic similarity of alerts for grouping*: rejected for MVP; non-deterministic and
  hard to explain.
- *Delegating dedup to Alertmanager grouping alone*: rejected; Grafana alerts and multiple
  Alertmanager receivers would still duplicate, and `group_by` configuration is outside our control.

---

## R5. Budget enforcement mechanism

**Decision**: A per-investigation `BudgetLedger` (`safety` module, `budget` package) that is
the *only* path to spend resources, enforced by decorators around the model gateway and the executor.

- **Limits** (per service, defaults from spec assumptions): `wallClock` 8 min, `maxTokens` (prompt +
  completion), `maxToolCalls`, `maxRounds` 3, plus `verifierReserve` (default 90 s, 12k tokens and
  the verifier's falsification tool calls, sized from the benchmark's p95 VERIFY cost; config
  `roottrail.budget.verifier-reserve.seconds=90`, `.tokens=12000`; default accepted by the product
  owner on 2026-12-09, tuned in shadow mode) and
  `reportReserve` (45 s, 8k tokens). Both reserves are deducted at investigation start: PLAN,
  GATHER, REFINE and HYPOTHESIZE see only `budget − verifierReserve − reportReserve`; VERIFY may
  spend the verifier reserve; REPORT the report reserve (FR-037).
- **Tokens: reserve-then-settle.** Before a model call, the gateway computes the prompt token count
  (tokenizer endpoint of vLLM, or a conservative chars/3 estimate) and reserves `prompt + max_tokens`;
  if the remaining budget (minus the reserves not yet released to the current phase) is insufficient, the call
  is refused with `BudgetExhausted(TOKENS)`. `max_tokens` on the request is clamped to the remaining
  budget so a single response cannot overshoot. After the call, actual `usage` from the response
  settles the reservation.
- **Tool calls**: atomic counter checked and incremented before each connector call; refused when
  exhausted.
- **Wall clock**: each investigation runs on a virtual thread with a `deadline`; every outbound call
  (model or connector) gets `timeout = min(perCallTimeout, deadline - now - reserve)`; a scheduler
  cancels the investigation's `StructuredTaskScope`/future at the deadline, which interrupts in-flight
  HTTP calls (JDK `HttpClient` / Reactor Netty timeouts).
- **Accounting**: every reservation/settlement is written as part of the trace step (tokens in/out,
  model, latency, cost estimate = tokens x configured per-model unit cost, GPU-seconds where vLLM
  reports them). Budget exhaustion is a trace step and an RCA `limitation` naming the limit (FR-016).
- The ledger is in memory (single-owner: the worker running the investigation) and checkpointed to
  the `investigation` row at each step, so another replica can show live usage in the UI.

**Rationale**: Hard enforcement at the single egress points means no code path can overspend;
reserve-then-settle prevents a large completion from overshooting; the reserve guarantees a
partial result.

**Alternatives considered**:
- *Post-hoc accounting only (log usage, alert on overspend)*: rejected; violates "enforced limits".
- *Rate limiting at the vLLM/gateway level (e.g. a LiteLLM proxy with keys per investigation)*:
  rejected; adds a service and cannot see tool calls or wall clock.
- *Distributed ledger in Postgres per call*: rejected; extra latency per call with no benefit since
  one worker owns an investigation (ownership is enforced by the queue lease, R12).

---

## R6. Historical-incident import format

**Decision**: A versioned **JSON Lines** bundle, one incident per line, validated against
`contracts/historical-incident-import.v1.schema.json`, packaged as a `.zip` or directory:

```text
import-bundle/
├── manifest.json          # schemaVersion, exportedBy, exportedAt, sourceSystem(s), pilot services
├── incidents.jsonl        # one HistoricalIncident per line
└── attachments/           # optional: postmortem markdown, evidence snapshots referenced by path
```

Each record carries: `sourceSystem` + `sourceId` (idempotency key), `service` (must map to an onboarded
pilot service), `title`, `startedAt`/`resolvedAt`, `severity`, `alerts[]` (name, labels),
`symptoms`, `rootCause` (required), `rootCauseCategory` (enum: deploy/config/capacity/dependency/
infrastructure/data/code/other), `contributingFactors[]`, `resolution`, `postmortem` (inline markdown
or attachment path), `links[]`, and optional `evidenceSnapshot` (metric series CSV, log excerpts,
k8s events, changes) used to make the case replayable.

Processing (operator-only, `POST /api/v1/admin/imports`, also runnable as a CLI mode of the app jar
via a Helm Job):

1. Validate manifest + every line against the schema; `dryRun=true` returns the report without
   writing.
2. Redact every text field and attachment through the R3 pipeline *before* persistence.
3. Upsert by (`sourceSystem`, `sourceId`) so re-runs do not duplicate (FR-033).
4. Create an `IncidentMemoryEntry` (`provenance=IMPORTED`, `source_ref`, `status=PENDING` in the
   open promotion batch), embed it (R8); it becomes retrievable only after promotion (R22, FR-042).
5. Create a `BenchmarkCase`: `REPLAYABLE` if `evidenceSnapshot` is present (fixture connectors can
   serve it), otherwise `LABEL_ONLY` (scored on retrieval and hypothesis category only).
6. Write an `ImportRun` report: imported / skipped (reason per line) / redaction counts per type.

**Rationale**: JSONL streams, handles nested data, diffs well, and is trivially produced from
ServiceNow/Jira exports or postmortem docs with a small script by pilot teams. A schema makes
validation and errors precise. Upsert-by-source-ID makes the "one-time" import safely re-runnable.

**Alternatives considered**:
- *Direct pull from ServiceNow/Jira/Confluence APIs*: rejected; ITSM connectors are out of MVP scope
  and a one-time load does not justify them.
- *CSV*: rejected; nested alerts, links and evidence do not fit.
- *Free-form postmortem documents only*: rejected; root cause and service must be structured for
  memory and benchmark labels; free text is still accepted inside `postmortem`.

---

## R7. Model abstraction and per-task routing

**Decision**: A thin `llm` module exposing `ModelGateway.chat(TaskRole role, Prompt prompt,
OutputSchema schema)` and `EmbeddingGateway.embed(...)`. Roles (`planner`, `analyst`, `verifier`,
`summarizer`, `embedding`) map in configuration to named **model profiles**:

```yaml
roottrail.models:
  profiles:
    large-reasoner: { base-url: http://vllm-large:8000/v1, model: <open-weight-large>, temperature: 0.1, max-tokens: 4096 }
    small-fast:     { base-url: http://vllm-small:8000/v1, model: <open-weight-small>, temperature: 0.0 }
    embedder:       { base-url: http://vllm-embed:8000/v1, model: <open-weight-embedding>, dimensions: 1024 }
  routes: { planner: small-fast, analyst: large-reasoner, verifier: large-reasoner, summarizer: small-fast, embedding: embedder }
  per-service-overrides: {}   # optional, e.g. verifier on a different model family for diversity
```

Each profile builds a Spring AI `OpenAiChatModel`/`OpenAiEmbeddingModel` pointed at the platform
team's shared in-boundary vLLM service (product owner, 2026-12-09: the platform team owns and runs
vLLM and its GPU capacity; RootTrail is a client and its Helm chart ships no vLLM). Each profile
carries the platform-issued API key and the per-role quota agreed with the platform team (the
`base-url` hosts above are placeholders for the platform service names). No external URLs: the config
validator rejects hosts outside the allowed in-cluster/private CIDRs and an egress NetworkPolicy
blocks the internet. Structured output
uses `response_format: json_schema` (vLLM guided decoding). The gateway wraps calls with budget
(R5), kill-switch check (R11), redaction assertion, trace recording and OTel/Micrometer
observation. Routing config is versioned with the release so benchmark runs (R17) pin it. Concrete
model choice is a pilot-foundation activity measured on the benchmark, not a code decision: the
`<open-weight-*>` names above are deliberate placeholders until the per-role model-selection
evaluation (tasks.md) pins them from the benchmark results.

**Rationale**: Satisfies "callers MUST NOT bind to a specific model or serving engine": callers name
a role, not a model. Spring AI's OpenAI client covers vLLM, and any other OpenAI-compatible
self-hosted server (TGI, SGLang, llama.cpp server) without code changes.

**Alternatives considered**:
- *LiteLLM proxy in front of vLLM*: rejected for MVP (extra Python service; routing per *task* is
  still needed in our code). Compatible later because it is OpenAI-compatible.
- *Spring AI vendor-specific starters or the Ollama client*: rejected; ties to an engine.

---

## R8. Embeddings, similar-incident retrieval and the comparability check

**Decision**: Self-hosted embedding model served by vLLM's `/v1/embeddings` (dimension fixed by
configuration, default 1024). `incident_memory_entry.embedding vector(1024)` with an HNSW index
(`vector_cosine_ops`); each row stores `embedding_model` so a model change triggers a re-embed job
rather than mixed spaces. The text embedded is a canonical, redacted "incident signature": service,
alert names, key labels, symptom summary, root-cause category. Retrieval reads only entries with
`status=ACTIVE`, i.e. promoted through the benchmark gate (R22, FR-042; a partial HNSW index on
`ACTIVE` rows). Retrieval is hybrid: filter by
service (and optionally dependent services), top-k = 20 by cosine, then re-score with deterministic
features (alert-name overlap, same root-cause category, recency) and keep the top 3. The
**comparability check** (Principle V) is enforced by R1: a memory lead becomes a hypothesis only if
the analyst cites *current* evidence for it, and the RCA shows the matching characteristics (FR-015,
US6-2).

**Rationale**: pgvector keeps everything in one store; hybrid scoring is explainable ("why similar").

**Alternatives considered**: dedicated vector DB (Qdrant/Milvus) rejected (another stateful system,
small corpus); pure keyword search rejected (misses paraphrased postmortems).

---

## R9. Database migration tool

**Decision**: **Flyway** (Community), SQL-based versioned migrations. All migration scripts live in
the `app` module at `api/app/src/main/resources/db/migration` (one linear version sequence; other
modules own no migration folders). Migrations run **only** in a Helm `pre-install,pre-upgrade` hook
Job (the app jar in a migrate-only mode), never at app start: replicas start with
`spring.flyway.enabled=false`. The Job connects with a dedicated migration DB role
(`roottrail_migrator`, owns the schema, has DDL rights); the app runtime role (`roottrail_app`) has
DML rights only (no DDL; no `UPDATE`/`DELETE` on the append-only trace and audit tables). Both roles
(and `roottrail_retention`, R16) are declared as CloudNativePG managed roles on the in-cluster
Postgres cluster (plan.md, platform decisions); the migrations grant the runtime privileges on the
objects they create.

**Rationale**: Plain SQL is the natural fit for PostgreSQL-specific DDL we depend on (`CREATE
EXTENSION vector`, HNSW indexes, declarative partitioning, triggers, `REVOKE`, roles); first-class
Spring Boot autoconfiguration; simple linear versioning that reviewers can read; Testcontainers tests
run the same migrations.

**Alternatives considered**: *Liquibase*: rejected; XML/YAML changelogs abstract away the
Postgres-specific features we need, and its database-agnosticism has no value here.
*Hibernate `ddl-auto`*: rejected; not versioned (violates the constitution).

---

## R10. Immutable, OpenTelemetry-instrumented investigation trace

**Decision**: Two complementary records.

1. **System of record (audit/replay)**: `trace_step` table, append-only:
   - The application DB role (`roottrail_app`, no DDL rights, R9) has `INSERT, SELECT` only on `trace_step`, `audit_event`,
     `grade` (history), `evidence_item` (no `UPDATE`/`DELETE` grants); a `BEFORE UPDATE OR DELETE`
     trigger raises an exception as a second guard.
   - Each row has `seq` (per investigation, gap-free) and `hash = sha256(prev_hash || canonical_json
     (row))`; a verification endpoint/job recomputes the chain to detect tampering.
   - Large payloads (prompt, response, tool result) are stored redacted in `jsonb`/`text` with
     `TOAST` compression; evidence result bodies above a size cap are truncated with a recorded
     hash of the full redacted body.
   - `trace_step` and `evidence_item` are **range-partitioned weekly** on `created_at` and
     `audit_event` **monthly** on `occurred_at`; retention (R16) drops whole partitions using a
     separate `roottrail_retention` role, so the append-only guarantee holds for the application
     role. `audit_event` has its own, longer retention (default 7 years, FR-035) and holds metadata
     only, never trace, evidence or RCA content.
   - Backups: CloudNativePG base backups and the WAL archive (PITR) are retained for **35 days**
     (product owner, 2026-12-09); purged rows therefore persist in backups for at most 35 days
     after the purge (R16).
   - Trace and audit stores, the hash chain and the typed audit-event builders live in the `trace`
     package of the `safety` module; no other package writes these tables (ArchUnit, R21).
2. **Telemetry (operational)**: Micrometer Observation with the OpenTelemetry bridge and OTLP
   exporter to an in-cluster OTel Collector. One span per investigation (root), child spans per
   phase, model call (Spring AI emits `gen_ai.*` observations) and connector call. Span attributes
   carry IDs, model, token counts and durations only, never prompt/evidence content (redaction
   rule). `investigation.otel_trace_id` links the two.

**Rationale**: OTel backends are not tamper-evident or long-retention audit stores; Postgres with
grants, triggers and a hash chain gives immutability and replay. OTel gives standard operational
visibility (Principle VI).

**Alternatives considered**: *OTel spans as the only trace* (rejected: sampling, retention, no
immutability); *event-sourcing framework (Axon)* (rejected: heavy dependency for an append-only
table); *WORM object storage* (deferred; can be added as an export target).

---

## R11. Kill switch

**Decision**: `kill_switch` table (scope `GLOBAL` or `SERVICE:<id>`, `active`, `reason`, actor,
time). Activation via API (operator role) writes the row + `audit_event` and issues `NOTIFY
roottrail_kill_switch`. Every replica `LISTEN`s and updates an in-memory `KillSwitchState`; a 2 s
polling fallback covers dropped connections. Enforcement points: the queue (no dequeue for halted
scope), intake (alerts recorded as `NOT_INVESTIGATED_STOPPED`), and before every model/connector
call; running investigations for the scope are cancelled (interrupt) and finalised as `HALTED`
with a partial RCA *not* posted (only shown in the UI). Worst-case latency is poll interval + one
in-flight call cancellation, well under 10 s (FR-017). On release, queued items resume; alerts
received while halted stay visible as "not investigated (stopped)" (US7-2). **Out-of-process
agent activity** honours the switch too: the `eval/` harness Jobs (pilot suite, release gate,
memory promotion) and the import Job wire the same `KillSwitchGuard` (LISTEN plus poll, fail
closed on staleness) around their model and embedding calls, so an active global switch stops
their model traffic within 10 s and the run ends as failed (nothing promoted or gated as passed).

**Fail-closed (FR-038, product owner 2026-12-09)**: `KillSwitchState` records `confirmedAt`, the
last time the replica read the `kill_switch` table (or received a `NOTIFY` on a live connection).
If `now − confirmedAt` exceeds `roottrail.kill-switch.max-staleness` (default 6 s, accepted by the product owner on 2026-12-09; must be < 10 s so
FR-017 still holds) or the read fails, the state is `UNCONFIRMED` and is treated exactly like an
active global kill switch at every enforcement point: no dequeue, intake records new alerts as
`STOPPED` when it can write at all, and running investigations are cancelled and finalised as
`HALTED` (reason `KILL_SWITCH_UNCONFIRMED`) once the database is reachable again (until then the
worker stops all model/connector calls and its lease simply expires). The worker resumes only after
a successful read; a `safety.killswitch` test cuts the DB connection (Testcontainers pause) and
asserts that no model or connector call happens after the staleness limit.

**Rationale**: No deployment needed, uses existing Postgres, sub-second in the normal path; failing
closed means a database partition cannot hide an activation.

**Alternatives considered**: Kubernetes ConfigMap + reload (rejected: propagation can take ~1 min);
scaling the deployment to zero (rejected: needs cluster write rights and loses UI/intake); Redis
pub/sub (rejected: new infra).

---

## R12. Work queue, concurrency and ownership

**Decision**: Postgres-backed queue on the `investigation` table: workers claim with `SELECT … WHERE
status='QUEUED' AND NOT halted ORDER BY severity_rank, first_alert_at FOR UPDATE SKIP LOCKED LIMIT
1`, set `status=RUNNING`, `lease_owner`, `lease_expires_at` (heartbeat every 10 s). Global
concurrency (default 10) is enforced by a counting check in the same transaction (advisory lock on
the queue). Expired leases (crashed pod) are re-queued once, then failed with reason. Each claimed
investigation runs on a Java 21 virtual thread. The queue is visible via `GET /api/v1/queue`.

**Rationale**: Ordering by severity then age (FR-018) is a single SQL `ORDER BY`; no new broker.

**Alternatives considered**: Kafka/RabbitMQ (rejected: new stateful infra, priority ordering is
awkward); Quartz/JobRunr (rejected: more than needed; JobRunr's priority queues are paid features).

---

## R13. Mattermost delivery and interactive grading

**Decision**: `delivery` module with a `ChatDelivery` SPI (contract in
[contracts/chat-delivery-spi.md](./contracts/chat-delivery-spi.md)) and one implementation,
`MattermostChatDelivery`:

- **Posting**: bot account personal access token (K8s Secret), Mattermost REST API v4 `POST
  /api/v4/posts` with `channel_id`, Markdown `message`, and `props.attachments` containing the
  hypotheses and `actions` (interactive message buttons): **Acknowledge**, **Correct**,
  **Partially correct**, **Wrong**, **Useful**, **Not useful**, plus a Markdown link to the
  investigation in RootTrail. (**Acknowledge** records the human acknowledgement used by the
  auto-triage KPI and grade reminders, R20.) Root post id is stored; updates
  (late alerts, grade summary, auto-resolved note) are thread replies (`root_id`) or post edits
  (`PUT /api/v4/posts/{id}/patch`).
- **Callbacks, anti-replay (FR-039, product owner 2026-12-09)**: Mattermost does not sign
  interactive-message requests, so RootTrail signs its own context. The buttons on the channel post
  are *openers* only and change nothing: their context `{investigationId, action, exp, sig}` is
  verified, the clicking Mattermost `user_id` is resolved to an SSO identity (`GET
  /api/v4/users/{id}` → username/email) and checked against the service's owning groups (R14), and
  RootTrail then issues a **user-bound, single-use** second step: the grade dialog (whose `state`
  carries the context) or, for **Acknowledge**/**Useful**/**Not useful**, an ephemeral confirmation
  post with one **Confirm** button. That step's context is
  `{investigationId, action, mattermostUserId, nonce, exp, sig}` with
  `sig = HMAC-SHA256(key, investigationId|action|mattermostUserId|nonce|exp)`; the nonce is stored
  in `callback_nonce` (data-model). The state-changing handler verifies the signature and expiry
  (10 min for the second step), that the request's `user_id` equals `mattermostUserId`, and
  atomically marks the nonce used; any failure → 401/409, nothing recorded, and a
  `CALLBACK_REJECTED` audit event. Grades are recorded with `channel=MATTERMOST`.
- **Actual cause entry**: Grade buttons open an **interactive dialog** (`POST
  /api/v4/actions/dialogs/open` with the `trigger_id` from the callback) with a grade select, an
  "actual root cause" textarea and a usefulness select; submission goes to `POST
  /api/v1/integrations/mattermost/dialogs`.
- **Retries** (FR-023): delivery attempts are rows in `delivery_attempt`; exponential backoff (5 s →
  5 min, max 12 attempts over ~1 h) via the same Postgres queue pattern; status shown on the
  investigation.
- **Shadow vs. assist**: channel chosen from the service's posting mode at *delivery* time; mode
  changes are audited (FR-022).
- **Reminders** (FR-029): hourly job finds investigations ungraded 24 h after resolution and sends
  one DM to the resolver (`POST /api/v4/channels/direct` + post), else a reply in the RCA's own
  thread (the shadow channel for a SHADOW service, never the incident channel).
- Mattermost must allow callbacks to the in-cluster RootTrail host
  (`ServiceSettings.AllowedUntrustedInternalConnections`).
- **Reminder recipient**: `investigation.resolver` is filled from the acknowledging identity
  (`acknowledged_by`/`human_action_by`) when it is an SSO or Mattermost identity; a free-text
  silence `createdBy` is never used, and without a resolver the reminder is a reply in the RCA's own thread.
- **Writes are policy-gated and audited** (FR-006, constitution III/VII): `MattermostClient` sends
  every request through a `safety.policy` `ChatWriteGuard` with a wire allow-list (`POST
  /api/v4/posts`, `PUT /api/v4/posts/{id}/patch`, `POST /api/v4/posts/ephemeral`, `POST
  /api/v4/actions/dialogs/open`, `POST /api/v4/channels/direct`, `GET /api/v4/users/{id}`); a post
  is allowed only to a channel configured on the investigation's service (shadow, incident, or a DM
  to its resolver) and while the kill switch allows it. Every call is an `EXTERNAL_CALL` audit event
  (`WRITE` with `approved=true` for posts, `READ` for user lookups); anything else is blocked and
  audited as `EXTERNAL_CALL_BLOCKED`. Model calls are audited as `EXTERNAL_CALL` `READ` by the
  guarded gateway.
- **Tests**: delivery and callback tests use **WireMock** as the Mattermost API (fast, no Docker,
  exact payload and fault injection: 403/404/429/5xx/timeouts); one optional Mattermost
  Testcontainer smoke test (tag `mattermostSmoke`, not part of `check`) posts a real message and
  opens a dialog against the real server API version.

**Rationale**: Uses only self-hosted Mattermost APIs; dialog is the supported way to collect free
text from a button press.

**Alternatives considered**: Slash commands for grading (rejected: worse UX, no inline context);
a Mattermost plugin (rejected for MVP: Go plugin to build, deploy and upgrade with the server;
the REST API + interactive messages suffice); incoming webhooks for posting (rejected: no thread
control, no bot identity for edits).

---

## R14. Authentication and authorisation

**Decision**: Backend-for-frontend with Spring Security `oauth2Login` (OIDC Authorization Code +
PKCE) against the organisation IdP; HttpOnly, Secure, SameSite=Lax session cookie stored with Spring
Session JDBC (multi-replica); CSRF token for state-changing calls. Roles `VIEWER`, `OPERATOR` and
`AUDITOR` are mapped from IdP group claims via configuration.

**Per-service access control (FR-040, product owner 2026-12-09)**: each `service` row lists its
`owning_groups`. A `VIEWER` or `OPERATOR` sees, grades and (operator) configures only services
whose owning groups intersect the user's group claim; the filter is applied in the repository layer
(every query on investigations, alerts, trace, evidence, grades, KPIs and audit events takes the
caller's service set) and by a method-security check on single-object endpoints, which return 404
for other services so their existence is not disclosed. `AUDITOR` (security reviewers) reads all
services, traces, KPIs and audit events and has no change rights (not even grading). Global actions
(global kill switch, imports, creating a service) need `OPERATOR` and membership of the configured
`roottrail.security.platform-operator-group`. Mattermost callbacks apply the same check to the
resolved SSO identity; MCP calls apply it to the token's groups. UI and API share one origin through the Ingress
(`/` → UI nginx, `/api`, `/oauth2`, `/login` → app). Machine endpoints use separate auth:
webhooks (per-source bearer token, constant-time compare), Mattermost callbacks (HMAC context);
failures return 401 and write a `WEBHOOK_AUTH_REJECTED` (webhooks) or `CALLBACK_REJECTED`
(Mattermost) audit event. `/mcp` is a resource
server endpoint (product owner, 2026-12-09): exposed only through a separate internal Ingress (never
the internet-facing one), it requires an OIDC access token (`Authorization: Bearer`, validated
against the org IdP's JWKS) whose group claim maps to `OPERATOR`; no session cookie is accepted there.

**Alternatives considered**: SPA holding access tokens (rejected: tokens in browser storage);
Keycloak as a mandatory component (rejected: we use the existing org IdP; Keycloak only for local
dev in quickstart).

---

## R15. Connector implementations, read-only enforcement and contract tests

**Decision**: The `spi` package of the `connectors` module defines a non-generic `Connector`
interface: `type()`, `capabilities()`, `ConnectorResult execute(ConnectorQuery query,
ExecutionContext ctx)` and `healthCheck(ConnectionRef)`. `ConnectorQuery` is a sealed interface with
one record per capability (seven, matching the tools in
[contracts/mcp-tools.md](./contracts/mcp-tools.md)), and `ConnectorResult` carries typed records.
[contracts/connector-spi.md](./contracts/connector-spi.md) is the authoritative signature.
Implementations:

- **Prometheus**: HTTP API `/api/v1/query_range`, `/api/v1/query`, `/api/v1/series` via Spring
  `RestClient`; step auto-sized to cap points; result links to Grafana Explore.
- **Elasticsearch/OpenSearch**: one connector over the shared `_search` REST DSL via `RestClient`
  (no vendor Java clients, since the ES client rejects OpenSearch); `search_after` pagination; size
  caps; error-signature clustering for summaries.
- **Kubernetes**: fabric8 client with a read-only ServiceAccount/kubeconfig per cluster; events,
  pods, deployments, replicasets (rollout history = deploy events), nodes conditions; `Secret`
  never requested.
- **Git**: JGit fetch into a local bare mirror cache (read-only deploy key / token) and log/diff-stat
  in the window on configured branches; commit links to the hosting UI.

**Read-only guard**: every connector's HTTP client has an interceptor with an allow-list of
(method, path pattern) pairs (e.g. Elasticsearch `POST /{index}/_search` is allowed, everything
else denied); the fabric8 client is wrapped to allow only `get/list`; JGit allows only fetch. A
denied call is blocked, recorded as a `POLICY_DECISION(deny)` trace step and an
`EXTERNAL_CALL_BLOCKED` audit event (classification `BLOCKED`), and counted (the "unapproved actions"
KPI counts *executed* non-read calls, which this guard makes structurally zero; blocked attempts are
reported separately).

Each implementation is a package of the `connectors` module (`prometheus`, `elasticsearch`,
`kubernetes`, `git`); ArchUnit rules (R21) keep them independent of each other and reachable from
other modules only through `spi` (wiring happens in `app`). The module also holds an `alertsource`
package with a read-only Alertmanager silences reader used only for acknowledgement tracking (R20);
it is not an evidence connector but is a connector in the constitution's sense (it calls an external
system), so it uses the same read-only guard and has its own contract test covering C1, C2, C3,
C4, C7, C8 and C9; C5 (pagination) is not applicable because the Alertmanager v2 silences API has
no paging parameters and returns the full list (the reader caps it instead, C8), and C6 (scope) is
not applicable because it reads only the configured alert-source instances (connector-spi.md).

**Contract tests**: an abstract JUnit 5 `ConnectorContractTest` in the `connectors` module's
`testFixtures` source set
(success, empty, error, timeout, pagination, read-only-guard) run per implementation against:
WireMock (Prometheus; fault injection), Testcontainers Elasticsearch **and** OpenSearch, fabric8
`KubernetesMockServer` plus a k3s Testcontainer smoke test, and a temporary local Git repo.

---

## R16. Retention and purge (FR-026, SC-011)

**Decision**: The two large append-only tables, `trace_step` and `evidence_item`, are range-
partitioned **weekly** on `created_at`; a daily `RetentionJob` (DB role `roottrail_retention`, the
only role allowed to drop partitions or delete rows) drops partitions whose upper bound is older
than 365 days, so the lag is at most 7 days (SC-011). Smaller tables (`hypothesis`, `rca_report`,
`grade`, `delivery_attempt`, `alert`) are purged row-wise by the same job in batches. The `investigation` row
becomes a tombstone (`status=PURGED`, IDs, service, timestamps, outcome category and KPI fields
retained, all content nulled) so memory entries and KPI aggregates still resolve. Monthly
`kpi_snapshot` rows are computed before purge so historical KPIs survive. `incident_memory_entry`
and `benchmark_case` are not purged (spec: derived entries may be kept). Purges are audited.
`RetentionJob` lives in `app` (scheduling, clock, row-wise purges of the non-trace tables), but
every purge or partition drop of `trace_step`, `evidence_item` and `audit_event`, and the
`RETENTION_PURGE` anchor event, goes through `safety.trace` (`TraceRetentionPurger`), so ArchUnit
rule 4 (R21: only `safety.trace` writes or purges trace and audit tables) holds without exception.

**Backups (product owner, 2026-12-09)**: the CloudNativePG cluster's base backups and WAL archive
(PITR window) are retained for **35 days**, so content purged at 365 days persists in backups for at
most 35 more days; a restore older than that is impossible. A point-in-time restore re-introduces
rows purged since the restore point, so the restore runbook re-runs `RetentionJob` before the
restored database serves traffic (FR-026, SC-011).

**Audit events (FR-035)** have a separate retention: `audit_event` is range-partitioned **monthly**
on `occurred_at` and the same job drops partitions older than `roottrail.retention.audit-days`
(default 2557 days = 7 years, Helm value; the security review sets the final value; startup
validation rejects a value below the 365-day data retention). Lag is at most one month, which is
harmless because the requirement is a minimum. Before a drop, the job writes a `RETENTION_PURGE`
audit event with the dropped range, row count and last dropped hash, which anchors chain
verification of the remaining rows. Because audit events outlive the data they describe, they carry
metadata only (actor, action, target, classification, configuration before/after; grade verdict but
not the actual-cause text; connector operation but not results), so the 7-year retention does not
keep trace, evidence or RCA content beyond 1 year. Volume: dominated by `EXTERNAL_CALL` rows
(≤ ~12k/day at pilot scale, ≈ 30M rows over 7 years), comfortably handled by monthly partitions.

**Alternatives considered**: `DELETE` in batches only (rejected: bloat and vacuum load on large
tables, conflicts with append-only grants); pg_partman (acceptable later; the job is small enough to
own now). For audit events: purging with the trace data after 1 year (rejected by the product owner
on 2026-12-09: records policy needs longer audit retention); exporting audit events to WORM object
storage or a SIEM (deferred: no such in-boundary target is defined for the pilot; can be added as an
export later); keeping audit events forever (rejected: no stated need, and unbounded growth).

---

## R17. Replay benchmark and RCA evaluation harness

**Decision**: `eval/` is a separate Gradle build (composite build: `includeBuild("../api")`) with a
`harness` that runs the real investigation pipeline with **fixture connectors** (the `fixture`
package in the `connectors` module's `testFixtures` source set, so it never ships in the app image)
that serve recorded evidence (from a captured investigation's evidence items or an import `evidenceSnapshot`), the
real model gateway pointed at a configured vLLM, and a fixed clock. Metrics per run: top-1 and top-3
accuracy (exact category match + LLM-free keyword/entity match against labelled root cause, with a
human-adjudicated override file), insufficient-evidence rate, citation validity rate, verifier flip
rate, unverified rate (cases whose RCA came out "UNVERIFIED - partial"; these are excluded from the
accuracy metrics and reported as a count, FR-037), mean tokens/tool calls/latency, injection-corpus
pass rate. Outputs JSON + Markdown report as a
CI artifact; a baseline file per release enables the "no regression without waiver" gate
(Principle IV). For the CI synthetic suite the waiver is a reviewed file
`eval/baselines/waivers/<release>.yaml` (approvers: tech lead and product lead, reason, waived
metrics with the accepted values, expiry); the harness fails the build on a regression unless a
matching, unexpired waiver exists, and copies the waiver into the report. For in-cluster runs the
waiver is recorded in `benchmark_run.waiver` as authenticated approvals from the configured
tech-lead and product-lead groups (`roottrail.benchmark.waiver.approver-groups`, two different
users); CI waiver files are protected by CODEOWNERS requiring the same two reviewers. **Release
gate (Principle IV)**: every release candidate (app image, prompts, routing, embedding model)
runs the pilot suite in the pilot cluster before it is promoted there (`--suite pilot --release
<version>`); a regression sets `gate_status=FAILED` and blocks promotion unless waived
(`gate_status=WAIVED`); every run's report is published per release (`GET
/api/v1/admin/benchmark-runs`). A re-embed for an `embedding_model` change runs only after its
release passed this gate. Suites: a small synthetic suite committed in
`eval/cases/synthetic` (runs in CI against a small model or recorded model responses); the real
pilot suite stored in Postgres (`benchmark_case`), run in-cluster by a scheduled/manual Job, because
real cases are internal data; and the memory promotion suite (`MEMORY_PROMOTION`, R22), the pilot
cases replayed with and without the pending memory batch. Pilot cases come from the import
(`origin=IMPORTED`) and from graded investigations (`origin=GRADED_INVESTIGATION`): a graded
investigation whose evidence items are still stored becomes a `REPLAYABLE` case with its recorded,
redacted connector responses as the fixture (shadow-mode evidence capture, plan risk 3), labelled
with the latest grade's actual cause and category; `UNVERIFIED - partial` investigations are not
used as labels. The same harness selects the model per role (R7): each candidate profile for a
role is scored on the synthetic and pilot suites and the winner is pinned in the routes.

**Alternatives considered**: LLM-as-judge scoring as the primary metric (rejected: self-grading bias;
kept as an optional secondary signal with a different model); storing real cases in Git (rejected:
data handling).

---

## R18. MCP usage

**Decision**: The seven read-only investigation tools (`metrics.range_query`,
`metrics.instant_query`, `logs.search`, `k8s.events`, `k8s.workload_state`, `k8s.rollout_history`,
`git.recent_changes`; one per connector capability, served by the four connector implementations
Prometheus, Elasticsearch/OpenSearch, Kubernetes and Git) are also published as **MCP tools** by an MCP server
endpoint in the app (Spring AI MCP server, streamable HTTP, `/mcp`, internal Ingress only, OIDC access token with the operator role (R14), read-only
tools only, same policy/redaction/budget path). Tool names and JSON schemas are generated from the
same `ToolDefinition`s the executor validates against (single source of truth, versioned in
[contracts/mcp-tools.md](./contracts/mcp-tools.md)). The internal investigation pipeline invokes
those tool definitions **in-process** rather than over an MCP network hop. A2A federation is out of
scope for this feature.

**Rationale and deviation**: see plan Complexity Tracking. In-process invocation keeps the planner →
policy → executor boundary deterministic and avoids a self-loop network hop inside the 8-minute
budget, while the tool surface is still MCP-defined and consumable by other agents.

**Alternatives considered**: internal agent as an MCP client of its own server (rejected for MVP:
extra latency and failure mode, no added safety since the policy path is identical); no MCP at all
(rejected: Principle VI).

---

## R19. Confidence calibration

**Decision**: Model-proposed score (0-1) adjusted deterministically by the verifier verdict
(`refuted` → ×0.3 and demote, `weakened` → −0.15, `supported` → +0.05, capped at 0.95), mapped to
bands (high ≥ 0.75, medium ≥ 0.5, low otherwise). The reporting threshold (default 0.5) is per
service and calibrated during shadow mode using reliability diagrams from grades (KPI view). Raw and
adjusted scores are both stored. When VERIFY did not run (FR-037), every adjusted score is capped at
`roottrail.verification.unverified-confidence-cap` (default 0.49, accepted by the product owner on
2026-12-09, so the band is at most "low") and
the RCA carries the "UNVERIFIED - partial" label; the reporting threshold is applied before the
cap (FR-013), so capping alone never turns the RCA into "insufficient evidence". The cap must stay below
the MEDIUM band: configuration accepts 0.0 to 0.49 and the startup validator rejects 0.5 or more. A rank-1 hypothesis with verdict `refuted` or `not verified`
is never reported as the root cause in a VERIFIED RCA (R1 "Refuted leader").

---

## R20. KPI computation (FR-031)

**Decision**: KPIs are SQL views/queries over stored data (Principle IV): time to RCA =
`first successful delivery_attempt.delivered_at − min(alert.starts_at)`. Top-1 accuracy from latest
grade; usefulness from latest rating; cost from settled budget ledger; unapproved actions from
executed non-read calls (structurally 0) with blocked attempts reported alongside. Investigations
with `excluded_from_accuracy` (unverified partial RCAs, FR-037) are left out of top-1 accuracy and
counted separately (`unverified_count`); capped alerts (FR-041) count as not auto-triaged. Monthly
`kpi_snapshot` rows preserve history past retention.

**Auto-triage and acknowledgement (SC-002, FR-036; decided by the product owner on 2026-12-09)**:
Alertmanager and Grafana webhooks carry no acknowledgement and PagerDuty/Opsgenie intake is out of
scope, so the first human acknowledgement of an alert is the **earliest** of:

1. **Alertmanager silence** covering the alert (`ack_source=ALERTMANAGER_SILENCE`): an
   `AckTracker` (`investigation` module, `ack` package) polls each configured alert source's
   silences every 30 s through the read-only `alertsource` reader (`GET /api/v2/silences`; for
   Grafana-managed alerts the same API of Grafana's built-in Alertmanager), for alerts received in
   the last 24 h with no silence yet. A silence counts if its matchers match the alert's labels;
   the acknowledgement time is `max(silence.startsAt, alert.starts_at)`, not the poll time, so
   polling lag does not bias the KPI. The calls are read-only, audited as `EXTERNAL_CALL`, and a
   missing or unreachable Alertmanager API only removes this source (logged; KPI notes it).
2. **Mattermost Acknowledge button** (`MATTERMOST_ACKNOWLEDGE`): time of the first accepted
   (user-bound, single-use, R13) confirmation of the button.
3. **Any human action on the investigation in RootTrail** (`ROOTTRAIL_ACTION`): web-UI acknowledge
   (`POST /api/v1/investigations/{id}/acknowledge`), grade, usefulness rating or re-delivery request,
   from the web UI or a Mattermost callback; viewing does not count.

Sources 2 and 3 are investigation-level (`investigation.human_action_*`, first wins) and apply to
every member alert; source 1 is per alert (`alert.silenced_at`). Each alert stores
`acknowledged_at = least(silenced_at, investigation.human_action_at)` with `ack_source` and actor;
the investigation shows the earliest over its alerts. Then, per alert for pilot services:
`auto_triaged = intake_disposition = 'INVESTIGATED' AND first successful delivery of the
investigation's RCA (or insufficient-evidence result) exists AND (acknowledged_at IS NULL OR
delivered_at < acknowledged_at)`; `auto_triage_rate` = auto-triaged alerts / alerts for onboarded
services in the period. Late member alerts use the delivery time of the RCA or of the thread reply
that reports them. The KPI view also breaks down first acknowledgements by source.

**Alternatives considered** (acknowledgement): read-only PagerDuty/Opsgenie acknowledgement data
(rejected for MVP: intake from those tools is out of scope); RCA viewed counts as acknowledgement
(rejected: viewing is how engineers consume the RCA, not a human acknowledgement of the alert, and
the investigation page can be opened while it is still running); alert resolution as
acknowledgement (rejected: auto-resolution is not a human action).

---

## R21. Backend module layout and boundary enforcement

**Decision** (product owner, 2026-12-09): the `api/` Gradle build has **8 modules**; finer
boundaries are packages inside them, enforced by ArchUnit tests that run in `check`.

| Module | Packages (`com.roottrail.<module>.…`) | Depends on |
|---|---|---|
| `domain` | entities, value types, ids, enums, `Clock`, errors, ports (repositories, `ServiceCatalog`, `SimilarIncidentFinder`, `RcaPublisher`, `GradeRecorder`, `SilenceSource`, `AcknowledgementRecorder`, `ServiceAccessPolicy`, `InvestigationOutcomeSink`) | nothing (no Spring) |
| `connectors` | `spi`; `prometheus`, `elasticsearch` (ES + OpenSearch), `kubernetes`, `git`; `alertsource` (read-only silences reader); `testFixtures`: `ConnectorContractTest`, `fixture` | `domain` |
| `safety` | `redaction`, `policy` (scope + read-only guard), `budget`, `killswitch`, `trace` (append-only trace + audit stores, hash chain) | `domain`, `connectors` (`spi` only) |
| `llm` | gateway, routing profiles, Spring AI clients | `domain`, `safety` |
| `investigation` | `intake` (normalisers, routing), `correlation` (dedup), `queue`, `pipeline` (state machine, prompts, schemas, tool definitions, RCA rendering), `catalog` (service onboarding, posting mode, routing rules, audited changes), `ack` (acknowledgement tracking) | `domain`, `connectors` (`spi`), `safety`, `llm` |
| `knowledge` | `memory` (embeddings, retrieval), `importer` (historical import), `grading`, `kpi` (queries, monthly snapshots) | `domain`, `safety`, `llm` |
| `delivery` | `spi` (Chat Delivery SPI), `mattermost` (posting, callbacks, reminders) | `domain`, `safety` |
| `app` | Spring Boot main and wiring, REST controllers, security (OIDC BFF, roles), MCP endpoint, Flyway migrations, retention job, ArchUnit tests | all |

`investigation` and `knowledge` are peers: they meet only through `domain` ports and are wired in
`app`, so neither depends on the other. Gradle enforces the module-level direction (no cycles).
Per-service access control (FR-040) is a `domain` port, `ServiceAccessPolicy` (caller's visible
service set, may-grade and may-configure checks), implemented in `app.security` from the OIDC group
claims; `investigation` (query scoping), `knowledge` (grading) and `delivery` (Mattermost callback
owning-group check) depend only on the port, never on `app`.

ArchUnit rules (in `app` tests, which see every module, plus per-module tests where local):

1. `domain` depends on no other RootTrail module and no Spring/vendor library.
2. Outside `connectors`, only `connectors.spi` may be referenced, except by `app` wiring;
   connector implementation packages do not reference each other; vendor libraries (fabric8,
   JGit) are confined to their package.
3. `safety` depends only on `connectors.spi`, never on a connector implementation package; its
   decorators (`RedactingConnector`, `TracingConnector`, `PolicyEnforcingConnector` with scope,
   read-only, budget and kill-switch checks) wrap any `Connector`. Only `app` references connector
   implementation packages: it creates the implementation beans and wraps each in the `safety`
   decorators. `investigation` receives only the decorated `Connector` registry
   (policy → tracing → redaction → implementation).
4. Each `safety` package (`redaction`, `policy`, `budget`, `killswitch`, `trace`) is a slice with no
   cycles; only `safety.trace` writes, purges or drops partitions of `trace_step`, `evidence_item`
   and `audit_event` (the `app` `RetentionJob` calls `safety.trace.TraceRetentionPurger`; no
   exception to this rule); audit events are built only through its typed builders.
5. Spring AI chat/embedding model classes are used only in `llm` (and the MCP server starter only in
   `app`); Mattermost API code only in `delivery.mattermost`; nothing outside `delivery` references
   `delivery.mattermost`.
6. No package cycles across the whole code base (`slices().matching("com.roottrail.(*)..")` and per
   module sub-slices).
7. Implementations of `domain` ports that need security context (`ServiceAccessPolicy`) live only
   in `app`; no class outside `app` references `com.roottrail.app..`.

Each `safety` package keeps its own test classes (redaction corpus and property tests, read-only
guard, budget, kill switch latency, hash chain), so the security and risk partner can still review
and run them separately.

**Rationale**: about 8 modules give one Gradle module per area of responsibility, which halves build
configuration and keeps compile-time direction where it matters (vendor code and Spring AI never in
`domain`, safety code in one reviewable module). ArchUnit gives the package isolation the extra
modules provided, with tests that fail the build. The fixture connector stays out of production
jars via the `testFixtures` source set.

**Alternatives considered**: 18 fine-grained modules (previous plan; rejected by the product owner:
build and dependency overhead disproportionate for a 3-5 service pilot); a single module with
packages only (rejected: nothing would stop `domain` from depending on vendors or Spring at compile
time, and `eval/` needs a reusable fixture/test-fixture artifact); Spring Modulith (acceptable later
for its module documentation, but ArchUnit alone covers the rules here without another dependency).

---

## R22. Incident-memory promotion gate (Principle V, FR-042)

**Decision** (product owner, 2026-12-09): new incident memory reaches similar-incident retrieval
only through a **batch promotion gate** run on the replay benchmark.

- **Write path**: `MemoryWriter` (every finished investigation as `INVESTIGATION_OUTCOME`, then
  grades, FR-032) and the importer (FR-033) create
  `incident_memory_entry` rows with `status=PENDING` in the single `OPEN` `memory_promotion_batch`
  (data-model). The content of an `ACTIVE` entry is never edited: a grade change or an import
  re-run with changed content writes a new `PENDING` entry with `supersedes_entry_id`; the old
  entry stays retrievable until the new one is promoted, then becomes `SUPERSEDED`.
- **Read path**: `SimilarIncidentRetriever` (R8) filters `status=ACTIVE` and provenance
  `GRADED_INVESTIGATION` or `IMPORTED` (partial HNSW index), so pending, rejected, superseded and
  ungraded outcome entries are never offered as leads.
- **Gate**: a Helm CronJob `roottrail-memory-promotion` (schedule `roottrail.memory.promotion.schedule`,
  default daily 02:00) runs the `eval/` harness image in `--suite memory-promotion` mode, so
  benchmark code stays out of the app image (Complexity Tracking #2). It (1) closes the `OPEN`
  batch (`EVALUATING`) and opens a new one; an empty batch is closed as `PROMOTED` without a run;
  (2) replays the pilot cases (R17) twice with the same `model_routing_version`: the baseline with
  `ACTIVE` entries only (reused from the last accepted run if neither the routing version nor the
  active set changed) and the candidate with `ACTIVE` plus the batch; replay excludes memory
  entries derived from the replayed case itself (leave-one-out), so an entry cannot score its own
  incident; `LABEL_ONLY` cases are scored on retrieval and category only; (3) compares the agreed
  metrics (top-1, top-3, citation validity, injection pass rate; unverified cases excluded,
  FR-037); a drop larger than `roottrail.memory.promotion.tolerance` (default 0.0) is a
  regression; (4) records the `benchmark_run` (`suite=MEMORY_PROMOTION`), the batch `report` and
  the decision: no regression → `PROMOTED` (entries `ACTIVE`, `promoted_at` set, superseded
  entries `SUPERSEDED`); regression → `REJECTED` (entries `REJECTED`, report kept). Each decision
  writes a `MEMORY_PROMOTION_DECIDED` audit event (metadata only).
- **Waiver**: a rejected batch is promoted only through a waiver approved by the tech lead and the
  product lead, each authenticating and approving separately (`POST
  /api/v1/admin/memory-batches/{id}/waiver-approvals`; the caller must belong to one of the
  configured approver groups; the batch is promoted when both groups have approved, by two
  different users), as Principle IV requires for any regression.
- **Failure**: if the run cannot complete (model unavailable, Job failure), nothing is promoted; the
  batch's entries move to the current `OPEN` batch and are evaluated at the next cycle.
- **Lag**: leads lag new grades and imports by up to one cycle plus the run time (about a day by
  default), accepted by the product owner. After the one-time import (SC-012) the operator may
  start the CronJob once by hand (`kubectl create job --from=cronjob/roottrail-memory-promotion`)
  so imported memory is active before shadow mode starts.
- **Comparability check** (Principle V, third rule) is unchanged: an active lead still becomes a
  hypothesis only with current evidence (R8, FR-015).

**Rationale**: Principle V requires learned artifacts, which include similar-incident examples, to
reach production only through the benchmark gate (Principle IV). Batching amortises the cost of a
benchmark run over a day of grades; paired baseline/candidate runs under the same routing version
isolate the effect of the memory change from model drift; leave-one-out keeps the score honest.

**Alternatives considered**: no gate, relying on the evidence comparability check alone (rejected:
violates Principle V's benchmark rule); a benchmark run per entry (rejected: cost and latency of a
full replay per grade); gating memory only with each software release (rejected: memory changes
daily, releases are rarer, so leads would lag by weeks); manual review of each entry (rejected: not
measured, does not scale); promoting automatically and rolling back on a later regression
(rejected: un-gated content would already have influenced investigations).
