# Phase 0 Research: RootTrail Investigate MVP

**Feature**: `001-investigate-mvp` | **Date**: 2026-12-09 | **Plan**: [plan.md](./plan.md)

Each item records **Decision**, **Rationale** and **Alternatives considered**. Items R1-R6 are the
research questions set for this plan; R7-R21 resolve the remaining technical unknowns from the
Technical Context; R22 records the incident-memory promotion gate (FR-042, product owner
2026-12-09); R23 and R24 record the postmortem attachment (FR-043) and the shadow-to-assist
accuracy gate (FR-044) decided by the product owner on 2026-12-10; R25 records the backend
language switch from Java to Python (product owner, 2026-12-10), after which every technology
choice in R1-R24 was rewritten in place. The later product-owner decisions of 2026-12-10 are
recorded in place: the assist-gate waiver (FR-045) in R24, MCP tool execution in the worker in R18
(the Mattermost callback follow-ups are made by the API itself through a narrow, guarded egress,
R13, plan P18), the auth endpoint renames in R14; R26 records the
sampled content audit as a separate CronJob. Fixed inputs (not re-litigated here): Python 3.13 (uv
workspace), FastAPI + Uvicorn, Pydantic v2, SQLAlchemy 2 (async) + psycopg 3, Alembic, Pydantic AI,
React + Vite + TypeScript + pnpm, PostgreSQL + pgvector, Helm, self-hosted open-weight models behind
an OpenAI-compatible endpoint (vLLM), OIDC SSO with viewer/operator roles, Mattermost.

Configuration keys are written as `roottrail.*` properties throughout; they are pydantic-settings
fields of `roottrail_app.config`, set from Helm values or environment variables with `__` as the
nesting delimiter (e.g. `roottrail.kill-switch.max-staleness` = `ROOTTRAIL__KILL_SWITCH__MAX_STALENESS`).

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
3. **GATHER (deterministic executor)**: every intent is validated by `roottrail_safety.policy` (schema, tool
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
   bounded by the remainder and the deadline; confirmed by the product owner on 2026-12-10,
   FR-013). A hypothesis is reported as the root cause (rank 1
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
with its own prompt implements Principle II's adversarial falsification. Structured outputs (Pydantic
AI typed output validated against Pydantic models, backed by vLLM JSON Schema guided decoding) make
citation validation mechanical. The state machine is our own plain Python code in
`roottrail_investigation.pipeline`, not a framework graph (R25).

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
   bounds (look-back caps) and budget, through `roottrail_safety.policy`. Rejections are recorded as
   `POLICY_DECISION` trace steps. Pydantic AI agents are built with typed structured output only and
   no registered tools, so the framework never executes a tool for any role; query intents come back
   as validated Pydantic objects and only the deterministic executor acts on them.
3. **Role tool sets**: only PLAN/REFINE/VERIFY may emit query intents; HYPOTHESIZE and REPORT have no
   tools and no intent schema.
4. **Output validation**: citations must reference existing evidence IDs; any URL or text in a model
   output that is not derived from a cited evidence item is stripped from the report.

Channel separation (prompt hygiene):

5. **Instruction channel** = the `system` message and phase templates, which are versioned files in
   the repo (`backend/packages/investigation/src/roottrail_investigation/pipeline/prompts/`), hashed, and recorded on each trace step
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

**Decision**: A single redaction pipeline (sub-package `roottrail_safety.redaction`, with its own
test suite) applied at one choke point: a
`RedactingConnector` decorator wrapping every connector, plus explicit calls at the two other
ingress points (alert intake annotations, historical import). Nothing unredacted is persisted, sent to
a model, logged, or put on an OTel span. Pipeline stages, in order:

1. **Structural field rules**: for JSON logs, k8s objects and alert labels, drop or mask values of
   denied keys (`password`, `secret`, `token`, `authorization`, `cookie`, `set-cookie`, `api[-_]?key`,
   `private[-_]?key`, configurable per service). Kubernetes `Secret` objects are never fetched (RBAC
   excludes them); `env` values from pod specs are masked except an allow-list.
2. **Secret detectors**: our own regex catalogue (compiled once, Python `re`) derived from the
   detect-secrets plugins and the gitleaks rule set (cloud keys, JWTs, bearer tokens, PEM blocks,
   connection strings with credentials, basic-auth URLs) plus a Shannon-entropy check for long opaque
   tokens adjacent to key-like words. The catalogue is versioned data in the repo, so each rule has
   corpus tests; using detect-secrets as a library is optional and not required.
3. **PII detectors**: our own regex and checksum detectors for e-mail, phone numbers, payment card
   numbers (Luhn-validated), IBAN and national ID patterns configured per locale (checksums via
   `python-stdnum`), IPv4/IPv6 (stdlib `ipaddress`; configurable: default *pseudonymise*, because IPs
   are often diagnostic).
4. **Consistent pseudonymisation**: replacements are typed, keyed-HMAC tokens (stdlib `hmac` +
   `hashlib`, HMAC-SHA256), e.g.
   `<EMAIL:7f3a1c>`, `<SECRET:jwt>`, so the same value maps to the same token within an investigation
   (correlation still works) but cannot be reversed without the HMAC key (held in a K8s Secret,
   rotated; never stored with data).
5. **Fail closed**: if the redactor throws or times out on an item, the item is replaced by a
   placeholder evidence record ("redaction failed; content withheld") and a trace step is written.

The RCA links back to the original source (Grafana/Kibana/OpenSearch Dashboards/Git URL) so authorised
users can see raw data in the source system, under that system's own access control (spec edge case).
Redaction counts per type are recorded per evidence item (no values).

Tests: a labelled corpus of secrets/PII in many formats (pytest), Hypothesis property-based tests
for idempotence and "no detector match after redaction", and an end-to-end testcontainers-python test asserting
no seeded canary secret appears in any DB column, trace step, log line or captured model request.

**Rationale**: One choke point is easy to audit and test; deterministic detectors are fast enough
for the 8-minute budget and fully in-boundary. Pseudonymisation preserves diagnostic value. Owning
the catalogue (instead of wrapping a scanner built for source repositories) keeps the pipeline small,
dependency-light and tuned for logs and k8s objects; `python-stdnum` gives tested checksums without
writing them ourselves.

**Alternatives considered**:
- *Microsoft Presidio (NER-based), in-process or as a sidecar*: not used by default: its spaCy
  models add hundreds of MB to the image and latency per item, for modest benefit on machine logs;
  the `Redactor` protocol allows adding it (or another self-hosted NER stage) later, optionally, for
  free-text postmortems.
- *detect-secrets or gitleaks as the whole secret stage*: rejected as the primary engine; both are
  built for scanning repositories (gitleaks is a Go binary we would shell out to), while we need
  in-process redaction of strings with typed replacements. Their rules are the source of our catalogue.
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
  `__*`). A payload fingerprint is used only if it matches `^[0-9a-f]{1,64}$` (security review
  L1: it is untrusted input to the dedup key and is stored); anything else is replaced by the
  computed fallback in both normalisers. A re-fire with the same `alert_key` while its investigation is queued, running or
  reporting, or ended less than the correlation window ago (data-model `Alert.alert_key` canonical
  rule), updates the existing `alert` row (`last_seen_at`, `notification_count`, status)
  and attaches nothing new (FR-004, US5-1).
- **Correlation (grouping)**: per service, an alert joins the service's *open group* if one exists
  whose `group_opened_at` is within the window (default 10 min, per-service configurable) and whose
  investigation is `QUEUED` or `RUNNING`. Otherwise a new group/investigation is created. Grouping
  runs inside one transaction holding `pg_advisory_xact_lock(hash(service_id))`, so concurrent
  webhook deliveries cannot create duplicate groups. Intake, dedup and correlation run in
  `roottrail-api` within this intake transaction, which also enqueues the investigation;
  everything from the queue onward runs in `roottrail-worker` (R12).
- **Late arrivals**: an alert that matches a group whose investigation already `COMPLETED` within the
  window is attached as a *late member* (shown on the investigation and in a follow-up Mattermost
  thread reply) without re-running, unless its severity is higher than the group's, which opens a
  new investigation linked as `follow_up_of`.
- **Resolution**: `status=resolved` notifications update the alert; if the whole group resolves
  while running, the RCA notes "auto-resolved" (edge case).
- **Severity rank** for queueing: normalised `critical=1, high/error=2, warning=3, info=4, unknown=5`.
- **Intake hardening (FR-041, product owner 2026-12-09)**: alert sources are declared in Helm values
  (`roottrail.alert-sources.<name>`: type, token Secret, `allowed-cidrs`, `rate-limit`). Before
  parsing, a FastAPI dependency on the intake router checks (1) the caller address (from the trusted Ingress
  `X-Forwarded-For` hop) is in the source's `allowed-cidrs` → else 403; (2) the bearer token
  (constant-time compare, `hmac.compare_digest`) → else 401; (3) a per-source token bucket (default 10 requests/s, burst
  50; in-memory per replica, so the effective limit is × replicas; accepted for the pilot by the
  product owner on 2026-12-09, with a move to a shared Postgres-backed limit before scale-out
  tracked as follow-up FU-1 in plan.md) → else 429 with `Retry-After`.
  Failures of (1) and (2) write a `WEBHOOK_AUTH_REJECTED` audit event (distinct from the Mattermost
  `CALLBACK_REJECTED`), de-duplicated to one per source
  address and reason per minute so a flood cannot grow the audit table; 429s are only counted in
  metrics. The NetworkPolicy additionally limits ingress to `roottrail-api` to the Ingress controller.
- **Interim per-source flood guard (security review M3, lead decision 2026-12-10; until the
  per-service cap T111 and the source rate limit/allow-list T118 land)**: under a per-source
  advisory lock in the intake transaction, the investigations opened by the source's alerts
  (`PRIMARY` members) in the last rolling hour are counted; a new alert that would open one beyond
  `roottrail.alert-sources.<name>.max_new_investigations_per_hour` (default 30; 100 in the `local`
  and `test` profiles) is recorded with `intake_disposition=RATE_LIMITED`, its service and no
  investigation, and one `ALERT_SOURCE_RATE_LIMITED` audit event per notification records the
  count. Optional `roottrail.alert-sources.<name>.services` (service keys; empty = all, the local
  default) limits which services the source's alerts may be routed to; **pilot deployments should
  set it** so a leaked webhook token cannot start investigations of unrelated services.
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

**Decision**: A per-investigation `BudgetLedger` (`roottrail_safety.budget`) that is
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
- **Tool calls**: counter checked and incremented before each connector call (single-owner ledger
  on one event loop, guarded by an `asyncio.Lock` where parallel GATHER calls share it); refused when
  exhausted.
- **Wall clock**: each investigation runs as an asyncio task in `roottrail-worker` with a
  `deadline`; every outbound call (model or connector) gets `timeout = min(perCallTimeout, deadline -
  now - reserve)` (httpx timeouts); the phase work runs inside `asyncio.timeout()` scopes and a
  `TaskGroup`, so at the deadline the task and its in-flight HTTP calls are cancelled
  (`CancelledError`), and the report reserve then runs outside the cancelled scope.
- **Accounting**: every reservation/settlement is written as part of the trace step (tokens in/out,
  model, latency, cost estimate = tokens x configured per-model unit cost, GPU-seconds where vLLM
  reports them). Budget exhaustion is a trace step and an RCA `limitation` naming the limit (FR-016).
- The ledger is in memory (single-owner: the worker running the investigation) and checkpointed to
  the `investigation` row at each step, so `roottrail-api` can show live usage in the UI.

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

Processing: the operator uploads the bundle to `roottrail-api` (`POST /api/v1/admin/imports`,
operator only), which stores it and queues an `ImportRun`; `roottrail-worker` processes it
asynchronously (no separate Kubernetes Job):

1. Validate manifest + every line against the schema (`jsonschema`, then parsed into Pydantic v2
   models); `dryRun=true` returns the report without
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

**Decision**: A thin `roottrail_llm` package exposing `ModelGateway.chat(role: TaskRole, prompt:
Prompt, output_type: type[T]) -> T` (`T` a Pydantic model) and `EmbeddingGateway.embed(...)`
(`roottrail_llm.gateway`). Roles (`planner`, `analyst`, `verifier`, `summarizer`, `embedding`) map in
configuration (`roottrail_llm.profiles`) to named **model profiles**:

```yaml
roottrail.models:
  profiles:
    large-reasoner: { base-url: http://vllm-large:8000/v1, model: <open-weight-large>, temperature: 0.1, max-tokens: 4096 }
    small-fast:     { base-url: http://vllm-small:8000/v1, model: <open-weight-small>, temperature: 0.0 }
    embedder:       { base-url: http://vllm-embed:8000/v1, model: <open-weight-embedding>, dimensions: 1024 }
  routes: { planner: small-fast, analyst: large-reasoner, verifier: large-reasoner, summarizer: small-fast, embedding: embedder }
  per-service-overrides: {}   # optional, e.g. verifier on a different model family for diversity
```

Each chat profile builds a Pydantic AI agent on its OpenAI-compatible model (structured output only,
no tools) and the embedding profile an `openai` `AsyncOpenAI` client (`roottrail_llm.providers`, the
only place `pydantic_ai` and `openai` are imported, R21), pointed at the platform
team's shared in-boundary vLLM service (product owner, 2026-12-09: the platform team owns and runs
vLLM and its GPU capacity; RootTrail is a client and its Helm chart ships no vLLM). Each profile
carries the platform-issued API key and the per-role quota agreed with the platform team (the
`base-url` hosts above are placeholders for the platform service names). No external URLs: the config
validator rejects hosts outside the allowed in-cluster/private CIDRs and an egress NetworkPolicy
blocks the internet. Structured output
uses `response_format: json_schema` (vLLM JSON Schema guided decoding) with the schema generated from
the Pydantic output model, and the response is validated by that model (a validation failure is a
trace step and a bounded retry). The gateway wraps calls with budget (R5), kill-switch check (R11),
redaction assertion, trace recording and OpenTelemetry spans/metrics. Routing config is versioned with the release so benchmark runs (R17) pin it. Concrete
model choice is a pilot-foundation activity measured on the benchmark, not a code decision: the
`<open-weight-*>` names above are deliberate placeholders until the per-role model-selection
evaluation (tasks.md) pins them from the benchmark results.

**Rationale**: Satisfies "callers MUST NOT bind to a specific model or serving engine": callers name
a role, not a model. Pydantic AI's OpenAI-compatible model and the `openai` client cover vLLM and
any other OpenAI-compatible self-hosted server (TGI, SGLang, llama.cpp server) without code changes;
Pydantic AI gives typed, validated outputs without taking over control flow.

**Alternatives considered**:
- *LiteLLM proxy in front of vLLM*: rejected for MVP (extra service to run; routing per *task* is
  still needed in our code). Compatible later because it is OpenAI-compatible.
- *Vendor-specific SDKs or the Ollama client*: rejected; ties to an engine.
- *Raw `openai` client for chat with hand-written validation*: workable, but Pydantic AI already
  gives schema generation, validation and retry on invalid output; kept for embeddings only.

---

## R8. Embeddings, similar-incident retrieval and the comparability check

**Decision**: Self-hosted embedding model served by vLLM's `/v1/embeddings` (dimension fixed by
configuration, default 1024). `incident_memory_entry.embedding vector(1024)` with an HNSW index
(`vector_cosine_ops`; mapped with pgvector-python's SQLAlchemy type); each row stores `embedding_model` so a model change triggers a re-embed job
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

**Decision**: **Alembic**, versioned migrations written as explicit SQL (`op.execute(...)` with
hand-written DDL; no autogenerate in CI, autogenerate only as a local drafting aid that a reviewer
checks). All migrations live in `backend/packages/app/migrations` (`env.py` + `versions/`, packaged
into the `roottrail-app` wheel as `roottrail_app/migrations`; `script_location` set in the root
`pyproject.toml` `[tool.alembic]`), one linear revision chain (CI fails on multiple heads); other
packages own no migrations. Migrations run **only** in the Helm `post-install,pre-upgrade` hook Job
`roottrail-migrate` (`roottrail-worker job migrate`, i.e. `alembic upgrade head`), never at process
start: at start-up `roottrail-api` and `roottrail-worker` only check that `alembic current` equals
the head revision shipped in their image and refuse to start otherwise. The Job connects with a dedicated migration DB role
(`roottrail_migrator`, owns the schema, has DDL rights); the app runtime role (`roottrail_app`) has
DML rights only (no DDL; no `UPDATE`/`DELETE` on the append-only trace and audit tables). Both roles
(and `roottrail_retention`, R16; `roottrail_gate`, R17; `roottrail_auditor`, R26) are declared as
CloudNativePG managed roles on the in-cluster Postgres cluster (plan.md, platform decisions); the
migrations grant the runtime privileges on the objects they create (`roottrail_auditor` gets
`SELECT` only on the content tables the audit samples, R26). No RootTrail role is a superuser, so the
`vector` extension is created by the CNPG cluster bootstrap (`postInitApplicationSQL` on the
`roottrail` database and `postInitTemplateSQL` on `template1`, which the release-gate scratch
databases inherit); revision 0001 keeps `CREATE EXTENSION IF NOT EXISTS vector` only as a no-op
check (locally the compose init script creates the extension). `env.py` builds the engine from the
URL in the Alembic config and imports only Alembic and SQLAlchemy, never `roottrail_app` modules, so
the release-gate harness (R17) can run the packaged revisions without importing application code.

**Rationale**: Alembic is the standard migration tool for SQLAlchemy, runs in the same Python
image and toolchain as the app (no second runtime), and lets each revision carry plain SQL for the
PostgreSQL-specific DDL we depend on (`CREATE EXTENSION vector`, HNSW indexes, declarative
partitioning, triggers, `REVOKE`, roles). The linear revision chain is easy for reviewers to read,
and testcontainers-python tests run the same `alembic upgrade head` against a real Postgres.

**Alternatives considered**: *Flyway via a JVM sidecar or separate migration image*: rejected; it
would bring a JVM back into the build and image set only for migrations, and Alembic covers the
same plain-SQL versioning. *yoyo-migrations*: rejected; smaller community, no SQLAlchemy
integration, weaker tooling for heads/branches and current-revision checks. *Raw SQL scripts with
a hand-rolled runner*: rejected; we would re-implement version tracking, locking and the
`current == head` check. *Liquibase*: rejected; changelogs abstract away the Postgres-specific
features we need. *`metadata.create_all()` at start-up*: rejected; not versioned (violates the
constitution) and needs DDL rights at runtime.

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
   - Trace and audit stores, the hash chain and the typed audit-event builders live in
     `roottrail_safety.trace`; no other package writes these tables (import-linter, R21).
2. **Telemetry (operational)**: OpenTelemetry Python SDK with the FastAPI, SQLAlchemy and httpx
   instrumentations and the OTLP exporter to an in-cluster OTel Collector; metrics through OTel (with
   the OTel Prometheus exporter for scraping). One span per investigation (root), child spans per
   phase, model call (`gen_ai.*` attributes set by `roottrail_llm.gateway`) and connector call. Span
   attributes carry IDs, model, token counts and durations only, never prompt/evidence content
   (redaction rule); outbound HTTP instrumentation records no request or response bodies. Logs are
   structlog JSON with a redaction processor as the last step before output, carrying the same IDs
   and timings only. `investigation.otel_trace_id` links the two.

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
roottrail_kill_switch`. Every `roottrail-api` and `roottrail-worker` replica `LISTEN`s on a
dedicated psycopg 3 async connection (`connection.notifies()`) and updates an in-memory
`KillSwitchState` (`roottrail_safety.killswitch`); a 2 s polling fallback covers dropped
connections. Enforcement points: the queue in `roottrail-worker` (no dequeue for halted scope),
intake in `roottrail-api` (alerts recorded as `NOT_INVESTIGATED_STOPPED`), and before every
model/connector call; running investigations for the scope are cancelled (`task.cancel()` on their
asyncio task, which cancels in-flight httpx calls) and finalised as `HALTED`
with a partial RCA *not* posted (only shown in the UI). Worst-case latency is poll interval + one
in-flight call cancellation, well under 10 s (FR-017). On release, queued items resume; alerts
received while halted stay visible as "not investigated (stopped)" (US7-2). **Out-of-process
agent activity** honours the switch too: the `roottrail-eval` harness Jobs (pilot suite, release
gate, memory promotion) wire the same `KillSwitchGuard` (LISTEN plus poll, fail closed on
staleness) around their model and embedding calls, so an active global switch stops their model
traffic within 10 s and the run ends as failed (nothing promoted or gated as passed). Historical
import runs inside `roottrail-worker` and is covered by the worker's own enforcement points.

**Fail-closed (FR-038, product owner 2026-12-09)**: `KillSwitchState` records `confirmedAt`, the
last time the replica read the `kill_switch` table (or received a `NOTIFY` on a live connection).
If `now − confirmedAt` exceeds `roottrail.kill-switch.max-staleness` (default 6 s, accepted by the product owner on 2026-12-09; must be < 10 s so
FR-017 still holds) or the read fails, the state is `UNCONFIRMED` and is treated exactly like an
active global kill switch at every enforcement point: no dequeue, intake records new alerts as
`STOPPED` when it can write at all (checked on arrival, user decision 2026-12-11: the intake
snapshots the replica's state when the request arrives, so an alert that arrived `UNCONFIRMED`
stays `STOPPED` even if the database recovers before the write), and running investigations are cancelled and finalised as
`HALTED` (reason `KILL_SWITCH_UNCONFIRMED`) once the database is reachable again (until then the
worker stops all model/connector calls and its lease simply expires). The worker resumes only after
a successful read; a `roottrail_safety.killswitch` test cuts the DB connection (testcontainers-python pause) and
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
the queue). Expired leases (crashed pod) are re-queued once, then failed with reason. Only the
separate `roottrail-worker` process claims and runs investigations (`roottrail_investigation.queue`
driven by `roottrail_app.worker`); `roottrail-api` runs intake, dedup and correlation and enqueues in the intake transaction (R4), but never runs an investigation. Each claimed
investigation runs as its own asyncio task on the worker's event loop (SQLAlchemy 2 async +
psycopg 3); the lease heartbeat is a sibling task. New work wakes the worker via `NOTIFY` with a
short poll as fallback. The queue is visible via `GET /api/v1/queue`. A second, short-lived queue,
`worker_call`, uses the same pattern for work the API hands to the worker because it needs
credentials the API does not hold (`/mcp` tool calls, R18; chat callbacks do not use it, R13); it
has its own slots per worker replica and its own `NOTIFY` channels.

**Rationale**: Ordering by severity then age (FR-018) is a single SQL `ORDER BY`; no new broker.
The work is I/O-bound (model and connector HTTP calls), so one event loop per worker pod carries the
default concurrency of 10; worker pods scale independently of the API (R25).

**Alternatives considered**: Kafka/RabbitMQ (rejected: new stateful infra, priority ordering is
awkward); Celery/RQ/Dramatiq (rejected: need a broker such as Redis or RabbitMQ, weak priority
ordering, and their task model fights the lease, deadline and kill-switch semantics);
procrastinate (Postgres-based task queue; acceptable but more than needed and its own schema).

---

## R13. Mattermost delivery and interactive grading

**Decision**: `roottrail_delivery` package with a `ChatDelivery` SPI (`roottrail_delivery.spi`,
contract in [contracts/chat-delivery-spi.md](./contracts/chat-delivery-spi.md)) and one
implementation, `MattermostChatDelivery` (`roottrail_delivery.mattermost`, over httpx async):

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
  are *openers* only and change nothing: their context `{investigationId, action, exp, sig}`
  (`sig` = unpadded base64url `HMAC-SHA256(key, "roottrail-opener-v1|" +
  investigationId|action|exp)`; security review L3: the domain separator keeps an opener signature
  from ever verifying as any other message signed with the callback key, so T113's verifier must
  prefix the same `roottrail-opener-v1|` when checking openers and use its own separator, e.g.
  `roottrail-callback-v1|`, for the second step below) is
  verified, the clicking Mattermost `user_id` is resolved to an SSO identity (`GET
  /api/v4/users/{id}` → username/email) and checked against the service's owning groups (R14), and
  RootTrail then issues a **user-bound, single-use** second step: the grade dialog (whose `state`
  carries the context) or, for **Acknowledge**/**Useful**/**Not useful**, an ephemeral confirmation
  post with one **Confirm** button. That step's context is
  `{investigationId, action, mattermostUserId, nonce, exp, sig}` with
  `sig = HMAC-SHA256(key, "roottrail-callback-v1|" + investigationId|action|mattermostUserId|nonce|exp)`; the nonce is stored
  in `callback_nonce` (data-model). The state-changing handler verifies the signature and expiry
  (10 min for the second step), that the request's `user_id` equals `mattermostUserId`, and
  atomically marks the nonce used; any failure → 401/409, nothing recorded, and a
  `CALLBACK_REJECTED` audit event. Grades are recorded with `channel=MATTERMOST`.
  **Decision 2026-12-11 (product owner, callback identity)**: the mapping stays as built: the
  clicking Mattermost user is matched to an unexpired `ACTIVE` RootTrail `web_session` (by
  `auth_data`, then username, then email) and that session's groups (the group claim captured at
  login) decide access. A user without such a session gets an ephemeral reply asking them to sign
  in to RootTrail once, and nothing is recorded. Hardened within that decision (security review
  M3, L2): `auth_data` is matched only when the user's Mattermost `auth_service` equals
  `roottrail.mattermost.identity.auth-service` (default `openid`), the username/email fallback is
  opt-in (`roottrail.mattermost.identity.allow-username-email-fallback`, default false, set only
  for the local profile, whose Mattermost has no SSO; refused in pilot), and every opener press
  gets the same outcome-independent answer, so the sign-in hint no longer reveals who has a
  session.
- **Callback key rotation (security review L9)**: during a rotation `roottrail-api` also accepts
  contexts signed with the previous key (`previous-key` of the callback-HMAC Secret). The previous
  key must be removed within 30 days of the rotation (opener contexts live 30 days);
  `roottrail.mattermost.callback-hmac-previous-key-not-after` (optional) makes the signer reject
  the previous key after that instant even if the Secret still holds it.
- **Actual cause entry**: Grade buttons open an **interactive dialog** (`POST
  /api/v4/actions/dialogs/open` with the `trigger_id` from the callback) with a grade select, an
  "actual root cause" textarea and a usefulness select; submission goes to `POST
  /api/v1/integrations/mattermost/dialogs`.
- **Retries** (FR-023): delivery attempts are rows in `delivery_attempt`; exponential backoff (5 s →
  5 min, max 12 attempts over ~1 h) via the same Postgres queue pattern in `roottrail-worker`; status shown on the
  investigation.
- **Shadow vs. assist**: channel chosen from the service's posting mode at *delivery* time; mode
  changes are audited (FR-022).
- **Reminders** (FR-029): an hourly `roottrail-worker` task finds investigations ungraded 24 h after resolution and sends
  one DM to the resolver (`POST /api/v4/channels/direct` + post), else a reply in the RCA's own
  thread (the shadow channel for a SHADOW service, never the incident channel).
- Mattermost must allow callbacks to the in-cluster RootTrail host
  (`ServiceSettings.AllowedUntrustedInternalConnections`).
- **Which process calls Mattermost** (product owner, 2026-12-10, plan P15 and P18): `roottrail-worker`
  makes every Mattermost call of delivery, retries and reminders. Callbacks arrive at
  `roottrail-api`, which verifies the signed context and nonce itself and then makes the three
  Mattermost calls a callback needs **directly** (P18, closes plan risk 16): user lookup `GET
  /api/v4/users/{id}` (SSO mapping), dialog open `POST /api/v4/actions/dialogs/open` with the
  callback's short-lived `trigger_id`, and the ephemeral **Confirm** `POST /api/v4/posts/ephemeral`.
  The API therefore mounts the bot token too, but uses it only through `MattermostCallbackClient`,
  whose `ChatWriteGuard` runs with the narrow `CALLBACK_ONLY` allow-list (exactly those three
  method + path pairs; any other request is blocked in code before it is sent and audited as
  `EXTERNAL_CALL_BLOCKED`), and its NetworkPolicy adds an egress rule to Mattermost only. Callbacks
  do not use the `worker_call` queue, so a busy or unavailable worker never delays a button; the
  API still holds no connector, model or Kubernetes credentials. The calls are audited as
  `EXTERNAL_CALL` like all other Mattermost calls (the ephemeral post as `WRITE` with
  `approved=true`, the lookup as `READ`) and respect the kill switch.
- **Reminder recipient**: `investigation.resolver` is filled from the acknowledging identity
  (`acknowledged_by`/`human_action_by`) when it is an SSO or Mattermost identity; a free-text
  silence `createdBy` is never used, and without a resolver the reminder is a reply in the RCA's own thread.
- **Writes are policy-gated and audited** (FR-006, constitution III/VII): `MattermostClient` sends
  every request through a `roottrail_safety.policy` `ChatWriteGuard` with a wire allow-list (`POST
  /api/v4/posts`, `PUT /api/v4/posts/{id}/patch`, `POST /api/v4/posts/ephemeral`, `POST
  /api/v4/actions/dialogs/open`, `POST /api/v4/channels/direct`, `GET /api/v4/users/{id}`); a post
  is allowed only to a channel configured on the investigation's service (shadow, incident, or a DM
  to its resolver) and while the kill switch allows it. Every call is an `EXTERNAL_CALL` audit event
  (`WRITE` with `approved=true` for posts, `READ` for user lookups); anything else is blocked and
  audited as `EXTERNAL_CALL_BLOCKED`. Model calls are audited as `EXTERNAL_CALL` `READ` by the
  guarded gateway.
- **Tests**: delivery and callback tests use **respx** (httpx mocking) for unit tests and
  **pytest-httpserver** as a real local Mattermost API stub (fast, no Docker, exact payload and
  fault injection: 403/404/429/5xx/timeouts); one optional Mattermost testcontainers-python smoke
  test (`mattermost/mattermost-team-edition:10.5.1`, marker `mattermost_smoke`, not part of CI
  `check`) posts a real message and opens a dialog against the real server API version.
- **One renderer for the chat post** (2026-12-10, T094): the Mattermost post is rendered only by
  `roottrail_delivery` (`message_layout`) from a channel-agnostic `RcaMessage`. The worker's
  `RcaMessageSource` (`roottrail_app.persistence.delivery_store.SqlRcaMessageSource`) builds that
  message from the stored `rca_report.rendered_json` of the version being delivered: alerts, the
  top three non-refuted hypotheses by rank (score = calibrated confidence, evidence labels = their
  `SUPPORTS` citations), the cited evidence items' kind, tool and source link, manual next steps,
  limitations, verification status and the investigation URL. The pipeline's `rca_renderer` keeps
  producing `rendered_markdown` / `rendered_json` for storage and the web UI only; its markdown is
  never posted. So a re-delivery, an amendment and the first post render identically from stored
  data, and the chat layout can change without touching the pipeline.

**Rationale**: Uses only self-hosted Mattermost APIs; dialog is the supported way to collect free
text from a button press.

**Alternatives considered**: Slash commands for grading (rejected: worse UX, no inline context);
a Mattermost plugin (rejected for MVP: Go plugin to build, deploy and upgrade with the server;
the REST API + interactive messages suffice); incoming webhooks for posting (rejected: no thread
control, no bot identity for edits).

---

## R14. Authentication and authorisation

**Decision**: Backend-for-frontend in `roottrail_app.security`: Authlib OIDC client (Authorization
Code + PKCE) against the organisation IdP; tokens stay on the server in a session row in a Postgres
table (shared by all `roottrail-api` replicas), the browser holds only an opaque session id in an
HttpOnly, Secure, SameSite=Lax cookie; state-changing calls need a CSRF token in the `X-CSRF-Token`
header (double submit, checked by a FastAPI dependency). Roles `VIEWER`, `OPERATOR` and `AUDITOR`
are mapped from IdP group claims via configuration.

**Per-service access control (FR-040, product owner 2026-12-09)**: each `service` row lists its
`owning_groups`. A `VIEWER` or `OPERATOR` sees, grades and (operator) configures only services
whose owning groups intersect the user's group claim; the filter is applied in the repository layer
(every query on investigations, alerts, trace, evidence, grades, KPIs and audit events takes the
caller's service set) and by an authorisation dependency on single-object endpoints, which return 404
for other services so their existence is not disclosed. `AUDITOR` (security reviewers) reads all
services, traces, KPIs and audit events and has no change rights (not even grading). Global actions
(global kill switch, imports, creating a service) need `OPERATOR` and membership of the configured
`roottrail.security.platform-operator-group`.

**Interim restricted service fields (lead decision 2026-12-10, security review H1; in force until
T108 group scoping, and kept afterwards unless the product owner decides otherwise)**: until the
owning-group filter exists every `OPERATOR` may configure every service, so the fields that decide
which alerts a service claims, which data it may read and where its posts go are reserved to the
platform-operator group on both `POST` and `PUT /api/v1/services`: routing rules, data sources
(`connectionRef`, `scope`: namespace, index patterns, repository, selectors; `linkTemplate`) and
`shadowChannel`/`incidentChannel`, and `owningGroups` (they grant access; lead decision
2026-12-10). Another `OPERATOR` may change the other fields only; a request
that sets or changes a restricted field (data sources, routing rules and owning groups compared in any order) is
refused with 403, problem type `restricted-change` and a `fields` extension, and nothing is stored
(`ServiceCatalogService.restricted_changes`, `RestrictedChangeError`). Routing priorities are
bounded to 0-10000 (first match by ascending priority wins); priorities below 100 win over every
team's rules and are reserved for the platform group (only it may change rules at all for now).
A rule whose matchers all match everything (every matcher a `!=`/`!~`, a `=` with an empty value,
or a `=~` whose expression matches a set of arbitrary probe values such as `.*` or `.+`) is
rejected as a 422 for everybody. The `roottrail-worker job onboard` runs with the deployer's
(platform) authority.

**Decision 2026-12-11 (product owner, T108)**: with group scoping in place, an `OPERATOR` of an
owning group may change the `shadowChannel` and `incidentChannel` of their own service; routing
rules, data sources and owning groups stay with the platform-operator group (403
`restricted-change`). `roottrail.security.owner-changeable-service-fields` defaults to
`["shadowChannel","incidentChannel"]` and accepts only those two values (any other value is
refused when the settings are parsed); an empty list restores the interim rule for the channels.
Platform operators (OPERATOR + platform-operator group) keep reading every service and configuring
any service, restricted fields included.

**Decision 2026-12-12 (product owner)**: the budget (every field) and the hourly investigation cap
(`maxInvestigationsPerHour`) are restricted fields too, changed only by platform operators (403
`restricted-change` for an owner); `owner-changeable-service-fields` cannot name them.

Mattermost callbacks apply the same check to the
resolved SSO identity; MCP calls apply it to the token's groups. BFF endpoints (product owner,
2026-12-10, plan P17; no Spring-era defaults): `GET /auth/login` starts the Authorization Code +
PKCE flow (optional `returnTo`, same-origin paths only), `GET /auth/callback` is the registered OIDC
redirect URI (validates `state`, PKCE verifier and nonce, creates the session, rotates the session
id), and `POST /auth/logout` (CSRF-protected) deletes the server-side session and redirects to the
IdP end-session endpoint; the session cookie is `__Host-roottrail_session` (opaque id; HttpOnly,
Secure, SameSite=Lax, `Path=/`, no `Domain`) and the readable CSRF cookie `__Host-roottrail_csrf`
(SameSite=Strict); the local and test profiles (http on localhost) use the same names without the
`__Host-` prefix. A started login is bound to the browser by its own `__Host-roottrail_login`
cookie, so `GET /auth/login` never deletes or replaces an existing session (a cross-site link to it
cannot sign anybody out); the previous session is deleted only when the new login completes.
Groups are read from the ID token at login only, so a group change takes effect at the next login
(at most the 8 h absolute session timeout later). UI and API share one origin through the Ingress (`/` → UI nginx, `/api`,
`/auth` → `roottrail-api`). Machine endpoints use separate auth:
webhooks (per-source bearer token, constant-time compare), Mattermost callbacks (HMAC context);
failures return 401 and write a `WEBHOOK_AUTH_REJECTED` (webhooks) or `CALLBACK_REJECTED`
(Mattermost) audit event. `/mcp` is a resource
server endpoint (product owner, 2026-12-09): exposed only through a separate internal Ingress (never
the internet-facing one), it requires an OIDC access token (`Authorization: Bearer`, validated
against the org IdP's JWKS with Authlib's JOSE support) whose group claim maps to `OPERATOR`; no
session cookie is accepted there. Token validation needs only the IdP's JWKS, so `roottrail-api`
stays within its egress allow-list (Postgres, IdP, OTel Collector; R18).

**Alternatives considered**: keeping the Spring Security default names (`SESSION`,
`/oauth2/authorization/oidc`, `/login/oauth2/code/oidc`) after the switch to Python (rejected by the
product owner on 2026-12-10: they leak the former framework into the contract and are not what
Authlib provides); SPA holding access tokens (rejected: tokens in browser storage);
signed client-side session cookies (Starlette `SessionMiddleware`) (rejected: tokens would travel
in the cookie and sessions could not be revoked server-side); fastapi-users or a full auth
framework (rejected: built around local user accounts, not an external IdP BFF);
Keycloak as a mandatory component (rejected: we use the existing org IdP; Keycloak only for local
dev in quickstart).

### R14a. Runtime settings and Secret files (Helm contract, 2026-12-10)

The Helm chart (`deploy/charts/roottrail`) and the pydantic-settings models agree on these names.
Plain settings are environment variables (`ROOTTRAIL__<GROUP>__<KEY>`); credentials other than the
database URLs are **files**, mounted read-only from Kubernetes Secrets at
`/var/run/secrets/roottrail/<purpose>/<key>`, and only in the workloads listed.

Environment variables set by the chart:

| Variable | Workloads | Value |
|---|---|---|
| `ROOTTRAIL_PROFILE` | all | `global.profile` (`local`, `test`, `pilot`) |
| `ROOTTRAIL__DB__URL` | api, worker | `postgresql+psycopg://roottrail_app:<pw>@roottrail-db-rw:5432/roottrail` |
| `ROOTTRAIL__DB__RETENTION_URL` | worker | same, as `roottrail_retention` |
| `ROOTTRAIL__DB__MIGRATOR_URL` | migrate Job | same, as `roottrail_migrator` |
| `ROOTTRAIL__DB__AUDITOR_URL` | content-audit CronJob (T186a) | same, as `roottrail_auditor` |
| `ROOTTRAIL__API__HOST` / `ROOTTRAIL__API__PORT` | api | `0.0.0.0` / `8080` |
| `ROOTTRAIL__OBSERVABILITY__WORKER_HTTP_HOST` / `..._PORT` | worker | `0.0.0.0` / `9464` (health + metrics) |
| `ROOTTRAIL__OBSERVABILITY__OTLP_ENDPOINT` | api, worker | `otel.endpoint` (omitted when empty) |
| `OTEL_SERVICE_NAME` | api, worker | `roottrail-api` / `roottrail-worker` |
| `ROOTTRAIL__SECURITY__OIDC__ISSUER`, `__CLIENT_ID`, `__REDIRECT_URI` | api | `security.oidc.*` (omitted when empty) |
| `ROOTTRAIL__SECURITY__OIDC__CLIENT_SECRET_FILE` | api | `/var/run/secrets/roottrail/oidc/client-secret` |
| `ROOTTRAIL__SECURITY__ROLES__VIEWER`, `__OPERATOR`, `__AUDITOR` | api | JSON lists of SSO groups (`security.roles.*`) |
| `ROOTTRAIL__SECURITY__PLATFORM_OPERATOR_GROUP` | api | `security.platformOperatorGroup` (omitted when empty) |
| any `config.env`, `api.env`, `worker.env` entry | api / worker | further `roottrail.*` settings (e.g. from T118) |

The database URLs are built in the pod spec from the role Secret `roottrail-db-<role>` (key
`password`, via Kubernetes `$(VAR)` expansion), so the password is never in a values file; the
generated passwords are alphanumeric and need no URL encoding. TLS parameters are appended from
`database.urlParams` once T190a decides them.

Secret files (`/var/run/secrets/roottrail/<purpose>/<key>`; the Secret name is set in
`secrets.*` values, the default is shown):

| Purpose (directory) | Default Secret | Keys | Workloads |
|---|---|---|---|
| `oidc` | `roottrail-oidc` | `client-secret` | api |
| `webhook-tokens` | `roottrail-webhook-tokens` | one key per alert source name (bearer token) | api |
| `callback-hmac` | `roottrail-callback-hmac` | `key` (Mattermost callback HMAC key; the worker signs the opener buttons of the posts it creates, FR-039) | api, worker |
| `redaction-hmac` | `roottrail-redaction-hmac` | `key` (redaction pseudonymisation HMAC key) | api, worker |
| `mattermost` | `roottrail-mattermost` | `token` (bot token; in the API only for the three callback follow-ups, P18) | api, worker |
| `vllm` | `roottrail-vllm` | one key per model profile name (API key) | worker |
| `connector-<name>` | `secrets.connectors[].secretName` | as the connector needs (e.g. `token`, `username`/`password`, `ssh-privatekey`); `<name>` is the `connection_ref` | worker |

Keys other than `client-secret` are the chart's proposal; the backend tasks that read them (T037a,
T049, T052, T101, T118) adopt them or change both sides together. The worker's Kubernetes
connector uses the mounted ServiceAccount token of `roottrail-reader` (in-cluster config); no
other workload has a token.

---

## R15. Connector implementations, read-only enforcement and contract tests

**Decision**: `roottrail_connectors.spi` defines a `Connector` `typing.Protocol`: `type`,
`capabilities()`, `async execute(query: ConnectorQuery, ctx: ExecutionContext) -> ConnectorResult`
and `async health_check(ref: ConnectionRef)`. `ConnectorQuery` is a discriminated union of frozen
Pydantic models, one per capability (seven, matching the tools in
[contracts/mcp-tools.md](./contracts/mcp-tools.md)), and `ConnectorResult` carries typed models;
pyright strict checks exhaustive matching. [contracts/connector-spi.md](./contracts/connector-spi.md)
is the authoritative signature. Implementations:

- **Prometheus**: HTTP API `/api/v1/query_range`, `/api/v1/query`, `/api/v1/series` via httpx
  (async); step auto-sized to cap points; result links to Grafana Explore.
- **Elasticsearch/OpenSearch**: one connector (`roottrail_connectors.elasticsearch`) over the shared
  `_search` DSL, using elasticsearch-py (8.x) for Elasticsearch and opensearch-py for OpenSearch
  behind one adapter (the ES client rejects OpenSearch servers, so the flavour is chosen per
  configured datasource); `search_after` pagination; size caps; error-signature clustering for
  summaries.
- **Kubernetes**: official `kubernetes` Python client (`kubernetes_asyncio` acceptable) with a
  read-only ServiceAccount/kubeconfig per cluster; events, pods, deployments, replicasets (rollout
  history = deploy events), nodes conditions; `Secret` never requested.
- **Git**: the `git` CLI over a local bare read-only mirror cache (fetched with a read-only deploy
  key / token), called through a strict allow-listed subprocess wrapper: only `git fetch` (mirror
  refresh), `git log`, `git show`, `git diff`, `git rev-parse` and `git cat-file`, fixed argv built
  from validated parameters (refs and paths checked, `--` before paths, no option injection), never
  a shell, `GIT_CONFIG_NOSYSTEM=1`, an empty global config, a protocol allow-list
  (`GIT_ALLOW_PROTOCOL=https:ssh`), hooks disabled, a timeout and an output cap. Log/diff-stat in the
  window on configured branches; commit links to the hosting UI. `subprocess` is allowed only in
  `roottrail_connectors.git` (import-linter, R21).

**Git library choice**: the git CLI is the reference implementation, fast on large histories and
complete in diff/rename handling, and the wrapper's allow-list is small enough to review in one
page. *dulwich* (pure Python) was rejected: markedly slower on large histories and incomplete diff
features (rename detection, diff-stat parity). *GitPython* was rejected: it shells out to the same
git binary but exposes the full command surface (`repo.git.<anything>`), which is harder to
allow-list than our own narrow wrapper, and it has had argument-injection CVEs. *pygit2* (libgit2)
was not chosen: native build dependency in the image for no gain over the CLI.

**Read-only guard**: every connector's httpx client has an event hook / transport wrapper with an
allow-list of (method, path pattern) pairs (e.g. Elasticsearch `POST /{index}/_search` is allowed,
everything else denied; the elasticsearch-py/opensearch-py clients use the same guarded transport
hook); the kubernetes client is wrapped to allow only `read`/`list` calls; the git wrapper allows
only the subcommands above. A
denied call is blocked, recorded as a `POLICY_DECISION(deny)` trace step and an
`EXTERNAL_CALL_BLOCKED` audit event (classification `BLOCKED`), and counted (the "unapproved actions"
KPI counts *executed* non-read calls, which this guard makes structurally zero; blocked attempts are
reported separately).

Each implementation is a sub-package of `roottrail_connectors` (`prometheus`, `elasticsearch`,
`kubernetes`, `git`); import-linter contracts (R21) keep them independent of each other and
reachable from other packages only through `spi` (wiring happens in `roottrail_app.wiring`). The
package also holds an `alertsource` sub-package with a read-only Alertmanager silences reader used only for acknowledgement tracking (R20);
it is not an evidence connector but is a connector in the constitution's sense (it calls an external
system), so it uses the same read-only guard and has its own contract test covering C1, C2, C3,
C4, C7, C8 and C9; C5 (pagination) is not applicable because the Alertmanager v2 silences API has
no paging parameters and returns the full list (the reader caps it instead, C8), and C6 (scope) is
not applicable because it reads only the configured alert-source instances (connector-spi.md).

**Contract tests**: a pytest base class `ConnectorContractSuite` in
`roottrail_connectors.testing` (excluded from built wheels, R21)
(success, empty, error, timeout, pagination, read-only-guard) run per implementation against:
pytest-httpserver and respx (Prometheus; fault injection), testcontainers-python Elasticsearch
(`docker.elastic.co/elasticsearch/elasticsearch:8.17.0`) **and** OpenSearch (pinned tag), a k3s
Testcontainer for the Kubernetes client plus pytest-httpserver stubs for fault cases, and a
temporary local Git repo.

---

## R16. Retention and purge (FR-026, SC-011)

**Decision**: The two large append-only tables, `trace_step` and `evidence_item`, are range-
partitioned **weekly** on `created_at`; a daily `RetentionJob` (DB role `roottrail_retention`, the
only role allowed to drop partitions or delete rows) drops partitions whose upper bound is older
than 365 days, so the lag is at most 7 days (SC-011). Smaller tables (`hypothesis`, `rca_report`,
`grade`, `delivery_attempt`, `alert`) are purged row-wise by the same job in batches; completed
`worker_call` rows (R18) are deleted by the same daily run once they completed more than 24 hours
earlier (`roottrail.worker-call.retention-hours`). The `investigation` row
becomes a tombstone (`status=PURGED`, IDs, service, timestamps, outcome category and KPI fields
retained, all content nulled) so memory entries and KPI aggregates still resolve. Monthly
`kpi_snapshot` rows are computed before purge so historical KPIs survive. `incident_memory_entry`
and `benchmark_case` are not purged (spec: derived entries may be kept). Purges are audited.
`RetentionJob` lives in `roottrail_app.jobs` and runs on a daily schedule inside
`roottrail-worker` (no separate CronJob); the worker holds a separate small connection pool as
`roottrail_retention`, used only by `TraceRetentionPurger`. For tests and dev the same task can be
triggered once with `roottrail-worker job retention [--clock-offset]` (test profile, not a
Kubernetes Job). The job owns scheduling, clock and row-wise purges of the non-trace tables, but every purge or partition drop of `trace_step`, `evidence_item` and
`audit_event`, and the `RETENTION_PURGE` anchor event, goes through `roottrail_safety.trace`
(`TraceRetentionPurger`), so import-linter contract 4 (R21: only `roottrail_safety.trace` writes or
purges trace and audit tables) holds without exception.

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

**Decision**: `eval/` is the uv workspace member `roottrail-eval` (package `roottrail_eval`, console
script `roottrail-eval`), built into its own `roottrail-eval` image and never installed in the
runtime image. Its `harness` runs the real investigation pipeline with **fixture connectors**
(`FixtureConnector` from `roottrail_connectors.testing`, which is excluded from the runtime wheels
and installed only in the editable workspace used by the `roottrail-eval` image) that serve recorded evidence (from a captured investigation's evidence items or an import `evidenceSnapshot`), the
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
gate (Principle IV)**: every release candidate (runtime image, prompts, routing, embedding model)
runs the pilot suite in the pilot cluster before it is promoted there (`--suite pilot --release
<version>`); a regression sets `gate_status=FAILED` and blocks promotion unless waived
(`gate_status=WAIVED`); every run's report is published per release (`GET
/api/v1/admin/benchmark-runs`). A re-embed for an `embedding_model` change runs only after its
release passed this gate. Suites: a small synthetic suite committed in
`eval/cases/synthetic` (runs in CI against a small model or recorded model responses); the real
pilot suite stored in Postgres (`benchmark_case`), run in-cluster by a scheduled/manual Job, because
real cases are internal data (the in-cluster eval, release-gate and memory-promotion Jobs connect as
the runtime role `roottrail_app` to read `benchmark_case` and memory entries and to write
`benchmark_run`/`benchmark_result` rows, the gate status and the batch decision; the release gate
additionally uses `roottrail_gate` only for its scratch database, never `roottrail_migrator`); and
the memory promotion suite (`MEMORY_PROMOTION`, R22), the pilot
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
endpoint in `roottrail-api` (`roottrail_app.mcp`, official MCP Python SDK `mcp`, streamable HTTP
transport mounted in the FastAPI app at `/mcp`, internal Ingress only, OIDC access token with the operator role (R14), read-only
tools only, same policy/redaction/budget path). Tool names and JSON schemas are generated from the
same `ToolDefinition`s the executor validates against (single source of truth, versioned in
[contracts/mcp-tools.md](./contracts/mcp-tools.md)). The internal investigation pipeline invokes
those tool definitions **in-process** rather than over an MCP network hop. A2A federation is out of
scope for this feature.

**Where MCP tool calls execute** (product owner, 2026-12-10, plan P15): `roottrail-api` only
terminates the MCP protocol. For each `tools/call` it validates the bearer token (JWKS) and the
operator role, checks per-service access for the `investigationId` or `serviceKey` (FR-040),
validates the arguments against the tool's input JSON Schema (the `ToolDefinition`'s Pydantic
model; invalid → MCP tool error, nothing enqueued) and inserts a `worker_call` row (`kind =
MCP_TOOL_CALL`, caller subject and groups, validated arguments, `deadline_at`) followed by `NOTIFY
roottrail_worker_call`. `roottrail-worker` claims calls with `FOR UPDATE SKIP LOCKED` in slots of its
own (default 4 per replica, not counted against the investigation concurrency cap), checks the kill
switch and the ad-hoc budget (default 20 tool calls per caller and service in 10 minutes, counted
from `worker_call` rows, so the limit holds across replicas), executes the call through the same
decorated connector as an investigation (policy → tracing → redaction → connector, R21 rule 3),
writes the redacted, capped result to the row and sends `NOTIFY roottrail_worker_call_done` with the
id. The API awaits that notification (`LISTEN`, with a 500 ms polling fallback) up to
`roottrail.worker-call.mcp-timeout` (default 60 s); on timeout it marks the row `CANCELLED` (the
worker cancels a running call through connector contract C4) and returns an MCP tool error. Rows
hold redacted content only and are deleted by the daily retention task once completed more than 24
hours earlier (R16). As a
result `roottrail-api` mounts no connector Secret and no vLLM key, runs under
a ServiceAccount without RBAC and without a mounted token, and its NetworkPolicy allows egress only
to Postgres, the IdP, the OTel Collector and Mattermost (the last only for the three callback
follow-ups of R13, with the bot token behind the `CALLBACK_ONLY` guard, plan P18);
`roottrail-reader` and the connector Secrets belong to the worker alone. The `worker_call` queue
carries only MCP tool calls; chat callbacks do not use it (R13).

**Rationale and deviation**: see plan Complexity Tracking. In-process invocation keeps the planner →
policy → executor boundary deterministic and avoids a self-loop network hop inside the 8-minute
budget, while the tool surface is still MCP-defined and consumable by other agents.

**Alternatives considered**: internal agent as an MCP client of its own server (rejected for MVP:
extra latency and failure mode, no added safety since the policy path is identical); no MCP at all
(rejected: Principle VI); executing MCP tool calls in `roottrail-api` (the previous plan; rejected
by the product owner on 2026-12-10: it put every connector credential and the Kubernetes
ServiceAccount into the HTTP-facing process); serving `/mcp` from the worker directly (rejected: the
worker would need an HTTP listener and Ingress, and the API already owns authentication); a
separate broker or RPC between API and worker (rejected: new infrastructure; Postgres
`LISTEN`/`NOTIFY` and `SKIP LOCKED` already carry the investigation queue, R12). For the
Mattermost follow-ups of chat callbacks, routing them through the `worker_call` queue with a short
await (the first P15 design) was rejected by the product owner on 2026-12-10 (P18): a busy or
unavailable worker would make buttons answer "try again" and the `trigger_id` lifetime left almost
no margin; the narrow, guard-enforced API egress to Mattermost was accepted instead.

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
executed non-read calls (structurally 0) with blocked attempts reported alongside. The SC-009
storm ratio is computed over storm windows (`roottrail.kpi.storm.window` 10 min,
`.min-notifications` 20): investigations opened (not `NOT_INVESTIGATED`) for alerts first received
in a storm window ÷ the `notification_count` of those alerts. The shadow-mode accuracy for the
assist gate (FR-044, R24) uses the same top-1 definition over RCAs delivered in shadow mode.
SC-004's survey half is collected outside RootTrail by the reliability lead (5-point scale,
"agree" or better counts, months with ≥ 5 responses) and reported next to the in-line
`usefulness_rate`. Investigations
with `excluded_from_accuracy` (unverified partial RCAs, FR-037) are left out of top-1 accuracy and
counted separately (`unverified_count`); capped alerts (FR-041) count as not auto-triaged. Monthly
`kpi_snapshot` rows preserve history past retention.

**Auto-triage and acknowledgement (SC-002, FR-036; decided by the product owner on 2026-12-09)**:
Alertmanager and Grafana webhooks carry no acknowledgement and PagerDuty/Opsgenie intake is out of
scope, so the first human acknowledgement of an alert is the **earliest** of:

1. **Alertmanager silence** covering the alert (`ack_source=ALERTMANAGER_SILENCE`): an
   `AckTracker` (`roottrail_investigation.ack`, scheduled in `roottrail-worker`) polls each configured alert source's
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

## R21. Backend package layout and import-linter boundaries

**Decision** (product owner, 2026-12-09; technology updated 2026-12-10, R25): the backend is a uv
workspace with **8 member packages** under `backend/packages/<module>` (distribution
`roottrail-<module>`, import package `roottrail_<module>`, source in
`backend/packages/<module>/src/roottrail_<module>/`, tests in `backend/packages/<module>/tests/`);
finer boundaries are sub-packages inside them. The direction between packages is declared in each
package's `pyproject.toml` dependencies, and all boundaries are enforced by import-linter contracts
(`[tool.importlinter]` in the root `pyproject.toml`, `uv run lint-imports`) that run in CI `check`
next to pyright strict.

| Package | Sub-packages (`roottrail_<module>.…`) | Depends on |
|---|---|---|
| `domain` | `model` (entities, value types, ids, enums; Pydantic v2 / frozen dataclasses), `ports` (`typing.Protocol`: `ServiceCatalog`, `InvestigationRepository`, `AlertRepository`, `SimilarIncidentFinder`, `RcaPublisher`, `GradeRecorder`, `SilenceSource`, `AcknowledgementRecorder`, `ServiceAccessPolicy`, `InvestigationOutcomeSink`, `ShadowAccuracySource`), `errors`, `clock` | nothing (stdlib + pydantic only) |
| `connectors` | `spi`; `prometheus`, `elasticsearch` (ES + OpenSearch), `kubernetes`, `git`; `alertsource` (read-only silences reader); `testing`: `ConnectorContractSuite`, `FixtureConnector` | `domain` |
| `safety` | `redaction`, `policy` (scope + read-only guard), `budget`, `killswitch`, `trace` (append-only trace + audit stores, hash chain, `TraceRetentionPurger`) | `domain`, `connectors` (`spi` only) |
| `llm` | `gateway` (`ModelGateway`, `EmbeddingGateway`), `profiles` (per-role routing: planner, analyst, verifier, summarizer, embedding), `providers` (Pydantic AI + `openai` clients) | `domain`, `safety` |
| `investigation` | `intake` (normalisers, routing), `correlation` (dedup), `queue`, `query` (UI read models), `pipeline` (state machine, prompts, schemas, tool definitions, RCA rendering), `catalog` (service onboarding, posting mode, `AssistGate`, audited changes), `ack` (acknowledgement tracking) | `domain`, `connectors` (`spi`), `safety`, `llm` |
| `knowledge` | `memory` (embeddings, retrieval), `importer` (historical import), `grading`, `kpi` (queries, monthly snapshots), `benchmark` (benchmark cases from graded investigations) | `domain`, `safety`, `llm` |
| `delivery` | `spi` (Chat Delivery SPI), `delivery_service` (channel choice from posting mode), `mattermost` (posting, callbacks, reminders); `testing`: `ChatDeliveryContractSuite` | `domain`, `safety` |
| `app` | `api` (FastAPI routers), `security` (OIDC BFF, sessions, CSRF, roles, `ServiceAccessPolicy` impl), `wiring` (composition root), `mcp`, `worker`, `jobs` (one-shot commands: `migrate` for the Helm migration Job; a `retention` trigger for tests and restores; scheduled work itself runs in `worker`), `config` (pydantic-settings, `SafetyConfigValidator`), `db`, `observability`, `api_main`/`worker_main`; Alembic migrations in `backend/packages/app/migrations`; console scripts `roottrail-api`, `roottrail-worker`; `testing` (test images, Postgres container support); architecture tests | all |

`investigation` and `knowledge` are peers: they meet only through `roottrail_domain.ports` and are
wired in `roottrail_app.wiring`, so neither imports the other. Per-service access control (FR-040)
is a domain port, `ServiceAccessPolicy` (caller's visible service set, may-grade and may-configure
checks), implemented in `roottrail_app.security` from the OIDC group claims; `investigation` (query
scoping), `knowledge` (grading) and `delivery` (Mattermost callback owning-group check) depend only
on the port, never on `roottrail_app`.

`testing` sub-packages replace test fixtures: they are excluded from built wheels (hatch
`exclude`), so they are importable only in the editable dev/test install (`uv sync`) and never in
the runtime image; an image test asserts they are absent.

import-linter contracts:

1. `roottrail_domain` imports no other `roottrail_*` package and no framework or vendor library (only
   stdlib and pydantic) (forbidden contract).
2. Outside `roottrail_connectors`, only `roottrail_connectors.spi` may be imported, except by
   `roottrail_app.wiring`; connector implementation sub-packages are independent of each other
   (independence contract); vendor libraries (`kubernetes`, `elasticsearch`, `opensearchpy`) are
   confined to their sub-package and `subprocess` to `roottrail_connectors.git`.
3. `safety` depends only on `connectors.spi`; only `app` constructs connector implementations and
   wraps them in safety decorators. Concretely: `roottrail_safety` imports only
   `roottrail_connectors.spi` (and `roottrail_domain`), never a connector implementation
   sub-package; its decorators (`RedactingConnector`, `TracingConnector`, `PolicyEnforcingConnector`
   with scope, read-only, budget and kill-switch checks) wrap any `Connector`. Only
   `roottrail_app.wiring` imports connector implementation sub-packages: it constructs the
   implementations and wraps each in the safety decorators. `roottrail_investigation` receives only
   the decorated `Connector` registry (policy → tracing → redaction → implementation).
4. Each `roottrail_safety` sub-package (`redaction`, `policy`, `budget`, `killswitch`, `trace`) is
   an independent slice with no cycles; only `roottrail_safety.trace` writes, purges or drops
   partitions of `trace_step`, `evidence_item` and `audit_event` (the `RetentionJob` in
   `roottrail_app.jobs` calls `roottrail_safety.trace.TraceRetentionPurger`; no exception to this
   rule); audit events are built only through its typed builders. The table-write part is checked by
   an architecture test that scans SQLAlchemy statements on these tables outside
   `roottrail_safety.trace`, because import-linter sees imports, not SQL.
5. `pydantic_ai` and `openai` are imported only in `roottrail_llm`; `mcp` only in
   `roottrail_app.mcp`; Mattermost API code lives only in `roottrail_delivery.mattermost`, and nothing
   outside `roottrail_delivery` except the composition root `roottrail_app` imports
   `roottrail_delivery.mattermost` (`roottrail_app.wiring` constructs the adapter and its callback,
   dialog and reminder handlers; `roottrail_app.api` routers and the `roottrail_app.worker`
   scheduler receive them by dependency injection).
6. No import cycles: a layers contract over the packages plus per-package sub-package layers;
   `roottrail_investigation` and `roottrail_knowledge` are peers that never import each other
   (independence contract) and meet only through `roottrail_domain.ports`.
7. Nothing outside `roottrail_app` imports `roottrail_app`; the `ServiceAccessPolicy`
   implementation (and any other port implementation that needs security context) lives only in
   `roottrail_app.security`.

Plus: no runtime package under `backend/packages/*` imports any `*.testing` sub-package (tests and
`roottrail_eval` may), and runtime packages never import `roottrail_eval`. `roottrail_eval` reads
the packaged Alembic revisions of `roottrail_app` as data (`importlib.resources`) for the release
gate's scratch database but imports no `roottrail_app` code, so contract 7 holds. Connectors that
need a safety check before each call (Kubernetes verbs, git argv) receive a `CallGuard`/`ArgvGuard`
Protocol from `roottrail_connectors.spi`, implemented by `roottrail_safety.policy` and injected by
`roottrail_app.wiring`, so `connectors` never imports `safety` (no cycle, contract 6).

Each `roottrail_safety` sub-package keeps its own tests (redaction corpus and Hypothesis property
tests, read-only guard, budget, kill switch latency, hash chain), so the security and risk partner
can still review and run them separately.

**Rationale**: about 8 packages give one distribution per area of responsibility and keep the
dependency direction where it matters (vendor code and Pydantic AI never in `domain`, safety code in
one reviewable package). Python has no compile-time module boundaries, so import-linter contracts
plus pyright strict in CI take that role: a forbidden import fails the build. Excluding `testing` sub-packages from wheels keeps the fixture connector out of the
runtime image.

**Alternatives considered**: 18 fine-grained packages (previous plan; rejected by the product owner:
build and dependency overhead disproportionate for a 3-5 service pilot); a single package with
sub-packages only (rejected: no declared dependency direction per area, and `eval/` needs reusable
fixtures from a separate distribution); a custom AST-based checker or pytest-archon instead of
import-linter (rejected: import-linter is the established tool with independence, layers and
forbidden contracts that map directly onto the rules above).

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
  default daily 02:00) runs the `roottrail-eval` image in `--suite memory-promotion` mode, so
  benchmark code stays out of the runtime image (Complexity Tracking #2). It (1) closes the `OPEN`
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

---

## R23. Postmortems written after launch (Principle V, FR-043)

**Decision**: The resolver attaches a postmortem when grading: an optional link and/or text in the
web UI grade form (text up to 20,000 characters) and in the Mattermost grade dialog (a `url` text
element and a textarea up to 3,000 characters, Mattermost's textarea limit). Re-grading with a
postmortem attaches one later (a new grade row; history kept). `GradeService` runs both through the
redaction pipeline (R3), including the URL's query string and fragment, before they are stored on
`grade.postmortem_url`/`postmortem_text`. `MemoryWriter` then writes a new `PENDING`
`GRADED_INVESTIGATION` entry carrying the redacted postmortem (it supersedes the previous entry for
that investigation) and includes the text in the embedded signature, so the postmortem reaches
retrieval only through the promotion gate (R22, FR-042). When the entry is retrieved, the
postmortem text is offered to HYPOTHESIZE only inside the nonce-delimited data channel (R2) and the
link is rendered on the similar incident. RootTrail never fetches the link: no connector covers
arbitrary documentation hosts, and fetching would add an unscoped egress path. Audit events record
only a `postmortemAttached` flag (FR-035).

**Rationale**: Principle V requires postmortems to be captured as structured data; after the
one-time import (R6), grading is the moment the resolver knows the actual cause and usually has the
postmortem. Reusing the grade path keeps one write path, the same redaction, access control
(FR-040) and the same promotion gate.

**Alternatives considered**: fetching the linked document (rejected: new egress to unscoped hosts,
untrusted HTML, credentials for wiki systems); periodic re-import of postmortems (rejected: the
import is one-time by spec, and a batch lag of weeks); a separate postmortem endpoint and entity
(rejected for MVP: duplicates grade access control and memory supersession for no user benefit).

## R24. Shadow → assist accuracy gate (Principle III, FR-044)

**Decision**: `PostingModeService` (`investigation.catalog`) applies SHADOW → ASSIST only when
`AssistGate` reports the gate met: top-1 accuracy ≥ `roottrail.posting-mode.assist-gate.min-top1-accuracy`
(default 0.50) over ≥ `min-graded` (default 20) graded RCAs of that service that were delivered in
shadow mode (`delivery_attempt.posting_mode_at_delivery = SHADOW`) within `lookback-days` (default
90), using the latest verdict per investigation and skipping `excluded_from_accuracy` (FR-037). The
figures come from the `domain` port `ShadowAccuracySource`, implemented by `knowledge.kpi` with the
same SQL as the KPI (R20), so the gate uses exactly the published number and `investigation` and
`knowledge` still meet only through `domain` (R21). The request must carry an operator reason. If
the gate is not met the request is refused with 409 and the figures, the mode is unchanged, and a
`POSTING_MODE_CHANGE_REFUSED` audit event is written; an applied switch writes
`POSTING_MODE_CHANGED` with the reason and the figures. ASSIST → SHADOW is always applied (instant
revocation). The startup validator rejects thresholds below 0.50 / 20 outside the `local` and
`test` profiles, so the pilot can tighten but not loosen the gate.

**Waiver (product owner, 2026-12-10, FR-045, plan P14)**: a service that cannot reach the gate (for
example a low-volume service) may move to assist under an **assist-gate waiver**, built on the
memory-promotion waiver pattern (R22): `POST /api/v1/services/{key}/assist-gate/waiver-approvals`
with a reason; the caller must belong to one of `roottrail.benchmark.waiver.approver-groups` (tech
lead, product lead); the caller's own SSO identity and group are recorded (no names from the
request); a second approval by the same user or for the same group is refused (409). The first
approval creates an `assist_gate_waiver` row in `PENDING_APPROVAL`; the approval from the other
group, by a different user, makes it `ACTIVE` with `expires_at = activated_at +
roottrail.posting-mode.assist-gate.waiver.validity-days` (default 90) and stores the gate figures at
activation. Every approval writes `ASSIST_GATE_WAIVER_APPROVED` (with the figures and whether it
activated the waiver). While a waiver is active, `AssistGate` reports `met=false` with
`waiverActive=true`, and `PostingModeService` accepts SHADOW → ASSIST with the operator's reason,
writing `POSTING_MODE_CHANGED` with `basis=WAIVER`, the waiver id and the current figures. A new
waiver approved while one is active is a renewal: when it becomes active the old one becomes
`SUPERSEDED`. `AssistWaiverExpiryTask` in `roottrail-worker` (every 5 minutes) sets each waiver past
`expires_at` to `EXPIRED` (`ASSIST_GATE_WAIVER_EXPIRED`) and, if the service is in ASSIST, re-evaluates
the gate: met or another active waiver → it stays (figures recorded); otherwise the service is set
to SHADOW with actor `system` and reason `ASSIST_GATE_WAIVER_EXPIRED` (`POSTING_MODE_CHANGED`), so
the next delivery goes to the shadow channel. **Limits (product owner, 2026-12-10, plan P19)**:
`validity-days` is configurable between 1 and 365 (startup validation); a `PENDING_APPROVAL`
waiver that still has only one approval `roottrail.posting-mode.assist-gate.waiver.pending-timeout-days`
(default 7, allowed 1-30) after its first approval is set to `CANCELLED` (terminal, `end_reason =
PENDING_TIMEOUT`) by the same task and audited as `ASSIST_GATE_WAIVER_CANCELLED`; a later approval
starts a new waiver, so an old half-approval can never be completed weeks later against changed
figures. Until then an approver can see and complete a pending waiver in the service settings.
Approvals are global actions (like
memory waivers), not limited to the service's owning groups. `GET /services/{key}/assist-gate`
always returns the live accuracy and graded count plus the pending or active waiver (approvers,
reasons, expiry).

**Rationale**: Principle III requires autonomy grants to be per action type and service, justified
by measured accuracy and revocable instantly. In this feature the only graduated grant is exposing
RCAs in the incident channel; tying it to the shadow-exit target of SC-003 (50%) on a minimum sample
makes the decision measured, not claimed (Principle IV), while the operator reason keeps a human
accountable for the switch. The waiver is the bypass that Principle III itself now allows
(constitution v1.3.0): time-limited, approved by the tech lead and the product lead, recorded with
a reason, audited and expiring automatically, with measured accuracy still recorded.

**Alternatives considered**: operator decision only (rejected: not justified by measured accuracy,
Principle III); automatic switch once the gate is met (rejected: humans set policy; teams must be
ready to receive RCAs); a single-approver or operator-only override for low-volume services
(rejected: Principles III (v1.3.0) and IV require both the tech lead and the product lead;
the product owner chose the dual-approval waiver, plan risk 14 closed); a waiver without expiry
(rejected: the exception would outlive the evidence it was based on); lowering the thresholds per
service (rejected: the pilot floor of 0.50 / 20 must hold); accuracy over all modes (rejected:
assist-mode grades would justify the grant after the fact).

---

## R25. Backend language switch: Java → Python (product owner, 2026-12-10)

**Decision**: The backend moves from Java 21 / Spring Boot / Spring AI / Gradle to Python. The
architecture, the 8 packages, the safety model, behaviour, FR/SC numbers, data model semantics and
the API contract are unchanged; only technology changes. The UI (React 19 + Vite + TypeScript, pnpm)
is unchanged. Stack:

- **Language and build**: Python 3.13 installed with `uv python install 3.13`; a uv workspace (root
  `pyproject.toml`, committed `uv.lock`) with 8 member packages under `backend/packages/`
  (`roottrail-domain`, `-connectors`, `-safety`, `-llm`, `-investigation`, `-knowledge`,
  `-delivery`, `-app`; hatchling build backend) plus `eval/` (`roottrail-eval`).
- **Web and data**: FastAPI on Uvicorn, Pydantic v2, pydantic-settings; SQLAlchemy 2 (async) +
  psycopg 3 + pgvector-python; Alembic migrations (R9); httpx (async) for all HTTP clients;
  elasticsearch-py / opensearch-py, the official `kubernetes` client, and the git CLI behind an
  allow-listed subprocess wrapper (R15).
- **Models**: Pydantic AI for typed structured output (tool execution off) against the shared vLLM
  with JSON Schema guided decoding, `openai` client for embeddings, both only in `roottrail_llm`
  (R7); our own explicit state machine for the pipeline (R1).
- **Security and observability**: Authlib OIDC BFF with server-side sessions in Postgres and CSRF
  (R14); official MCP Python SDK at `/mcp` (R18); OpenTelemetry Python SDK + instrumentations,
  structlog JSON with a redaction processor (R10).
- **Processes**: two long-running entrypoints from `roottrail-app`, deployed as two Deployments:
  `roottrail-api` (FastAPI: UI API, intake with dedup/correlation, callbacks, MCP; never runs
  investigations) and `roottrail-worker` (asyncio: queue onward, delivery retries, reminders,
  silences polling, KPI snapshots, import processing, retention, memory-promotion bookkeeping and,
  since 2026-12-10, MCP tool calls, R18). Kubernetes Jobs are the
  Alembic migration hook Job, the content-audit CronJob (R26) and the `roottrail-eval` Jobs.
- **Quality**: ruff (lint + format), pyright strict, import-linter (R21), pytest + pytest-asyncio,
  Hypothesis, testcontainers-python, respx and pytest-httpserver.
- **Image**: multi-stage `python:3.13-slim` (or a distroless/Chainguard Python 3.13 base if
  feasible) with the venv built by `uv sync --frozen --no-dev --no-editable --package
  roottrail-app`; non-root UID, read-only root filesystem, no shell needed; `testing` sub-packages
  and `roottrail-eval` are not in it.

**Rationale**: The team's skills and the ML/LLM ecosystem are Python-first: model clients, vLLM
tooling, evaluation and redaction libraries arrive there first. Pydantic AI gives typed, validated
model outputs from the same Pydantic models that define the API and the connector SPI, and the
shorter edit-run loop speeds up the prompt and pipeline iteration the pilot needs. The safety model
is design, not language: plan-then-execute (R2), the decorated connector registry (R21 rule 3),
redaction at one choke point (R3), the budget ledger (R5), the fail-closed kill switch (R11) and the
append-only trace (R10) carry over unchanged. What we lose and how it is compensated:

- *Compile-time module boundaries* (Gradle modules + ArchUnit) → declared package dependencies plus
  import-linter contracts and pyright strict, all failing CI `check`.
- *Virtual threads and structured concurrency* → asyncio tasks with `asyncio.timeout()` and
  `TaskGroup`; cancellation gives the same deadline (R5) and halt-within-10 s (R11) behaviour, as
  long as all I/O is async (enforced in review and by using only async clients).
- *The GIL* is not an issue: the work is I/O-bound (model, connector and database calls); the
  CPU-bound parts (redaction, log clustering) are small per item and bounded by caps.

**Consequences**: Gradle, Spotless/Error Prone, JUnit/AssertJ, jqwik, WireMock, the fabric8 mock
server, ArchUnit, Flyway, Spring Security/Session JDBC, Spring AI, Micrometer, the logstash encoder,
JGit and Gradle `testFixtures` are replaced as described in R3, R7, R9, R10, R13-R15, R17 and R21.
The constitution moves to 1.2.0 (technology constraints only), tasks.md is rewritten for the Python
layout, and the separate worker process adds a second Deployment and a second scaling knob.

**Alternatives considered**:
- *Stay on Java 21 / Spring Boot*: rejected; it works, but the team is faster in Python, Spring
  AI's structured output and model support lag the Python libraries, and the evaluation and
  redaction tooling we want is Python anyway (the `eval/` harness would have been a second stack).
- *Go*: rejected; weaker LLM and structured-output ecosystem (no equivalent of Pydantic AI, fewer
  model and evaluation libraries), more boilerplate for the typed JSON models we validate
  everywhere, and less team experience.
- *TypeScript / Node*: rejected; it would share a language with the UI, but the ML/evaluation
  ecosystem is thinner, runtime validation needs a separate schema layer (zod) next to the types,
  and the Postgres/pgvector, Kubernetes and redaction tooling is less mature than in Python.
- *Python with LangChain/LangGraph instead of our own state machine + Pydantic AI*: rejected;
  hidden control flow and framework-driven tool execution conflict with plan-then-execute (R2) and
  with auditable, replayable steps (R1, R17); large dependency surface for little gain.
- *Python with Django*: rejected; synchronous ORM and request model by default, an ORM that hides
  the PostgreSQL-specific DDL we rely on, and admin/templates we do not need; FastAPI + SQLAlchemy
  fit the async, contract-first API.
- *Single process running API and worker*: rejected; investigations would compete with webhook
  intake for the event loop and CPU, threatening the intake latency target (p95 < 300 ms), and
  separate processes let the kill switch halt and scale the worker independently of the API and UI.

---

## R26. Sampled content audit (SC-007, SC-012)

**Decision** (product owner, 2026-12-10, plan P16): the sampled secret/PII audit runs as a
**separate Kubernetes CronJob `roottrail-content-audit`**, not inside `roottrail-worker`. It uses the
backend image and the one-shot command `roottrail-worker job content-audit`
(`roottrail_app.jobs.content_audit`) under its own CloudNativePG managed role **`roottrail_auditor`**,
which has `USAGE` on schema `roottrail` and `SELECT` only on the content tables it samples
(`trace_step`, `evidence_item`, `incident_memory_entry`, `historical_incident`, `grade`,
`rca_report`, `alert`), granted explicitly by one Alembic revision (no default privileges, so a new
table is never readable by it implicitly); it has no other rights, so the job cannot change
anything. Schedule `roottrail.content-audit.schedule` (default
monthly, `0 4 1 * *`; SC-007) plus on-demand runs (`kubectl create job
--from=cronjob/roottrail-content-audit`) after the historical import and before shadow mode
(SC-012). Each run opens a read-only transaction, draws a random sample of
`roottrail.content-audit.sample-size` rows per table (default 200; imported rows are sampled in full
up to 2,000 for the SC-012 run with `--scope import`), scans the redacted text with the production
detectors (R3) plus an independent rule set (a second secret/PII catalogue, so a detector gap is not
hidden by the same detector) and writes a **metadata-only report** (counts per finding type, table
and row ids, detector ids; never the matched text) as JSON to its log, which the log pipeline keeps;
it writes nothing to the database. A finding makes the Job exit non-zero, so the CronJob's failed
status alerts through the cluster monitoring; the runbook `docs/runbooks/secret-pii-audit.md` names
the reviewer, escalation and purge steps. Job hardening as for every Job: shared Job defaults
(limits, non-root, read-only root file system, `activeDeadlineSeconds`), its own ServiceAccount
`roottrail-content-audit` without Kubernetes API rights and with `automountServiceAccountToken:
false`, only the `roottrail_auditor` DB Secret mounted, egress to Postgres only.

**Rationale**: the audit checks that redaction worked, so it must not share the worker's write
credentials or its redaction configuration as its only check; a separate SELECT-only role makes the
check unable to alter what it audits, and a CronJob gives an independent schedule, history and
failure signal per run.

**Alternatives considered**: a scheduled task inside `roottrail-worker` as `roottrail_app` (the
previous plan; rejected by the product owner: the audit would run with write rights on the data it
audits and share the worker's failure modes); writing the report to a table (rejected: it would need
write rights; the log pipeline already keeps Job output); a manual SQL runbook only (rejected: not
repeatable, SC-007 needs periodic audits).
