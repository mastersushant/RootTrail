# Security and risk review package 001

| | |
|---|---|
| Feature | `001-investigate-mvp` (Phases 1-9 done; Phase 10 in progress) |
| Code baseline | branch `001-investigate-mvp` at `e267c1b`, plus the Phase 10 work named in section 7 |
| Task | T190 (constitution, Development Workflow: "Any change touching connectors' credentials, the policy engine, redaction or the kill switch MUST be reviewed by the security and risk partner") |
| Reviewer | _security and risk partner: name_ |
| Review date | _YYYY-MM-DD_ |
| Status | **Draft, for review.** Sign-off is also blocked on open item S2 (TLS and encryption at rest, plan risk 12, T190a) |

This package gives the reviewer what they need for the controls of constitution Principle VII
("Safe by Default"). That covers the `roottrail_safety` package, connector credential handling
(including the git subprocess wrapper), Mattermost callback signing, and the safety-relevant
additions of Phases 4-9.

Every claim cites the code as `path:line`, relative to the repository root. Where a control is
partial or missing, the text says so. Section 8 lists the known limitations. Section 9 says how to
verify each control.

Abbreviations used below:

- `safety/` = `backend/packages/safety/src/roottrail_safety/`
- `app/` = `backend/packages/app/src/roottrail_app/`
- `chart/` = `deploy/charts/roottrail/`

---

## 1. Scope and threat model

### 1.1 Assets

1. Read credentials for the observability sources: Prometheus, Elasticsearch/OpenSearch, the
   alert sources, Git, and the Kubernetes ServiceAccount `roottrail-reader`.
2. The Mattermost bot token, the callback HMAC key, the redaction HMAC key, the webhook bearer
   tokens, the OIDC client secret and the vLLM API keys.
3. Content that may hold secrets or PII. That covers telemetry, logs and Kubernetes objects
   fetched as evidence, prompts and model output, RCAs, grades and postmortems, incident memory,
   and imported historical incidents.
4. Integrity of the trace (`trace_step`) and the audit log (`audit_event`).
5. The safety state: the kill switch, posting modes, waivers, and memory promotion decisions.

### 1.2 Threat actors and main threats

| ID | Threat | Primary controls (section) |
|---|---|---|
| T1 | Prompt injection through alert, log or ticket text that tries to make the agent act | Read-only connectors and guards (3.2), plan-then-execute, delimited data channel (`safety/redaction/delimiter_escaper.py`) |
| T2 | Secrets or PII leaking into prompts, the trace, memory, logs or spans | Redaction pipeline (3.1), model-gateway assertion, log and span scrubbing (3.6), content audit (7) |
| T3 | A connector used to write, or for SSRF | `ReadOnlyGuard` host and path allow-lists, redirects refused, K8s verb allow-list, git argv guard (3.2) |
| T4 | Forged or replayed Mattermost callbacks | HMAC-signed contexts, user-bound single-use nonces (5) |
| T5 | Forged or flooding alert webhooks | Bearer token, CIDR allow-list, rate limit, per-service hourly cap (5.4) |
| T6 | A runaway or compromised investigation | Kill switch, fail closed (3.3); budgets (3.4) |
| T7 | Tampering with or removing the audit history | Append-only grants and triggers, hash chains (3.5) |
| T8 | A compromised `roottrail-api` reaching the connectors | P15: the API holds no connector or vLLM credentials (4.2) |
| T9 | Unreviewed changes to safety state (posting mode, memory) | Dual approval, benchmark gates (6) |

### 1.3 Trust boundaries

1. **Internet or corporate network → Ingress → `roottrail-api`.**
   - The public Ingress serves `/`, `/api` and `/auth` only.
   - Intake webhooks, Mattermost callbacks and `/mcp` go through the internal Ingress only
     (`chart/templates/ingress-public.yaml`, `chart/templates/ingress-internal.yaml`, render
     test `chart/tests/assert_render.py:125`).
2. **`roottrail-api` → Postgres.** The API is the only HTTP-facing process. It has no connector or
   vLLM credentials (4.2).
3. **`roottrail-worker` → external sources and vLLM.** All untrusted content enters here. Every
   connector is wrapped as `Policy → Tracing → Redacting → impl`
   (`safety/policy/policy_enforcing_connector.py:10`).
4. **Worker or API → Mattermost.** All writes pass `ChatWriteGuard` (5.3).
5. **Jobs → Postgres.** Each Job has its own role and ServiceAccount: migrate, content audit,
   eval, release gate and memory promotion.

---

## 2. Summary of findings for the reviewer

- **Controls in place and tested:**
  - redaction, failing closed
  - read-only connector guards
  - kill switch, failing closed
  - budgets
  - hash-chained append-only trace and audit
  - signed single-use callbacks
  - webhook authentication
  - the P15 credential split
  - dual approval for waivers
  - redaction of imports and memory
- **Partial controls:**
  - Log and span safety rely on allow-lists: known log fields are redacted, unknown free text is
    dropped, span attributes are allow-listed. The Phase 10 test (T186) drives real paths and
    found no leak; a new code path still needs to stay inside those allow-lists.
  - Redaction is pattern-based and has documented misses.
  - `/mcp` (T181/T181a) is mounted on the internal Ingress only. It is authenticated with IdP
    access tokens and the operator role, and its tools run in the worker behind the same guards
    as investigations (6.4). Residual risks: the ad-hoc budget race, JWKS revocation lag, and the
    pilot audience placeholder (L-R7).
  - Hash chains have no external anchor (OI-S11).
- **Structural weakness (L6 and related):**
  - API, worker and the benchmark Jobs all use the single DML role `roottrail_app`.
  - That role can write `kill_switch`, posting modes, waivers and memory promotion status.
  - So application-level gates (dual approval, promotion gate, kill-switch authority) are not
    enforced in the database. Details in section 8.
- **Open:**
  - S2: TLS and encryption at rest (T190a)
  - OI-S3 to OI-S8, OI-S11, OI-S12 and OI-S15 from `docs/hld/HLD.md:1098`

---

## 3. The `roottrail_safety` package

### 3.1 Redaction (R3, FR-009)

**Detectors.**

- `PipelineRedactor` runs these detectors:
  - `SecretDetector` and `EntropyDetector`
  - `EmailDetector`, `CardDetector` (Luhn), `IbanDetector`, `PhoneDetector`, `IpDetector`
  - optional national-ID rules
- References: `safety/redaction/redactor.py:165-189`.
- The secret catalogue is version `2026.12.2` (`safety/redaction/secret_detectors.py:40`). It
  covers PEM keys, cloud and SaaS tokens, JWTs, Authorization, Bearer and Basic headers, URL
  credentials, DSN passwords and keyword assignments (`secret_detectors.py:72-175`).
- Escaped and percent-encoded views are decoded up to 3 levels deep
  (`secret_detectors.py:180`, `secret_detectors.py:240`).

**Structural rules.**

- Values under denied keys are replaced whole. The keys are password, secret, token,
  authorization, cookie, api-key, private-key, credentials, session-id and client-secret.
- Pod `env` values are masked except for an allow-list.
- References: `safety/redaction/structural_field_rules.py:19-33`, `structural_field_rules.py:52-83`.

**Token hygiene.**

- Replacement tokens `<KIND:hex>` are never re-matched.
- A token literal planted in the input cannot shield the secret next to it
  (`redactor.py:195-216`).

**Pseudonymisation.**

- Keyed HMAC-SHA256, scoped per investigation or import record. The key must be at least 32 bytes
  and is never shown in `repr` (`safety/redaction/hmac_pseudonymiser.py:19-33`).
- The key is read from a Secret file (`app/config/redaction_settings.py:19-28`).

**Fail closed.**

- An input over `MAX_INPUT_CHARS` (4,000,000) raises `RedactionError`, and so does any error in
  the pipeline (`redactor.py:44`, `redactor.py:248-263`).
- `RedactingConnector` runs redaction in a thread under a timeout. On a timeout,
  `RedactionError`, a validation error or any other exception, the content is withheld. Only the
  reason is logged, and the failure sink records it (`safety/redaction/redacting_connector.py:209-224`).
- Connector error messages are redacted too, or replaced by an opaque type name
  (`redacting_connector.py:135-138`, `redacting_connector.py:227-235`).

**Model gateway assertion.**

- Before a model call, the prompt is re-scanned with the production detectors. A hit raises
  `UnredactedPromptError` (`backend/packages/llm/src/roottrail_llm/gateway/guarded_model_gateway.py:6`,
  `guarded_model_gateway.py:86-90`).

**Partial.** Detection is pattern-based. Known misses are documented in the code, for example
prose such as "password is correcthorse" (`secret_detectors.py:163`). See L-R1 in section 8.

### 3.2 Policy: read-only enforcement (C7)

**HTTP connectors.**

- `ReadOnlyGuard` refuses an empty host allow-list, because an empty list would allow SSRF
  (`safety/policy/read_only_guard.py:99-103`).
- It checks the host, a canonical path (no `..`, `//` or `\`, no non-canonical encoding), an
  optional base path, and a method plus path allow-list (`read_only_guard.py:109-127`).
- The rule sets are:
  - Prometheus: query, query_range, series and labels (`read_only_guard.py:52`)
  - Elasticsearch: `/{index}/_search` with no `_`-prefixed or hidden index, and `_cat/indices`
    (`read_only_guard.py:61`)
  - alert-source silences: GET only (`read_only_guard.py:67`)
- `ReadOnlyTransport` checks every request before it reaches the network and refuses redirects
  (`read_only_guard.py:149-163`).

**Partial for HTTP connectors.**

- The query string and request body are not inspected. Only allow-listed read endpoints are
  reachable, so this is acceptable, but the read-only property depends on those endpoints having
  no side effects.
- The port is not pinned; only the host is.

**Kubernetes.**

- `KubernetesCallGuard` allows only `get` and `list` on pods, events, the workload controllers,
  nodes and namespaces (`read_only_guard.py:172-200`).
- The RBAC matches: no secrets, no watch, exec or logs (`chart/templates/rbac.yaml:1-24`).
- The binding is cluster-wide or per listed namespace, chosen in values (`rbac.yaml:25`).

**Git.**

- `GitArgvGuard` allows these subcommands: fetch, log, show, diff, rev-parse and cat-file.
- It allows per-subcommand flags and refuses:
  - global options such as `-C`, `--git-dir` and `--work-tree`
  - revisions that contain `:`
  - absolute, `..` and leading-dash paths
  - non-`refs/` fetch refspecs
- References: `read_only_guard.py:203-322`.
- `show` and `cat-file` with a bare object id would bypass `GitScope.paths`. The connector only
  ever builds `log ... -- <paths>`
  (`backend/packages/connectors/src/roottrail_connectors/git/git_connector.py:323-335`), so the
  guard is defence in depth, not the path boundary.

**Policy decorator.**

- `PolicyEnforcingConnector` checks, in order: the kill switch, then scope and look-back, then the
  budget (tool call and deadline). It then runs the call under `asyncio.timeout`.
- A refusal is traced. A read-only violation is also audited as `EXTERNAL_CALL_BLOCKED`.
- References: `safety/policy/policy_enforcing_connector.py:1-11`, `policy_enforcing_connector.py:82`.
- `health_check` is passed through without the kill switch or budget
  (`policy_enforcing_connector.py:79-80`). It is a read-only probe, but it does reach the source.

**Architecture contracts.**

- `subprocess` may be imported only in `roottrail_connectors.git`.
- Vendor clients may be imported only in their connector.
- Model clients may be imported only in `roottrail_llm`.
- References: `pyproject.toml:286`, `pyproject.toml:250-268`, `pyproject.toml:319`.

### 3.3 Kill switch (R11, FR-017, FR-038)

- **Activation and release.** Activation or release writes the row and an audit event, then
  issues `NOTIFY roottrail_kill_switch`, delivered at commit
  (`safety/killswitch/kill_switch_service.py:16`, `kill_switch_service.py:122-147`).
- **Global row.** The global row always exists and cannot be deleted. A trigger guards it
  (`backend/packages/app/migrations/versions/0002_configuration.py:110-143`).
- **Listener.**
  - Each replica `LISTEN`s and re-reads the full state on every notify, with a 2 s poll as
    fallback.
  - Any failure marks the state failed and reconnects.
  - References: `safety/killswitch/kill_switch_listener.py:88-106`.
- **Fail closed.**
  - The state counts as `UNCONFIRMED` when it is older than `max-staleness` (default 6 s), when
    the last read failed, or when the clock goes backwards. `UNCONFIRMED` blocks like an active
    global switch.
  - Startup rejects a staleness of 10 s or more.
  - References: `safety/killswitch/kill_switch_state.py:1-11`, `kill_switch_state.py:62-63`,
    `kill_switch_state.py:93-96`.
- **Where it is checked:**
  - before every connector call (3.2)
  - in the model gateway
  - at dequeue and at intake
  - in `ChatWriteGuard` (5.3)
- **Who can change it.** The API endpoint requires OPERATOR plus the platform-operator group for
  the global switch (`app/api/kill_switch.py:120`; task T105).
- **Partial.** The database does not enforce this authority. See L6.

### 3.4 Budgets (R5)

- `BudgetLedger` books tokens reserve-then-settle. It keeps a verifier reserve and a report
  reserve back from the early phases, and it bounds wall-clock time per call by the remaining
  deadline (`safety/budget/budget_ledger.py:6-16`, `budget_ledger.py:114-134`).
- Exhaustion raises `BudgetExhausted` (`budget_ledger.py:34`).

### 3.5 Trace and audit integrity (R10, FR-035)

**Hash chain.**

- Each row stores `hash = sha256(prev_hash || canonical_json(row))`, starting from a genesis hash
  (`safety/trace/hash_chain.py:1-4`, `hash_chain.py:100-103`).
- `ChainVerifier` checks the links and the hashes (`safety/trace/chain_verifier.py:36-107`).

**Append-only at the database.**

- `UPDATE`, `DELETE` and `TRUNCATE` are revoked from `roottrail_app` on `trace_step`,
  `evidence_item` and `audit_event`. A shared trigger is a second guard.
- References: `backend/packages/app/migrations/versions/0004_trace_evidence.py:140`,
  `0005_audit_event.py:80`.

**Audit payloads.**

- Payloads are closed, typed models (`extra="forbid"`) and carry no free text
  (`safety/trace/audit_events.py:1-5`).
- The trace and audit stores run a content scrubber
  (`safety/trace/trace_step_store.py:66-90`, `safety/trace/audit_event_store.py:46-61`).

**Audit floods.** `AuditFloodLimiter` bounds rejection audits (`safety/trace/audit_flood_limiter.py`).

**Partial.** The SHA-256 chain is unkeyed and has no anchor outside the database (OI-S11). A role
with write access to the tables could rebuild a consistent chain. Those roles are the migrator,
the retention role for purges, and a superuser.

### 3.6 Logs and spans (T008, T051)

**Logs.**

- `RedactingProcessor` redacts the message, the exception and known metadata fields. It drops
  free text in unknown fields and lists only their names. The key is random per process.
- References: `app/observability/logging.py:1-15`, `logging.py:89-120`.

**Spans.**

- `ContentFreeSpanExporter` keeps only allow-listed attribute keys. It drops exception messages,
  stack traces, status descriptions and link attributes
  (`app/observability/telemetry.py:6-11`, `telemetry.py:88-136`).

**Partial.**

- Span names are not filtered. The two custom span names are constants
  (`backend/packages/investigation/src/roottrail_investigation/pipeline/investigation_pipeline.py:281`,
  `guarded_model_gateway.py:194`).
- The instrumentation names spans with route templates and DB operation names.
- The end-to-end leak test is T186 (section 7).

---

## 4. Connector credential handling

### 4.1 Storage and loading (R14a)

- Credentials other than the database URLs are files, mounted read-only at
  `/var/run/secrets/roottrail/<purpose>/<key>` (`specs/001-investigate-mvp/research.md:819-866`).
- Each connector reads its Secret from `connector-<name>`, which is its `connection_ref`
  (`app/wiring/connector_wiring.py:209-224`).
- A missing or empty secret fails the build of that connection (`connector_wiring.py:92-102`).
- Values are `SecretStr`. HTTP authorization is built at call time
  (`connector_wiring.py:245-253`).
- The database stores only `connection_ref`, never a credential (`docs/hld/HLD.md:833`).
- Database URLs are built in the pod spec by Kubernetes `$(VAR)` expansion from the role Secret,
  so the password is never in values (`chart/templates/_helpers.tpl:102-112`).

### 4.2 Where credentials are mounted (P15, P18)

**`roottrail-api`.**

- It mounts these Secrets: OIDC client secret, webhook tokens, callback HMAC key, redaction HMAC
  key, and the Mattermost bot token (`chart/templates/api-deployment.yaml:15-19`).
- It has no connector or vLLM Secret.
- Its ServiceAccount token is not mounted (`api-deployment.yaml:26`, `api-deployment.yaml:83`).
- Its only Mattermost client is the `CALLBACK_ONLY` one (5.3).

**`roottrail-worker`.**

- It mounts the redaction and callback HMAC keys, the Mattermost token, the vLLM keys and each
  connector Secret (`chart/templates/worker-deployment.yaml:11-15`).
- It uses ServiceAccount `roottrail-reader`, with its token mounted
  (`worker-deployment.yaml:67-68`).

**Jobs.**

- Each Job has its own ServiceAccount, no token, and only the Secrets it needs
  (`chart/templates/_job-defaults.tpl`).
- Eval, release gate and memory promotion also get the vLLM keys
  (`chart/templates/memory-promotion-cronjob.yaml:15-17`). This is a second holder of model
  credentials besides the worker. It is intended (R17, R22).

**Tests.** `backend/packages/app/tests/architecture/test_api_has_no_outbound_clients.py:83`,
`:95` and `:165` check that the API imports and builds no outbound client.

### 4.3 The git subprocess wrapper

`backend/packages/connectors/src/roottrail_connectors/git/git_cli.py`:

**Before running anything.**

- The injected `GitArgvGuard` checks the argv, and the wrapper adds its own metacharacter, NUL
  and newline check (`git_cli.py:5-7`, `git_cli.py:137-139`, `git_cli.py:165`).

**How git runs.**

- A fixed argv, no shell, `cwd` set to the bare mirror, stdin closed (`git_cli.py:8`,
  `git_cli.py:180-183`).

**Environment.**

- The environment is minimal; only a short pass-through list is kept from the pod
  (`git_cli.py:66-78`, `git_cli.py:217`).
- Git is configured with:
  - `GIT_CONFIG_NOSYSTEM=1`
  - an empty global config
  - `GIT_TERMINAL_PROMPT=0`
  - `GIT_ASKPASS` empty
  - a `GIT_ALLOW_PROTOCOL` allow-list
  - an empty hooks directory
  - credential helpers, fsmonitor and auto-gc disabled
- References: `git_cli.py:219-256`.

**Credentials.**

- The HTTP token travels as an `http.extraHeader: Authorization: Basic ...` entry in
  `GIT_CONFIG_KEY_n` and `GIT_CONFIG_VALUE_n` environment variables, never on the command line
  (`git_cli.py:18-21`; `git_connector.py:280-291`).

**Bounds.** A timeout and an output cap apply. On a timeout, a cancellation or an exceeded cap,
the process tree is killed (`git_cli.py:199-209`, `git_cli.py:301-323`).

**Output.** Commit authors are truncated in tool output (`git_connector.py:470-472`).
Pseudonymisation is applied by `RedactingConnector`.

**Partial.**

- The token is in the git process environment. Any process in the worker container with the same
  UID can read it from `/proc/<pid>/environ`. That process could only be the worker itself.
- The bare mirror sits under `/tmp`, an `emptyDir` with a 1 GiB limit
  (`connector_wiring.py:387-412`, `worker-deployment.yaml:131-134`).
- The mirror is ephemeral and pod-local, but it holds unredacted repository content (OI-S3). Its
  encryption depends on S2.

---

## 5. Callback signing, chat writes and webhook intake

### 5.1 Signed contexts (FR-039, R13)

`backend/packages/delivery/src/roottrail_delivery/mattermost/callback_signer.py`:

- **Two context kinds, each HMAC-SHA256 with its own domain separator**, so one kind can never
  verify as the other (`callback_signer.py:1-19`, `callback_signer.py:59`,
  `callback_signer.py:113-117`):
  - opener: `roottrail-opener-v1`, valid 30 days, no nonce
  - state-changing: `roottrail-callback-v1`, bound to the user, with a nonce, valid 10 minutes
- **Comparison** is constant time (`callback_signer.py:236`).
- **Strict parsing.** Malformed contexts and out-of-range `exp` values are rejected
  (`callback_signer.py:126-153`).
- **Key rotation (L9).** The previous key is accepted until `previous_not_after`
  (`callback_signer.py:14-18`).

### 5.2 Single use (anti-replay)

- A nonce is consumed by one atomic `UPDATE ... WHERE used_at IS NULL` that also matches the
  investigation, action, user and expiry
  (`backend/packages/delivery/src/roottrail_delivery/mattermost/nonce_store.py:1-8`,
  `nonce_store.py:29-31`).
- The database lets the app update only `used_at` and `used_by`, and never delete
  (`backend/packages/app/migrations/versions/0007b_callback_nonce_hardening.py:27-28`).
- Callback handlers are rate limited by `KeyedRateLimiter` (`app/api/mattermost.py:207`).

### 5.3 Chat write guard

- `ChatWriteGuard.authorize` sees every Mattermost request, with the exact body
  (`backend/packages/delivery/src/roottrail_delivery/mattermost/mattermost_client.py:139`).
- It allows only the listed method and path pairs (`safety/policy/chat_write_guard.py:66-71`).
- It pins the target channel (`chat_write_guard.py:182-214`).
- It audits denials (`chat_write_guard.py:220-248`).
- In the API, `MattermostCallbackClient` uses the `CALLBACK_ONLY` profile. That allows user
  lookup, dialog open and ephemeral posts only (`chat_write_guard.py:75-78`;
  `backend/packages/delivery/src/roottrail_delivery/mattermost/callback_client.py:1-10`).

### 5.4 Intake webhooks (FR-041, R4)

**`WebhookGuard.authorise`** (`app/security/webhook_guard.py:1-23`, `webhook_guard.py:242-294`):

1. The source must be known.
2. The caller address must be in the source's `allowed-cidrs`. `X-Forwarded-For` is trusted only
   from the trusted proxy CIDRs.
3. The bearer token is compared in constant time against a dummy when unknown.

- Every failure gets the same 401, so source names cannot be enumerated (L3).
- Rejection audits are bounded (M2).

**Rate limits.**

- Per-source token bucket (`app/security/source_rate_limiter.py:60`).
- Per-service hourly cap, which gives `CAPPED`
  (`backend/packages/investigation/src/roottrail_investigation/intake/alert_intake_service.py:22`).

**Partial.**

- The rate-limit buckets are per replica, so the effective limit is the limit times the replica
  count (`source_rate_limiter.py:9-12`, FU-1).
- A source without `allowed-cidrs` is accepted only in local and test profiles.

---

## 6. Phases 4-9 additions

### 6.1 Assist-gate waiver (FR-045, P14, P19)

- **Dual approval.** `ApproverGroups` requires one approval from each configured group, by
  different users. It refuses non-approvers, the same user twice, and the same group twice
  (`backend/packages/domain/src/roottrail_domain/dual_approval.py:70-118`).
- **Reuse.** The same rules serve:
  - the assist-gate waiver (`app/api/services.py:1027`)
  - the memory-batch waiver (`app/api/admin/memory_batches.py:398`)
  - the release-gate waiver (`app/api/admin/benchmark_runs.py:427`)
- **Expiry.** An `ACTIVE` waiver past `expires_at` becomes `EXPIRED`. The gate is then
  re-evaluated, and the service falls back to `SHADOW` in the same transaction. A pending waiver
  is cancelled after the timeout. Both are audited.
  (`backend/packages/investigation/src/roottrail_investigation/catalog/assist_waiver_expiry_task.py:1-12`)
- **Table grants.** `UPDATE`, `DELETE` and `TRUNCATE` are revoked on `assist_gate_waiver`, with
  column-level `UPDATE` granted back for the state fields
  (`backend/packages/app/migrations/versions/0012_assist_gate_waiver.py:110-113`).
- **Partial.** The approval check is in the application. See L6b.

### 6.2 Historical import redaction (FR-033, R6)

- **Upload checks.**
  - The upload is read in bounded chunks. Size, entry count and manifest are checked before
    anything is stored (`app/api/admin/imports.py:1-9`).
  - The limits are 100 MiB per bundle, 10,000 entries, 50 MiB per entry and 500 MiB expanded
    (`backend/packages/knowledge/src/roottrail_knowledge/importer/bundle_reader.py:38-43`).
  - The import itself is capped at 50,000 records
    (`backend/packages/knowledge/src/roottrail_knowledge/importer/import_validator.py:51`).
- **Redaction.** Every text field and attachment is redacted before persistence or embedding,
  with the source key as scope
  (`backend/packages/knowledge/src/roottrail_knowledge/importer/incident_redactor.py:1-9`).
- **Re-scan.** The memory signature is re-scanned before it leaves the process
  (`backend/packages/knowledge/src/roottrail_knowledge/importer/importer.py:349`).
- **Partial.** The raw, unredacted bundle sits in `import_run.bundle` until the run ends, when it
  is set to NULL (`backend/packages/knowledge/src/roottrail_knowledge/importer/import_store.py:87`).
  Until then, and in WAL and in base backups for 35 days, unredacted content exists in the
  database. This narrows OI-S5 but does not close it.

### 6.3 Memory and the promotion gate (FR-042, R22)

- **Memory entries** are built from redacted content, with the investigation as scope
  (`backend/packages/knowledge/src/roottrail_knowledge/memory/entry_builder.py:1-6`).
- **Embedding** re-scans for redaction and respects the kill switch
  (`backend/packages/knowledge/src/roottrail_knowledge/memory/memory_embedding_task.py:10`).
- **Promotion.**
  - A batch is promoted only if the paired benchmark shows no regression beyond the tolerance.
  - A regressed batch can be promoted only through the dual-approval waiver.
  - References: `backend/packages/knowledge/src/roottrail_knowledge/benchmark/memory_promotion_service.py:1-30`.
- **Release-gate waiver.** Same rules
  (`backend/packages/knowledge/src/roottrail_knowledge/benchmark/benchmark_run_waiver.py:1-10`).
  Each approval is audited as `BENCHMARK_GATE_WAIVER_APPROVED`
  (`backend/packages/app/migrations/versions/0015_benchmark_gate_waiver_audit.py`).
- **Partial.** The gate is enforced in the application only. See L6b.

### 6.4 The MCP surface (P15, R18; re-reviewed after T181/T181a)

**Routing.**
- `/mcp` is mounted in the API (`app/api_main.py:447`) and served by `McpRoute` / `McpEndpoint`
  (`app/mcp/server.py:345-357`, `:143-232`).
- The chart routes it only through the internal Ingress (`chart/templates/ingress-internal.yaml:14`).
  The render test is `chart/tests/assert_render.py:164-180`.
- `roottrail.mcp.enabled: false` removes it: the API answers 404 (`app/mcp/server.py:352-356`).

**Authentication** (`app/mcp/server.py:206-232`, `app/security/oidc.py:290-343`).
- The caller must send `Authorization: Bearer`. A missing or invalid token gets 401 with
  `WWW-Authenticate` (`server.py:210-222`, `:337-342`).
- An unreachable IdP gets 503, never a pass (`server.py:223-226`).
- The token is a JWT verified against the IdP JWKS with the configured (asymmetric) algorithms
  only (`oidc.py:330-343`). It is checked for:
  - `iss` exact
  - `aud` in `roottrail.mcp.audiences`
  - `sub` and `exp`, with the clock-skew leeway (`oidc.py:305-316`)
- ID tokens are refused: `typ` = `ID`, or any `nonce` claim (`oidc.py:321-325`). That check only
  recognises Keycloak-style ID tokens. The control that holds for any IdP is the audience:
  - In pilot, `mcp_audience_rule` refuses to start when `audiences` is empty
    (`app/config/safety_config_validator.py:224-237`).
  - So the BFF client id, which is the ID tokens' audience, is accepted only in local/test
    (`app/config/mcp_settings.py:15-18`, `oidc.py:305`).
- The JWKS is cached. It is refetched only for an unknown `kid`, at most once per 60 s
  (`oidc.py:39-40`, `:330-343`). Forged tokens cannot make the API hammer the IdP.
- The OPERATOR role is taken from the token's group claim; without it, 403 (`server.py:227-232`).
- Session cookies are stripped before the MCP handler runs, so a browser session can never drive
  `/mcp` (`server.py:198-204`).

**The API only enqueues** (P15).
- `tools/call` checks exactly one of `investigationId` / `serviceKey` (`server.py:272-277`).
- It resolves the service and enforces per-service visibility (FR-040). An unknown or invisible
  target gives `ACCESS_DENIED`, without saying which (`server.py:278-293`).
- It validates the arguments against the tool's input model and rebuilds the SPI query
  (`server.py:294-305`).
- It then enqueues an `MCP_TOOL_CALL` `worker_call` and waits at most
  `roottrail.worker-call.mcp-timeout` (`server.py:255-267`, `:306-314`).
- The API holds no connector registry or credentials (`server.py:28`; architecture test
  `tests/architecture/test_api_has_no_outbound_clients.py`).
- Only the seven read-only tool definitions are published (`server.py:115-122`).

**The worker executes** (`app/mcp/tool_executor.py:108-166`; registered at
`app/worker/runtime.py:198`):
1. The kill switch, global or per service, failing closed, gives `KILL_SWITCH_ACTIVE`
   (`tool_executor.py:112-115`). Disabled services (`enabled=false`) can still be queried by their
   owners, as the contract says (`contracts/mcp-tools.md:51-52`); `_service` loads the record
   whether it is enabled or not (`tool_executor.py:170-173`). The kill switch still applies.
2. The arguments are re-validated against the same tool definition. The look-back is capped at
   the smaller of `roottrail.mcp.telemetry-window` and the service's own cap. The connection must
   be in the service scope and configured in this worker; otherwise `POLICY_DENIED`
   (`tool_executor.py:122-136`, `:142-143`).
3. Budget (`tool_executor.py:177-273`):
   - A call with `investigationId` is charged to the investigation's ledger, rebuilt from
     `budget_snapshot`, `usage.tool_calls` and the MCP calls already charged
     (`tool_executor.py:220-273`).
   - A call with `serviceKey` uses the ad-hoc budget: `roottrail.mcp.adhoc-max-tool-calls` (20)
     per caller and service in `roottrail.mcp.adhoc-window` (10 min). The calls are counted from
     `worker_call` rows, ranked by `(started_at, id)`, so the count holds across replicas
     (`tool_executor.py:184-218`).
   - Refused calls (`BUDGET_EXHAUSTED`, `KILL_SWITCH_ACTIVE`) do not count (`tool_executor.py:76`).
4. The call runs through the same decorated connector as investigations,
   `PolicyEnforcingConnector → TracingConnector → RedactingConnector`
   (`tool_executor.py:141`, `:151-157`). Scope and read-only refusals map to `POLICY_DENIED`.
5. The result is redacted by `RedactingConnector` and capped. The worker-call executor's
   `ResultSanitizer` redacts it once more and fails closed (`app/workercall/executor.py:337-387`).
   The row is deleted `roottrail.worker-call.retention-hours` (24 h) after completion.

**Trace and audit.**
- An investigation-charged call appends `TOOL_CALL` / `TOOL_RESULT` steps to that investigation's
  chain in phase `CONTROL`. Concurrent appends with the running pipeline serialise on the
  investigation row (`safety/trace/trace_step_store.py:4`, `:29`).
- An ad-hoc call writes **no `trace_step`**:
  - `AdHocTraceRouter` drops its steps and stores its `EXTERNAL_CALL` / `EXTERNAL_CALL_BLOCKED`
    audit events with `investigation_id` null (`app/workercall/adhoc_trace.py:57-138`).
  - It is wired around the worker's trace writer at `app/wiring/investigation_wiring.py:187-188`.
  - The call's record is the `worker_call` row plus those audit events.
- **Audit actor.** Every MCP call, ad hoc or investigation-charged, runs inside `mcp_call`
  (`app/mcp/tool_executor.py:162`), so its `EXTERNAL_CALL` / `EXTERNAL_CALL_BLOCKED` audit events
  record the MCP caller (the SSO subject, `WorkerCall.requested_by`) as `actor` with
  `actor_role` `OPERATOR`, not `system` (fixed after the T188 kind smoke test;
  `app/workercall/adhoc_trace.py:129-138`). The context is task-local, so the running pipeline's
  own audit events keep their actor. Test: `tests/integration/mcp/test_mcp_endpoint.py`
  (`external_calls_by`).
- **Budget visibility is one-way** (`contracts/mcp-tools.md:86-91`). An MCP call sees what the
  investigation has spent. The running investigation's in-memory ledger does not see MCP calls
  made during the run, so the two together can exceed the investigation's tool-call budget by
  the number of such MCP calls. Only operators can make them.

**Residual risks** (section 8, L-R7):
- the ad-hoc budget race between replicas
- JWKS revocation lag, now bounded by `jwks-max-age` (1 h default; L-R7b fixed)
- the pilot audience placeholder
- the budget is per caller *and service*: an operator who sees many services gets 20 ad-hoc calls
  per service per window
- no request-rate limit on `/mcp` itself beyond authentication and the budget; each accepted call
  holds an API request for up to `mcp-timeout`

**Tests:** `backend/packages/app/tests/integration/mcp/test_mcp_endpoint.py`,
`backend/packages/app/tests/mcp/test_mcp_units.py`, and `chart/tests/assert_render.py:164`.

---

## 7. Phase 10 (this lane)

**Sampled content audit (T186a, plan P16, R26).**

- **Grants.** Revision `backend/packages/app/migrations/versions/0018_content_audit_grants.py`
  gives `roottrail_auditor` `USAGE` on the schema and `SELECT` on exactly the seven audited tables
  (`0018_content_audit_grants.py:37-40`). It adds no default privileges, so a new table is never
  readable implicitly. Integration tests prove that `INSERT`, `UPDATE` and `DELETE` as the auditor
  fail, and that unaudited tables (`service`, `audit_event`, `kill_switch`, `alembic_version`)
  stay unreadable (`backend/packages/app/tests/integration/db/test_migrations.py`).
- **Job.** `roottrail-worker job content-audit [--scope all|import]` is `app/jobs/content_audit.py`.
  - It reads only `ROOTTRAIL__DB__AUDITOR_URL` (`app/jobs/content_audit.py:331`).
  - It refuses to run (exit 2) when the connected role is a superuser, can create objects in the
    schema, or can `INSERT`/`UPDATE`/`DELETE`/`TRUNCATE` any audited table
    (`app/jobs/content_audit.py:196`).
  - It samples inside one `REPEATABLE READ, READ ONLY` transaction and rolls it back
    (`app/jobs/content_audit.py:244`, `:256`).
- **Detectors.** It scans with the production detectors (`prod.*`) and an independently written
  rule set, `app/jobs/content_audit_rules.py` (`ind.*`). The independent set shares no pattern with
  `safety/redaction/`.
- **Report.** The report lists counts, table, row id, column and detector id only. A test
  asserts that seeded canaries never appear in it. Exit codes: 1 on a finding, 2 when the audit
  cannot run. On exit 2, stderr names only the exception type, because driver messages can quote
  data.
- **CronJobs.**
  - `chart/templates/content-audit-cronjob.yaml` renders `roottrail-content-audit` (`--scope all`,
    monthly) and the suspended `roottrail-content-audit-import` (`--scope import`, run by hand
    before shadow mode).
  - They have their own ServiceAccount without a token or RBAC, and only the `roottrail-db-auditor`
    Secret, no other env or ConfigMap.
  - Egress is Postgres only (`chart/templates/networkpolicy.yaml:141-160`).
  - Render assertions: `chart/tests/assert_render.py` `test_phase10_content_audit_*`.
- **Runbook.** `docs/runbooks/secret-pii-audit.md` covers cadence, reviewer, escalation and purge
  steps.
- **Limits.** It is a sample, not proof of absence. Both catalogues are pattern-based (L-R1).

**Log and span leak test (T186).** `backend/packages/app/tests/safety/test_log_redaction.py`:

- **Setup.** It runs the production log pipeline (`configure_logging`, JSON at DEBUG) and the
  production `ContentFreeSpanExporter` on the global tracer provider.
- **Paths driven, with canaries built at run time:**
  - the log/span boundary directly: every `LOG_FIELDS` key, exceptions, stdlib extras, and
    disallowed span attributes, events and status
  - webhook intake, including a rejected bearer token and a malformed body, with FastAPI and
    SQLAlchemy instrumentation
  - the full pipeline through the worker runtime, with fixture connectors and a fake model (the
    T068 harness)
  - the historical import (API upload and `ImportRunner`)
  - grading
- **Assertions.** No canary appears in the JSON log text or in any exported span. RootTrail-owned
  spans (`roottrail_*` instrumentation scopes) hold none even before the export filter.
- **Result.** No leak was found. Span names are not filtered by `content_free`. Today they are
  constants or route templates; the test checks the exported names as well.

## 8. Known limitations and residual risks

| ID | Limitation | Evidence | Mitigation / status |
|---|---|---|---|
| **L6** | **The worker's DB role can write `kill_switch`.** `roottrail_app` gets `SELECT, INSERT, UPDATE, DELETE` on every table by default privileges, and `kill_switch` revokes nothing. The API, the worker and the eval, release-gate and memory-promotion Jobs all use `roottrail_app`. A compromised worker could release the global switch without the audit event the API writes. | `backend/packages/app/migrations/versions/0001_baseline.py:38-41`; `0002_configuration.py:110-143` (only the GLOBAL row's delete is blocked); `chart/templates/worker-deployment.yaml:97` and the Job templates use role `app` | Open. Options: a separate API role holding `kill_switch` write, with the worker on SELECT only; or a trigger that writes the audit row; plus alerting on `KILL_SWITCH_RELEASED`. Fail-closed reads are unaffected. |
| L6b | Same root cause for other safety state. `roottrail_app` can update `service` (posting mode), `assist_gate_waiver` state columns, and `memory_promotion_batch` and `incident_memory_entry` status. So dual approval and the promotion gate are application controls, not database controls. | `0012_assist_gate_waiver.py:110-113`; `0009_grade_memory.py:148`, `0009_grade_memory.py:263-266` | Open. The audit trail (append-only, hash-chained) makes misuse detectable, not impossible. Related: OI-S12. |
| L-R1 | Redaction is pattern-based. Free-form secrets in prose can be missed ("password is correcthorse"). Locale national IDs are found only when enabled per service. | `secret_detectors.py:157-175`; `redaction_profile.py` | Accepted with compensation: the entropy detector, the gateway assertion, and the sampled content audit with an independent rule set (T186a). |
| L-R2 | Hash chains have no anchor outside the database. | `hash_chain.py:100-103`; HLD OI-S11 | Open (deferred in R10/R16). |
| L-R3 | No TLS in transit or encryption at rest decided yet. Postgres URLs carry no TLS parameters until `database.urlParams` is set. | `tasks.md` T190a; plan risk 12; `research.md:847-849` | **Blocks sign-off (S2).** |
| L-R4 | Unredacted content exists in the git mirror (`/tmp` emptyDir) and in `import_run.bundle` until the import run ends, including WAL and backups. | 4.3, 6.2 | Partial: OI-S3 and OI-S5. |
| L-R5 | Webhook rate limits are per replica. | `source_rate_limiter.py:9-12` | Accepted for the pilot (FU-1). |
| L-R6 | The git token is in the git process environment. | `git_cli.py:248-253` | Accepted: only the worker's own UID can read it. |
| L-R7 | `/mcp` residual risks: (a) the ad-hoc budget can admit about one call over 20 when two replicas claim at once. The rank is computed from committed `worker_call` rows, and a claim whose transaction started earlier but commits later is not yet visible. (b) The JWKS is refetched only for an unknown `kid`, at most once per 60 s, so a new key is accepted only after that window. **Fixed:** an IdP key revoked *without* a new `kid` used to stay trusted until a restart; the cached JWKS now expires after `roottrail.security.oidc.jwks-max-age` (default 1 h, 5 min–24 h) and is refetched on the next validation; a failed refetch keeps the old keys at most 5 min past the max age (warning logged, retries throttled to one per 60 s), then validation fails closed. (c) `values-pilot.yaml:39` holds the placeholder audience `REPLACE-ME-roottrail-mcp-audience`. It passes the start-up rule but matches no real token (fails closed: /mcp unusable, not open). (d) The ID-token refusal recognises only `typ: ID` or `nonce`; other IdPs rely on the audience separation. (e) Budget visibility is one-way, and the ad-hoc budget is per service. | `tool_executor.py:184-207`; `oidc.py:373-386` (kid refresh), `oidc.py:201-234` and `security_settings.py:43-49` (JWKS max age, fixed); `values-pilot.yaml:35-39`; `oidc.py:321-325`; 6.4 | (a) accepted, bounded by replicas; (b) fixed (max age; tests `tests/mcp/test_mcp_units.py::test_a_key_revoked_without_a_new_kid_is_dropped_after_the_max_age`, `::test_a_failed_refetch_keeps_the_keys_for_a_grace_period_then_fails_closed`); the 60 s window for new keys is accepted; (c) must be replaced at deploy (pilot checklist); (d) accepted while pilot audiences are required; (e) accepted. Agent token lifecycle (OI-S15) stays with the IdP. |
| L-R8 | Locally, the init script does not create `roottrail_auditor` yet (T014a is open). The content audit cannot run against the local compose stack. Testcontainers creates the role (`app/testing/postgres.py:42`). | `tasks.md` T014a | Open (T014a). |
| L-R9 | `ReadOnlyGuard` does not inspect query strings or bodies, or pin the port. | `read_only_guard.py:109-127` | Accepted: only read endpoints are allow-listed. |
| L-R10 | `PolicyEnforcingConnector.health_check` bypasses the kill switch and budget. | `policy_enforcing_connector.py:79-80` | Low; read-only probe. Consider gating it on the kill switch. |
| L-R11 | Secret rotation is defined only for the redaction key and the callback HMAC key. Session lifetime is not specified. | OI-S6, OI-S7 | Open. |
| L-R12 | The shared vLLM platform is outside RootTrail's control (prompt logging, isolation). | OI-S8 | Open; agree with the platform team. |
| L-R13 | No targeted purge of a leaked value. `roottrail-worker job retention` purges by age only, and the trace, evidence and audit tables are append-only for every application role. A content-audit finding is purged by a manual DBA change, which breaks that investigation's hash-chain verification. | `app/jobs/retention.py:1-30`; `docs/runbooks/secret-pii-audit.md` step 3 | Open. Decide on a reviewed purge procedure or tool (with a chain re-anchor note) before the pilot. |

---

## 9. How to verify each control

| Control | Tests |
|---|---|
| Redaction catalogue, properties, fail closed | `backend/packages/safety/tests/redaction/test_redactor_corpus.py`, `test_redactor_properties.py`, `test_redaction_fail_closed.py`, `test_redacting_connector_recorded.py`, `test_redactor_review_findings.py` |
| Import redaction | `backend/packages/knowledge/tests/importer/test_incident_redaction.py`, `backend/packages/app/tests/integration/importer/test_historical_import.py` |
| Read-only guards, chat guard, policy decorator | `backend/packages/safety/tests/policy/test_read_only_guard.py`, `test_chat_write_guard.py`, `test_policy_enforcing_connector.py` |
| Git wrapper | `backend/packages/connectors/tests/git/test_git_connector_contract.py`, `test_git_event_loops.py` |
| Kill switch | `backend/packages/safety/tests/killswitch/test_kill_switch_state.py`; `backend/packages/app/tests/safety/test_kill_switch_latency.py`, `test_kill_switch_fail_closed.py`, `test_kill_switch_under_audit_flood.py` |
| Budget | `backend/packages/safety/tests/budget/test_budget_ledger.py` |
| Hash chain, audit content rule | `backend/packages/safety/tests/trace/test_hash_chain.py`, `test_audit_event_content_rule.py`, `test_audit_flood_limiter.py`; `backend/packages/app/tests/safety/test_read_only_audit.py` |
| Callback signing and anti-replay | `backend/packages/delivery/tests/mattermost/test_callback_signer.py`, `test_callback_client.py`; `backend/packages/app/tests/safety/test_mattermost_callback_anti_replay.py` |
| Webhook hardening | `backend/packages/app/tests/security/test_webhook_guard.py`; `backend/packages/app/tests/safety/test_webhook_hardening.py` |
| Per-service access | `backend/packages/app/tests/safety/test_per_service_access.py` |
| P15 (API has no outbound clients) | `backend/packages/app/tests/architecture/test_api_has_no_outbound_clients.py` |
| Waivers and promotion | `backend/packages/app/tests/integration/delivery/test_assist_gate_waiver.py`, `backend/packages/app/tests/test_assist_waiver_expiry_job.py`, `backend/packages/app/tests/integration/memory/test_memory_promotion.py` |
| Worker-call queue | `backend/packages/app/tests/integration/workercall/test_worker_call.py` |
| Logs and spans | `backend/packages/app/tests/observability/test_logging.py`, `test_telemetry.py`; T186 `backend/packages/app/tests/safety/test_log_redaction.py` |
| DB grants (append-only, auditor SELECT-only) | `backend/packages/app/tests/integration/db/test_migrations.py`, `test_grade_memory_migration.py`; T186a `backend/packages/app/tests/integration/audit/test_content_audit.py` |
| Helm (secret placement, ingress split, no inline secrets) | `deploy/charts/roottrail/tests/assert_render.py`; the kind smoke test T188 |
| Import boundaries | `uv run python -m poethepoet check` (import-linter contracts in `pyproject.toml:203-430`) |

Run everything with `uv run python -m poethepoet check`. The integration tests need Docker.

---

## 10. Review checklist and sign-off

| # | Item | Result | Notes |
|---|---|---|---|
| 1 | Redaction pipeline: catalogue coverage, fail-closed paths, pseudonymisation key handling (3.1) | _ | |
| 2 | Read-only enforcement: HTTP, Kubernetes, git (3.2, 4.3) | _ | |
| 3 | Kill switch: latency, fail closed, authority (3.3, L6) | _ | |
| 4 | Budgets (3.4) | _ | |
| 5 | Trace and audit immutability, anchoring (3.5, L-R2) | _ | |
| 6 | Log and span content (3.6, T186) | _ | |
| 7 | Credential placement and loading (4.1, 4.2) | _ | |
| 8 | Callback signing, nonce, chat guard (5.1-5.3) | _ | |
| 9 | Intake webhook hardening (5.4) | _ | |
| 10 | Waivers, import, promotion gate (6.1-6.3, L6b) | _ | |
| 11 | MCP surface (6.4, L-R7): internal Ingress only, access-token audience, operator role, worker-side execution, ad-hoc budget and trace handling; pilot audience replaced | _ | Re-reviewed after T181/T181a |
| 12 | Content audit role and CronJob (7) | _ | |
| 13 | Accept, mitigate or reject each limitation in section 8 | _ | |
| 14 | **Open item S2:** TLS in transit and encryption at rest decided, then implemented (T190a) | _ | Blocks sign-off |

| Role | Name | Decision | Date |
|---|---|---|---|
| Security and risk partner | _ | _approve / approve with conditions / reject_ | _ |
| Tech lead | _ | _ | _ |
| Product lead | _ | _ | _ |
