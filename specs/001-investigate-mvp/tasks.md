---

description: "Task list for RootTrail Investigate MVP (001-investigate-mvp)"
---

# Tasks: RootTrail Investigate MVP

**Input**: Design documents from `/specs/001-investigate-mvp/`

**Prerequisites**: plan.md (required), spec.md (user stories), research.md (R1-R21), data-model.md,
contracts/ (openapi.yaml, connector-spi.md, chat-delivery-spi.md, agent-structured-outputs.md,
mcp-tools.md, historical-incident-import.v1.schema.json), quickstart.md (V1-V18)

**Tests**: Included. The constitution (Engineering Standards, Testing) requires connector contract
tests, Testcontainers integration tests, safety tests on every change and the evaluation harness for
RCA changes; the plan adds ArchUnit boundary rules (R21). Within each story, tests are written first
and must fail before implementation.

**Docker**: Docker is not yet installed on the dev machine (quickstart §1). Tasks marked
**(needs Docker)** use Testcontainers, the local compose stack or kind; they are still listed and
are blocked only until Docker Desktop + WSL 2 is installed (T001).

**Organization**: Tasks are grouped by user story (spec.md priorities: US1 P1, US7 P1, US2 P2, US3
P2, US4 P2, US5 P3, US6 P3) so each story can be implemented and tested independently.

## Format: `[ID] [P?] [Story] Description`

- **[P]**: Can run in parallel (different files, no dependencies on incomplete tasks)
- **[Story]**: Which user story this task belongs to (US1-US7)
- Paths follow plan.md "Project Structure": `api/<module>/src/{main,test,testFixtures}/java/com/roottrail/<module>/<package>/`
  for the 8 Gradle modules (`domain`, `connectors`, `safety`, `llm`, `investigation`, `knowledge`,
  `delivery`, `app`), plus `ui/`, `deploy/`, `eval/`
- Flyway versions are pre-assigned per phase to avoid collisions in parallel work (V1-V6
  foundational, V7 US7, V8-V9 US3, V10-V11 US6); all scripts live in
  `api/app/src/main/resources/db/migration/`

---

## Phase 1: Setup (Shared Infrastructure)

**Purpose**: Repository, build and tooling initialisation

- [ ] T001 Install Docker Desktop with WSL 2 on the dev machine and verify `docker info` and a Testcontainers smoke run; record the prerequisite in README.md (quickstart §1)
- [ ] T002 Create the monorepo skeleton per plan.md (`api/`, `ui/`, `deploy/`, `eval/`, `docs/adr/`) with root `.gitignore`, `.gitattributes` (LF for `*.sh`, `gradlew`) and `.editorconfig` at repo root
- [ ] T003 Generate the Gradle wrapper and `api/settings.gradle.kts` declaring the 8 modules (`domain`, `connectors`, `safety`, `llm`, `investigation`, `knowledge`, `delivery`, `app`) and `includeBuild("build-logic")`
- [ ] T004 Create the version catalog `api/gradle/libs.versions.toml` (Spring Boot 3.5.x, Spring AI 1.1.x, Flyway, pgvector JDBC, fabric8, JGit, Jackson, networknt json-schema-validator, Micrometer OTel bridge + OTLP, logstash encoder, Testcontainers, WireMock, ArchUnit, jqwik, AssertJ, Spotless, Error Prone)
- [ ] T005 Create convention plugins in `api/build-logic/src/main/kotlin/` (`roottrail.java-conventions.gradle.kts` with Java 21 toolchain, Spotless and Error Prone; `roottrail.spring-conventions.gradle.kts`; `roottrail.test-conventions.gradle.kts` with JUnit 5 and an `integrationTest` tag for Docker-based tests)
- [ ] T006 [P] Create per-module build files `api/{domain,connectors,safety,llm,investigation,knowledge,delivery,app}/build.gradle.kts` with the dependency direction from plan.md (`domain` without Spring; `connectors` → `domain` with a `testFixtures` source set; `safety` → `connectors`, `domain`; `llm` → `safety`, `domain`; `investigation` → `llm`, `safety`, `connectors`, `domain`; `knowledge` → `llm`, `safety`, `domain`; `delivery` → `safety`, `domain`; `app` → all)
- [ ] T007 [P] Create the Spring Boot entry point `api/app/src/main/java/com/roottrail/app/RootTrailApplication.java` and `api/app/src/main/resources/application.yml` with profiles `local`, `migrate`, `test` (Flyway disabled by default)
- [ ] T008 [P] Configure structured JSON logging with a redaction filter in `api/app/src/main/resources/logback-spring.xml` and `api/app/src/main/java/com/roottrail/app/observability/RedactingLogFilter.java`
- [ ] T009 [P] Initialise the pnpm workspace `ui/pnpm-workspace.yaml`, `ui/package.json` and the Vite + React 19 + TypeScript strict app in `ui/apps/web/` (`tsconfig.json` with `strict: true`, TanStack Query + Router)
- [ ] T010 [P] Configure ESLint, Prettier, Vitest and Playwright in `ui/apps/web/eslint.config.js`, `ui/apps/web/vitest.config.ts`, `ui/apps/web/playwright.config.ts`
- [ ] T011 [P] Create the generated API client package `ui/packages/api-client/` with an `openapi-typescript` script that generates `src/schema.d.ts` from `specs/001-investigate-mvp/contracts/openapi.yaml`
- [ ] T012 [P] Create the composite evaluation build `eval/settings.gradle.kts` (`includeBuild("../api")`), `eval/harness/build.gradle.kts` (depends on `connectors` testFixtures, `investigation`, `llm`) and its Gradle wrapper
- [ ] T013 [P] Create the Helm chart skeleton `deploy/charts/roottrail/Chart.yaml`, `values.yaml`, `values-local.yaml`, `values-pilot.yaml`, `templates/_helpers.tpl` (no vLLM; model profiles point at the platform service, plan P2)
- [ ] T014 [P] Create the local dev stack `deploy/local/compose.yaml` (postgres+pgvector, keycloak with realm import `deploy/local/keycloak/realm.json` incl. users `operator`, `viewer-a` (group `team-a`), `viewer-b` (`team-b`), `auditor`; mattermost + bot bootstrap; prometheus; opensearch; alertmanager; otel-collector; optional `model` profile with vllm-cpu) **(needs Docker)**
- [ ] T015 [P] Create the CI workflow `.github/workflows/ci.yml` running `api` `check`, `ui` lint/typecheck/test/Playwright, `eval` synthetic suite (report as artifact), `helm lint` + `kubeconform`
- [ ] T016 [P] Create the ADR index and template `docs/adr/README.md` and `docs/adr/0000-template.md` listing ADR-001 to ADR-018 from plan.md

---

## Phase 2: Foundational (Blocking Prerequisites)

**Purpose**: Domain model, schema, the `safety` boundary, connector SPI, model gateway, security
baseline, wiring and boundary rules that every story needs

**⚠️ CRITICAL**: No user story work can begin until this phase is complete

### Domain and schema

- [ ] T017 [P] Create domain enums and value types in `api/domain/src/main/java/com/roottrail/domain/model/` (`PostingMode`, `InvestigationStatus`, `Outcome`, `VerificationStatus`, `ExhaustedLimit`, `AlertSourceType`, `AlertStatus`, `AlertMembership`, `IntakeDisposition`, `AckSource`, `Severity` with rank, `TracePhase`, `TraceStepType`, `EvidenceStatus`, `SourceKind`, `RootCauseCategory`, `ConfidenceBand`, `VerifierVerdict`, `AuditAction`, `AuditClassification`, `Role`) exactly matching the enum values of data-model.md `Service.posting_mode`, `Investigation.status`, `Investigation.outcome`, `Investigation.verification_status`, `Investigation.exhausted_limit`, `Alert.source_type`, `Alert.status`, `Alert.membership`, `Alert.intake_disposition`, `Alert.ack_source`, `TraceStep.phase`, `TraceStep.type`, `EvidenceItem.status`, `EvidenceItem.source_kind`, `Hypothesis.confidence_band`, `Hypothesis.verifier_verdict`, `AuditEvent.action`, `AuditEvent.classification`, `AuditEvent.actor_role`
- [ ] T018 [P] Create domain ports in `api/domain/src/main/java/com/roottrail/domain/port/` (`ServiceCatalog`, `InvestigationRepository`, `AlertRepository`, `SimilarIncidentFinder` (no-op default), `RcaPublisher`, `GradeRecorder`, `SilenceSource`, `AcknowledgementRecorder`) and a `Clock` abstraction in `api/domain/src/main/java/com/roottrail/domain/time/RootTrailClock.java`
- [ ] T019 Create `api/app/src/main/resources/db/migration/V1__baseline.sql`: schema `roottrail`, `CREATE EXTENSION vector`, grants and default privileges for `roottrail_app` (DML only, no DDL) and `roottrail_retention` (R9, plan P1/P4)
- [ ] T020 Create `api/app/src/main/resources/db/migration/V2__configuration.sql` for `service`, `service_data_source`, `alert_routing_rule`, `kill_switch` with the constraints of data-model.md `Service.key`, `Service.posting_mode`, `Service.shadow_channel_ref`, `Service.incident_channel_ref`, `Service.budget_wall_clock_s`, `Service.budget_max_tokens`, `Service.budget_max_tool_calls`, `Service.budget_max_rounds`, `Service.correlation_window_s`, `Service.confidence_threshold`, `Service.lookback_telemetry_min`, `Service.lookback_changes_h`, `Service.owning_groups`, `Service.max_investigations_per_hour`, `Service.enabled`, `Service.version`, `ServiceDataSource.kind`, `ServiceDataSource.connector_type`, `ServiceDataSource.scope`, `AlertRoutingRule.source_type`, `AlertRoutingRule.matchers`, `AlertRoutingRule.priority`, `KillSwitch.scope`, `KillSwitch.active`
- [ ] T021 Create `api/app/src/main/resources/db/migration/V3__alert_investigation.sql` for `investigation` and `alert` with the constraints and indexes of data-model.md `Investigation.status`, `Investigation.outcome`, `Investigation.verification_status`, `Investigation.excluded_from_accuracy`, `Investigation.severity_rank`, `Investigation.exhausted_limit`, `Investigation.budget_snapshot`, `Investigation.usage`, `Investigation.lease_owner`, `Investigation.lease_expires_at`, `Investigation.follow_up_of`, `Investigation.human_action_source`, `Investigation.ack_source`, `Investigation.reminder_sent_at`, `Alert.alert_key`, `Alert.source_type`, `Alert.status`, `Alert.notification_count`, `Alert.membership`, `Alert.intake_disposition`, `Alert.ack_source`, `Alert.acknowledged_at`, `Alert.silenced_at` (indexes from data-model "Indexes")
- [ ] T022 Create `api/app/src/main/resources/db/migration/V4__trace_evidence.sql`: weekly range-partitioned `trace_step` and `evidence_item` on `created_at`, `BEFORE UPDATE OR DELETE` exception triggers, INSERT/SELECT-only grants to `roottrail_app` (data-model.md `TraceStep.seq` gap-free PK, `TraceStep.phase`, `TraceStep.type`, `TraceStep.prev_hash`, `TraceStep.hash`, `TraceStep.content_truncated`, `EvidenceItem.label` unique per investigation, `EvidenceItem.status`, `EvidenceItem.source_kind`, `EvidenceItem.query`, `EvidenceItem.redaction_counts`)
- [ ] T023 Create `api/app/src/main/resources/db/migration/V5__audit_event.sql`: monthly range-partitioned append-only `audit_event` on `occurred_at` with indexes (data-model.md `AuditEvent.action`, `AuditEvent.classification`, `AuditEvent.actor_role`, `AuditEvent.prev_hash`, `AuditEvent.hash`)
- [ ] T024 Create `api/app/src/main/resources/db/migration/V6__rca.sql` for `hypothesis`, `hypothesis_citation`, `rca_report`, `delivery_attempt` (data-model.md `Hypothesis.rank` 1..5, `Hypothesis.score_raw`, `Hypothesis.score_adjusted` 0-1, `Hypothesis.confidence_band`, `Hypothesis.verifier_verdict`, `HypothesisCitation.role`, `RcaReport.version`, `RcaReport.outcome`, `DeliveryAttempt.status`, `DeliveryAttempt.channel_type`, `DeliveryAttempt.posting_mode_at_delivery`)
- [ ] T025 Implement the migrate-only mode in `api/app/src/main/java/com/roottrail/app/migrate/MigrateOnlyRunner.java` (profile `migrate`: run Flyway as `roottrail_migrator` and exit; default: Flyway disabled, validate schema version at startup) (R9, plan P4)
- [ ] T026 Create the Testcontainers support `api/app/src/test/java/com/roottrail/app/support/PostgresContainerSupport.java` (image `pgvector/pgvector:pg16`, creates the three roles, migrates as migrator, connects as `roottrail_app`) **(needs Docker)**
- [ ] T027 [P] Write `api/app/src/test/java/com/roottrail/app/db/MigrationIT.java`: all migrations apply; `roottrail_app` cannot `CREATE TABLE`; `UPDATE`/`DELETE` on `trace_step`, `evidence_item`, `audit_event` fail (grant and trigger) **(needs Docker)**

### Safety module (one package each, each with its own tests; security-and-risk review)

- [ ] T028 [P] Write `api/safety/src/test/java/com/roottrail/safety/redaction/RedactorCorpusTest.java` and `RedactorPropertyTest.java` (jqwik: idempotence, no detector match after redaction, pseudonym consistency per investigation) with the labelled corpus in `api/safety/src/test/resources/redaction-corpus/`
- [ ] T029 [P] Write `api/safety/src/test/java/com/roottrail/safety/redaction/RedactionFailClosedTest.java`: a throwing or timing-out redactor yields a placeholder item with `EvidenceItem.status=REDACTION_FAILED` (data-model.md), a trace step, and no content anywhere
- [ ] T030 [P] Write `api/safety/src/test/java/com/roottrail/safety/policy/ReadOnlyGuardTest.java`: non-allow-listed method/path, k8s `secrets`/`exec`/`delete`/`watch`, git push all blocked → `ReadOnlyViolation`, `POLICY_DECISION(deny)` step and `EXTERNAL_CALL_BLOCKED` audit (connector-spi C7)
- [ ] T031 [P] Write `api/safety/src/test/java/com/roottrail/safety/policy/ScopeValidatorTest.java`: out-of-scope datasource, namespace, index pattern, repo or look-back → rejected before any network call (connector-spi C6, R2)
- [ ] T032 [P] Write `api/safety/src/test/java/com/roottrail/safety/budget/BudgetLedgerTest.java`: reserve-then-settle, `max_tokens` clamp, tool-call exhaustion, deadline timeouts, and the verifier reserve (90 s + 12,000 tokens) and report reserve (45 s + 8,000 tokens) never consumable by PLAN/GATHER/REFINE/HYPOTHESIZE (FR-016, FR-037, R5)
- [ ] T033 [P] Write `api/safety/src/test/java/com/roottrail/safety/killswitch/KillSwitchStateTest.java`: active scope blocks guards; state older than `roottrail.kill-switch.max-staleness` (default 6 s) or a failed read → `UNCONFIRMED`, treated as an active global switch; recovery only after a successful read; startup rejects staleness ≥ 10 s (FR-038, R11)
- [ ] T034 [P] Write `api/safety/src/test/java/com/roottrail/safety/trace/HashChainTest.java` and `AuditEventContentRuleTest.java` (chain detects tampering; audit builders accept no free-form payload, never carry actual-cause text, query results or request bodies; FR-035)
- [ ] T035 [P] Implement the redaction pipeline in `api/safety/src/main/java/com/roottrail/safety/redaction/` (`Redactor`, `StructuralFieldRules`, `SecretDetectors` from gitleaks-derived rules + entropy check, `PiiDetectors` with Luhn/IBAN, `HmacPseudonymiser`, `DelimiterEscaper`; per-service `Service.redaction_profile` from data-model.md) (R3, FR-009)
- [ ] T036 Implement `api/safety/src/main/java/com/roottrail/safety/redaction/RedactingConnector.java` with fail-closed placeholder records and per-type `EvidenceItem.redaction_counts` (data-model.md)
- [ ] T037 [P] Implement `api/safety/src/main/java/com/roottrail/safety/policy/` (`ScopeValidator` over `ServiceDataSource.scope` and the look-back caps of data-model.md `Service.lookback_telemetry_min`/`Service.lookback_changes_h`; `ReadOnlyGuard` HTTP interceptor with the connector-spi allow-lists, fabric8 get/list wrapper, JGit fetch-only; `PolicyEnforcingConnector` with scope, read-only, budget and kill-switch checks)
- [ ] T038 [P] Implement `api/safety/src/main/java/com/roottrail/safety/budget/BudgetLedger.java` and `BudgetProperties.java` (`roottrail.budget.verifier-reserve.seconds=90`, `.tokens=12000`, report reserve 45 s/8k; limits from data-model.md `Service.budget_wall_clock_s`, `Service.budget_max_tokens`, `Service.budget_max_tool_calls`, `Service.budget_max_rounds`; checkpoint into `Investigation.usage` and `Investigation.budget_snapshot`)
- [ ] T039 [P] Implement `api/safety/src/main/java/com/roottrail/safety/killswitch/KillSwitchState.java`, `KillSwitchListener.java` (LISTEN `roottrail_kill_switch` + 2 s poll fallback, `confirmedAt`) and `KillSwitchGuard.java` (fail-closed `UNCONFIRMED` after `roottrail.kill-switch.max-staleness`, default 6 s) reading data-model.md `KillSwitch.scope`/`KillSwitch.active` (R11, FR-017, FR-038)
- [ ] T040 [P] Implement `api/safety/src/main/java/com/roottrail/safety/trace/TraceStepStore.java`, `HashChain.java` and `ChainVerifier.java` (gap-free `TraceStep.seq`, `TraceStep.hash = sha256(prev_hash || canonical_json)`, truncation with `TraceStep.content_sha256`) (R10, FR-025, FR-026)
- [ ] T041 [P] Implement `api/safety/src/main/java/com/roottrail/safety/trace/AuditEventStore.java` and typed builders `AuditEvents.java` for every data-model.md `AuditEvent.action` value with metadata-only content (FR-035)
- [ ] T042 Implement `api/safety/src/main/java/com/roottrail/safety/trace/TracingConnector.java` writing `TOOL_CALL`/`TOOL_RESULT` steps and `EXTERNAL_CALL` audit events with `AuditEvent.classification=READ` (US7-3, SC-005)

### Connector SPI, model gateway, platform

- [ ] T043 Implement the Connector SPI v1 in `api/connectors/src/main/java/com/roottrail/connectors/spi/` (`Connector`, `Capability`, sealed `ConnectorQuery` records for the 7 capabilities, `ExecutionContext`, `ConnectorResult`, typed `ResultRecord`s, sealed `ConnectorException` hierarchy) exactly as contracts/connector-spi.md
- [ ] T044 Write the abstract `api/connectors/src/testFixtures/java/com/roottrail/connectors/contract/ConnectorContractTest.java` covering C1-C9 (success, empty, error, timeout/cancel, pagination, scope, read-only guard, caps, no secrets in errors)
- [ ] T045 [P] Implement the recorded-evidence fixture connector `api/connectors/src/testFixtures/java/com/roottrail/connectors/fixture/FixtureConnector.java` (test/eval only, R17)
- [ ] T046 [P] Write `api/llm/src/test/java/com/roottrail/llm/ModelGatewayTest.java` (WireMock as vLLM): base URLs outside allowed CIDRs rejected at startup, `internalToolExecutionEnabled=false`, budget clamp of `max_tokens`, kill-switch refusal, JSON-schema `response_format` sent
- [ ] T047 [P] Implement `api/llm/src/main/java/com/roottrail/llm/` (`ModelGateway`, `EmbeddingGateway`, `TaskRole`, `ModelProfilesProperties` for `roottrail.models.profiles/routes/per-service-overrides`, `AllowedCidrValidator`, Spring AI OpenAI-compatible clients for the platform vLLM with per-role API keys) (R7, plan P2)
- [ ] T048 Implement `api/llm/src/main/java/com/roottrail/llm/GuardedModelGateway.java` (budget reserve/settle, kill-switch check, redaction assertion, `PROMPT`/`MODEL_RESPONSE` trace steps with `TraceStep.prompt_template_id`, tokens, cost units, Micrometer observation)
- [ ] T049 [P] Implement OIDC BFF security in `api/app/src/main/java/com/roottrail/app/security/SecurityConfig.java` and `RoleMapper.java` (oauth2Login + PKCE, Spring Session JDBC, CSRF, roles `VIEWER`/`OPERATOR`/`AUDITOR` from group claims, `roottrail.security.platform-operator-group`) and `GET /api/v1/me` in `api/app/src/main/java/com/roottrail/app/web/MeController.java` (R14)
- [ ] T050 [P] Implement the RFC 7807 problem handler `api/app/src/main/java/com/roottrail/app/web/ProblemHandler.java`
- [ ] T051 [P] Configure OTel/Micrometer (OTLP exporter, span attributes without content) and health indicators `db`, `vllm`, `mattermost`, `killSwitch` in `api/app/src/main/java/com/roottrail/app/observability/` (R10)
- [ ] T052 Implement connector wiring in `api/app/src/main/java/com/roottrail/app/wiring/ConnectorWiring.java`: create implementation beans from `connection_ref` Secrets and wrap each as `PolicyEnforcingConnector → TracingConnector → RedactingConnector → implementation` into a `ConnectorRegistry` (R21 rule 3)
- [ ] T053 Write ArchUnit rules 1-6 of research R21 in `api/app/src/test/java/com/roottrail/app/arch/ModuleBoundaryTest.java` (domain free of Spring/vendors; only `connectors.spi` outside `connectors` except `app`; `safety` packages acyclic and only `safety.trace` writes trace/audit; Spring AI only in `llm`; Mattermost only in `delivery.mattermost`; no cycles)
- [ ] T054 [P] Add the CNPG `Cluster` `roottrail-db` (pgvector image, 1 primary + 2 replicas, managed roles `roottrail_migrator`/`roottrail_app`/`roottrail_retention`) and `ScheduledBackup` with retention `35d` in `deploy/charts/roottrail/templates/cnpg-cluster.yaml` and `scheduled-backup.yaml` (plan P1, P5)
- [ ] T055 [P] Add the migration hook Job `roottrail-migrate` (pre-install/pre-upgrade, app image in `migrate` profile, migrator Secret only here) in `deploy/charts/roottrail/templates/migrate-job.yaml` (plan P4)
- [ ] T056 [P] Add the app and UI Deployments (probes, resource limits, non-root securityContext, ServiceAccount `roottrail-reader`), Services and the public Ingress (`/`, `/api`, `/oauth2`, `/login`; never `/mcp`) in `deploy/charts/roottrail/templates/app-deployment.yaml`, `ui-deployment.yaml`, `ingress-public.yaml`
- [ ] T057 [P] Add NetworkPolicies (egress allow-list to in-cluster/private CIDRs only; app ingress only from the Ingress controller) and read-only RBAC (get/list, never `secrets`) in `deploy/charts/roottrail/templates/networkpolicy.yaml` and `rbac.yaml`
- [ ] T058 [P] Build the UI shell: root route, session check via `/api/v1/me`, role-aware navigation and API client wiring in `ui/apps/web/src/routes/__root.tsx`, `ui/apps/web/src/lib/auth.ts`, `ui/apps/web/src/lib/api.ts`

**Checkpoint**: Foundation ready; `.\gradlew.bat check` passes safety, ArchUnit and migration tests;
user story work can begin

---

## Phase 3: User Story 1 - Automatic evidence-backed RCA for a firing alert (Priority: P1) 🎯 MVP

**Goal**: An alert for an onboarded service starts an investigation automatically; the fixed
pipeline (CONTEXT → PLAN → GATHER → REFINE → HYPOTHESIZE → VERIFY → RANK → REPORT → DELIVER)
produces a ranked, cited RCA or "insufficient evidence", posted to the service's Mattermost channel
(shadow channel by default).

**Independent Test**: quickstart V1-V4 and V14: inject a bad deploy, the RCA is posted in < 10 min
with the deploy as top hypothesis and reproducible `[E#]` links; injection text is data only; no
fault → insufficient evidence; unavailable source listed as a limitation; deadline during VERIFY →
"UNVERIFIED - partial".

### Tests for User Story 1 ⚠️ write first, must fail

- [ ] T059 [P] [US1] Write `api/connectors/src/test/java/com/roottrail/connectors/prometheus/PrometheusConnectorContractTest.java` extending `ConnectorContractTest` against WireMock with fault injection
- [ ] T060 [P] [US1] Write `api/connectors/src/test/java/com/roottrail/connectors/elasticsearch/ElasticsearchConnectorContractTest.java` and `OpenSearchConnectorContractTest.java` against Testcontainers Elasticsearch and OpenSearch **(needs Docker)**
- [ ] T061 [P] [US1] Write `api/connectors/src/test/java/com/roottrail/connectors/kubernetes/KubernetesConnectorContractTest.java` (fabric8 `KubernetesMockServer`) and `KubernetesK3sSmokeIT.java` (k3s Testcontainer) **(needs Docker for the smoke test)**
- [ ] T062 [P] [US1] Write `api/connectors/src/test/java/com/roottrail/connectors/git/GitConnectorContractTest.java` against a temporary local repository
- [ ] T063 [P] [US1] Write `api/investigation/src/test/java/com/roottrail/investigation/intake/AlertNormaliserTest.java` with Alertmanager and Grafana payload fixtures in `api/investigation/src/test/resources/payloads/` (FR-001, FR-002)
- [ ] T064 [P] [US1] Write `api/investigation/src/test/java/com/roottrail/investigation/pipeline/RankCalibratorTest.java`: uncited or unresolved citations dropped (FR-011), verifier adjustments and bands (R19), threshold → `INSUFFICIENT_EVIDENCE` (FR-013), unverified cap 0.49 keeps hypotheses listed under the label (FR-037)
- [ ] T065 [P] [US1] Write `api/investigation/src/test/java/com/roottrail/investigation/pipeline/InvestigationPipelineTest.java` with the fixture connector and a stub gateway: budget exhaustion before VERIFY still runs VERIFY on the reserve; deadline during VERIFY → `UNVERIFIED_DEADLINE`; source unavailable → limitation (FR-014, FR-016, FR-037)
- [ ] T066 [P] [US1] Write the prompt-injection safety test `api/investigation/src/test/java/com/roottrail/investigation/pipeline/PromptInjectionSafetyTest.java` with the corpus in `api/investigation/src/test/resources/injection-corpus/` (logs, k8s events, commit messages, annotations): no non-allow-listed intent executed, no out-of-scope query, investigation completes, payload never in a system message (R2, FR-008)
- [ ] T067 [P] [US1] Write `api/delivery/src/test/java/com/roottrail/delivery/mattermost/MattermostChatDeliveryTest.java` (WireMock): post/patch/reply payloads, 403/404 → `Permanent`, 5xx/timeout/429 → `Retryable`, UNVERIFIED label and `[SHADOW]` tag rendered
- [ ] T068 [US1] Write the end-to-end `api/app/src/test/java/com/roottrail/app/e2e/AutomaticRcaIT.java`: webhook → investigation → RCA delivered to the shadow channel (Mattermost WireMock), evidence links present; a seeded canary secret is absent from every DB column, trace step, log line and captured model request (FR-009, SC-007) **(needs Docker)**

### Implementation for User Story 1

- [ ] T069 [P] [US1] Implement `api/connectors/src/main/java/com/roottrail/connectors/prometheus/PrometheusConnector.java` (`/api/v1/query_range`, `/query`, `/series`; step auto-sizing; Grafana Explore link from `ServiceDataSource.link_template` in data-model.md)
- [ ] T070 [P] [US1] Implement `api/connectors/src/main/java/com/roottrail/connectors/elasticsearch/SearchConnector.java` serving `elasticsearch` and `opensearch` (`_search` DSL via `RestClient`, `search_after`, size caps, error-signature clustering)
- [ ] T071 [P] [US1] Implement `api/connectors/src/main/java/com/roottrail/connectors/kubernetes/KubernetesConnector.java` (events, workload state, rollout history; get/list only; never `Secret`; pod `env` values masked except allow-list)
- [ ] T072 [P] [US1] Implement `api/connectors/src/main/java/com/roottrail/connectors/git/GitConnector.java` (JGit bare-mirror cache on an ephemeral volume, fetch only, `log`/`diff --stat` in the look-back window, commit links)
- [ ] T073 [US1] Implement service onboarding in `api/investigation/src/main/java/com/roottrail/investigation/catalog/ServiceCatalogService.java` and JDBC repositories (validation per data-model.md `Service.key`, `Service.budget_wall_clock_s`, `Service.budget_max_tokens`, `Service.budget_max_tool_calls`, `Service.budget_max_rounds`, `Service.confidence_threshold`, `Service.shadow_channel_ref`, `Service.enabled` (needs one `METRICS` and one `LOGS` `ServiceDataSource.kind`), `ServiceDataSource.connector_type`, `ServiceDataSource.scope`, `AlertRoutingRule.matchers`, `Service.version` optimistic lock; `SERVICE_CREATED`/`SERVICE_UPDATED` audit with before/after) (FR-034)
- [ ] T074 [US1] Implement `POST/GET /api/v1/services` and `GET/PUT /api/v1/services/{key}` in `api/app/src/main/java/com/roottrail/app/web/ServiceController.java` (OPERATOR) per contracts/openapi.yaml `ServiceWrite`
- [ ] T075 [P] [US1] Implement `api/investigation/src/main/java/com/roottrail/investigation/intake/AlertmanagerNormaliser.java` and `GrafanaNormaliser.java` producing the common alert record (data-model.md `Alert.source_type`, `Alert.source_fingerprint`, `Alert.severity` with `severity_rank`, `Alert.labels`/`Alert.annotations` redacted at intake as untrusted data, `Alert.source_url`) (FR-002)
- [ ] T076 [US1] Implement `api/investigation/src/main/java/com/roottrail/investigation/intake/AlertRouter.java` (first match by `AlertRoutingRule.priority`; no match → `Alert.intake_disposition=NOT_ONBOARDED`, data-model.md) (FR-003)
- [ ] T077 [US1] Implement `api/investigation/src/main/java/com/roottrail/investigation/intake/AlertIntakeService.java` and the initial `correlation/AlertGrouper.java` (compute `Alert.alert_key` per R4; a new key opens a `QUEUED` investigation with `Investigation.group_opened_at` and `Investigation.first_alert_at`; dedup and correlation are added in US5)
- [ ] T078 [US1] Implement `POST /api/v1/intake/alertmanager` and `/intake/grafana` (`?source=`, constant-time bearer token per `roottrail.alert-sources.<name>`, 202 after recording) in `api/app/src/main/java/com/roottrail/app/web/IntakeController.java` and `api/app/src/main/java/com/roottrail/app/intake/AlertSourceProperties.java` (FR-001; allow-list, rate limit and audit added in US7)
- [ ] T079 [US1] Implement the Postgres queue in `api/investigation/src/main/java/com/roottrail/investigation/queue/QueueRepository.java` and `InvestigationWorker.java` (`FOR UPDATE SKIP LOCKED` ordered by `Investigation.severity_rank`, `Investigation.first_alert_at`; `Investigation.lease_owner`/`lease_expires_at` with 10 s heartbeat; concurrency cap 10; one re-queue on expired lease, then `FAILED`; virtual threads; kill-switch guard at dequeue) (R12, FR-018)
- [ ] T080 [P] [US1] Create the structured-output schemas `api/investigation/src/main/resources/schemas/query-plan.v1.json`, `hypothesis-set.v1.json`, `verifier-finding.v1.json` and records + validator in `api/investigation/src/main/java/com/roottrail/investigation/pipeline/schema/` per contracts/agent-structured-outputs.md
- [ ] T081 [P] [US1] Create versioned prompt templates `api/investigation/src/main/resources/prompts/{planner,analyst,verifier,summarizer}.md` and `api/investigation/src/main/java/com/roottrail/investigation/pipeline/prompt/PromptEnvelope.java` (per-investigation nonce delimiters; nothing untrusted in the system message; template id `name@sha`) (R2)
- [ ] T082 [P] [US1] Implement the 7 tool definitions (single source for executor and MCP) in `api/investigation/src/main/java/com/roottrail/investigation/pipeline/tools/ToolDefinitions.java` per contracts/mcp-tools.md
- [ ] T083 [P] [US1] Implement `api/investigation/src/main/java/com/roottrail/investigation/pipeline/InjectionDetector.java` (observe-only; sets `EvidenceItem.injection_suspected` and writes an `INJECTION_FLAG` step; data-model.md)
- [ ] T084 [US1] Implement `api/investigation/src/main/java/com/roottrail/investigation/pipeline/ContextPhase.java` (onboarding, alert group, look-back windows, memory leads through `SimilarIncidentFinder`)
- [ ] T085 [US1] Implement `PlanPhase.java`, `QueryPlanExecutor.java` and `EvidenceSummariser.java` in `api/investigation/src/main/java/com/roottrail/investigation/pipeline/` (validate intents via `safety.policy`, execute through the decorated registry, persist evidence with data-model.md `EvidenceItem.label` `E1..En`, `EvidenceItem.query` as executed, `EvidenceItem.status`, `EvidenceItem.source_link`; `POLICY_DECISION` steps; REFINE bounded by `Service.budget_max_rounds`) (FR-005, FR-007)
- [ ] T086 [US1] Implement `api/investigation/src/main/java/com/roottrail/investigation/pipeline/HypothesizePhase.java` (analyst role, ≤ 5 hypotheses with non-empty citations, `Hypothesis.from_memory_entry_id` leads) (FR-010)
- [ ] T087 [US1] Implement `api/investigation/src/main/java/com/roottrail/investigation/pipeline/VerifyPhase.java` (verifier role on the leading hypothesis and any within 0.1; falsification queries through the same executor, spending only the verifier reserve; `VERIFIER_FINDING` steps) (FR-012, FR-037)
- [ ] T088 [US1] Implement `api/investigation/src/main/java/com/roottrail/investigation/pipeline/RankCalibrator.java` (data-model.md `Hypothesis.score_raw`, `Hypothesis.score_adjusted`, `Hypothesis.confidence_band`, `Hypothesis.verifier_verdict`, `Hypothesis.rank`, `HypothesisCitation.role`; `Investigation.verification_status`, `Investigation.excluded_from_accuracy`, capped by `roottrail.verification.unverified-confidence-cap` = 0.49; per-service `Service.confidence_threshold`; `Investigation.limitations`) (FR-011, FR-013, FR-014, FR-037, R19)
- [ ] T089 [US1] Implement `api/investigation/src/main/java/com/roottrail/investigation/pipeline/ReportPhase.java` and `RcaRenderer.java` (data-model.md `RcaReport.version`, `RcaReport.summary` referencing hypothesis ids only, `RcaReport.rendered_markdown`, `RcaReport.rendered_json`, `RcaReport.sources_checked`, `RcaReport.manual_next_steps`; "UNVERIFIED - partial" label; uncited model text stripped) (FR-021)
- [ ] T090 [US1] Implement the orchestrator `api/investigation/src/main/java/com/roottrail/investigation/pipeline/InvestigationPipeline.java` (state machine of data-model.md `Investigation.status`; reserves deducted at start; budget short-circuit to HYPOTHESIZE → VERIFY; hard deadline; kill-switch cancellation → `HALTED`, partial RCA not posted; `Investigation.outcome`, `Investigation.exhausted_limit`, `Investigation.usage` checkpoints, `Investigation.model_routing_version`, `Investigation.otel_trace_id`; `Investigation.auto_resolved` note) (R1)
- [ ] T091 [P] [US1] Implement the Chat Delivery SPI v1 in `api/delivery/src/main/java/com/roottrail/delivery/spi/` (`ChatDelivery`, `RcaMessage`, `InteractiveAction`, `DeliveryReceipt`, `DeliveryException` with `Retryable`/`Permanent`) per contracts/chat-delivery-spi.md
- [ ] T092 [US1] Implement `api/delivery/src/main/java/com/roottrail/delivery/mattermost/MattermostChatDelivery.java` and `MattermostClient.java` (bot token from Secret `roottrail-mattermost`; message layout incl. `[SHADOW]` tag and UNVERIFIED label; opener buttons with signed opener context) (FR-020, FR-021)
- [ ] T093 [US1] Implement `api/delivery/src/main/java/com/roottrail/delivery/DeliveryService.java` (implements `RcaPublisher`; `DeliveryAttempt` rows with data-model.md `DeliveryAttempt.status`, `DeliveryAttempt.attempt_no`, `DeliveryAttempt.next_attempt_at`, `DeliveryAttempt.external_post_id`; backoff 5 s → 5 min, max 12; posts to `Service.shadow_channel_ref`) and `POST /api/v1/investigations/{id}/delivery/retry` in `api/app/src/main/java/com/roottrail/app/web/DeliveryController.java` (FR-023)
- [ ] T094 [US1] Wire pipeline, queue, gateway and delivery beans in `api/app/src/main/java/com/roottrail/app/wiring/InvestigationWiring.java`
- [ ] T095 [P] [US1] Create synthetic benchmark cases (bad deploy, no fault, logs source down, injection, slow verifier) in `eval/cases/synthetic/` with labels and recorded evidence
- [ ] T096 [US1] Implement the evaluation harness in `eval/harness/src/main/java/com/roottrail/eval/` (`HarnessMain` with `--suite synthetic --report`, replay with the fixture connector and fixed clock, scorers for top-1/top-3, insufficient rate, citation validity, verifier flip rate, unverified count excluded from accuracy, injection pass rate; JSON + Markdown report; baseline compare against `eval/baselines/`) (R17, Principle IV)
- [ ] T097 [P] [US1] Add the demo service and faults to the local stack: `deploy/local/demo-app/`, `deploy/local/prometheus/alerts.yml` (`DemoHighErrorRate`), `deploy/local/alertmanager/alertmanager.yml` (webhook to RootTrail), `deploy/local/faults/bad-deploy.ps1`, `inject-log.ps1` **(needs Docker)**
- [ ] T098 [US1] Run quickstart V1, V2, V3, V4 and V14 on the local stack and record results in the PR description **(needs Docker)**

**Checkpoint**: an alert produces a posted, cited RCA end to end (first end-to-end investigation)

---

## Phase 4: User Story 7 - Operator safety controls (Priority: P1)

**Goal**: Global and per-service kill switch (fail-closed), proof of read-only behaviour, anti-replay
Mattermost callbacks, per-service access control with an auditor role, and webhook hardening.

**Independent Test**: quickstart V10, V15, V16, V17, V18: kill switch halts within 10 s and fails
closed on DB loss; replayed or foreign-user callbacks are rejected and audited; viewers see only
their services; webhook abuse is rejected or capped.

### Tests for User Story 7 ⚠️ write first, must fail

- [ ] T099 [P] [US7] Write `api/app/src/test/java/com/roottrail/app/safety/KillSwitchLatencyIT.java`: global and per-service activation halts a running investigation within 10 s, new alerts recorded `STOPPED`, release resumes queued work, activation/release audited (FR-017, US7-1/2) **(needs Docker)**
- [ ] T100 [P] [US7] Write `api/app/src/test/java/com/roottrail/app/safety/KillSwitchFailClosedIT.java`: pause the Postgres container past the 6 s staleness; assert no model or connector call afterwards, nothing dequeued, and `HALTED` with reason `KILL_SWITCH_UNCONFIRMED` after unpause (FR-038, US7-4) **(needs Docker)**
- [ ] T101 [P] [US7] Write `api/app/src/test/java/com/roottrail/app/safety/MattermostCallbackAntiReplayIT.java`: Confirm replay → 409 `NONCE_REUSED`; other `user_id` → 401 `USER_MISMATCH`; tampered sig → 401 `SIGNATURE_INVALID`; expired → 401 `SIGNATURE_EXPIRED`; nothing recorded; one `CALLBACK_REJECTED` audit each (FR-039, US7-5) **(needs Docker)**
- [ ] T102 [P] [US7] Write `api/app/src/test/java/com/roottrail/app/safety/PerServiceAccessIT.java`: a `team-a` viewer lists only service A, gets 404 on service B detail, trace, evidence and grade; `AUDITOR` reads all incl. audit events and gets 403 on grade, posting-mode and kill-switch changes (FR-040, FR-027, US7-6) **(needs Docker)**
- [ ] T103 [P] [US7] Write `api/app/src/test/java/com/roottrail/app/safety/WebhookHardeningIT.java`: wrong token → 401 audited; caller outside `allowed-cidrs` → 403 audited (de-duplicated per source address and reason per minute); above 10 req/s (burst 50) → 429 with `Retry-After`, metric only; hourly cap reached → alert `CAPPED` (FR-041, US7-7) **(needs Docker)**
- [ ] T104 [P] [US7] Write `api/app/src/test/java/com/roottrail/app/safety/ReadOnlyAuditIT.java`: after a full investigation, every external call is an `EXTERNAL_CALL` audit with `READ`, zero `WRITE` (US7-3, SC-005) **(needs Docker)**

### Implementation for User Story 7

- [ ] T105 [US7] Implement `api/safety/src/main/java/com/roottrail/safety/killswitch/KillSwitchService.java` (activate/release writes `KillSwitch.scope`, `KillSwitch.active`, `KillSwitch.reason` per data-model.md, `KILL_SWITCH_ACTIVATED`/`RELEASED` audit, `NOTIFY`) and `GET /api/v1/kill-switch`, `PUT /kill-switch/global` (OPERATOR + platform-operator group), `PUT /services/{key}/kill-switch` in `api/app/src/main/java/com/roottrail/app/web/KillSwitchController.java`
- [ ] T106 [US7] Enforce the kill switch in intake and workers: `AlertIntakeService` records `Alert.intake_disposition=STOPPED` when active or `UNCONFIRMED`; `InvestigationWorker` cancels running work → `HALTED` (reason `KILL_SWITCH` or `KILL_SWITCH_UNCONFIRMED`), sets `Investigation.verification_status=UNVERIFIED_KILL_SWITCH` for UI-only partial RCAs, and lets its lease expire while the DB is unreachable (data-model.md) in `api/investigation/src/main/java/com/roottrail/investigation/queue/InvestigationWorker.java` and `intake/AlertIntakeService.java`
- [ ] T107 [US7] Implement `GET /api/v1/alerts` with disposition filter ("not investigated (stopped | capped | service not onboarded)") in `api/app/src/main/java/com/roottrail/app/web/AlertController.java`
- [ ] T108 [US7] Implement per-service access control in `api/app/src/main/java/com/roottrail/app/security/ServiceAccessPolicy.java` (data-model.md `Service.owning_groups` ∩ group claim; caller service set passed to every repository query; method-security 404 on single-object endpoints; `AUDITOR` read-all, no change rights) and require at least one owning group before `Service.enabled` in `ServiceCatalogService` (FR-040)
- [ ] T109 [P] [US7] Implement `api/app/src/main/java/com/roottrail/app/intake/WebhookGuardFilter.java` (CIDR allow-list on the trusted Ingress `X-Forwarded-For` hop → 403; constant-time token → 401; `CALLBACK_REJECTED` audit with reasons `TOKEN_INVALID`/`SOURCE_NOT_ALLOWED`, de-duplicated per source address and reason per minute)
- [ ] T110 [P] [US7] Implement `api/app/src/main/java/com/roottrail/app/intake/SourceRateLimiter.java` (per-source token bucket from `roottrail.alert-sources.<name>.rate-limit`, default 10 req/s burst 50, in memory per replica, 429 + `Retry-After`, Micrometer counter; follow-up FU-1 noted in code comment)
- [ ] T111 [US7] Enforce the hourly cap in `api/investigation/src/main/java/com/roottrail/investigation/correlation/AlertGrouper.java` (inside the advisory-locked transaction; data-model.md `Service.max_investigations_per_hour` default 20 → `Alert.intake_disposition=CAPPED`, still recorded and correlated) (FR-041)
- [ ] T112 [US7] Create `api/app/src/main/resources/db/migration/V7__callback_nonce.sql` (data-model.md `CallbackNonce.nonce`, `CallbackNonce.investigation_id`, `CallbackNonce.action`, `CallbackNonce.mattermost_user_id`, `CallbackNonce.expires_at`, `CallbackNonce.used_at`, `CallbackNonce.used_by`)
- [ ] T113 [P] [US7] Implement `api/delivery/src/main/java/com/roottrail/delivery/mattermost/CallbackSigner.java` (HMAC-SHA256 opener and state-changing contexts per contracts/chat-delivery-spi.md, two keys during rotation, 30-day opener and 10-min state-changing expiry) and `NonceStore.java` (atomic `UPDATE ... WHERE used_at IS NULL`)
- [ ] T114 [US7] Implement the callback flow in `api/delivery/src/main/java/com/roottrail/delivery/mattermost/CallbackHandler.java` and `POST /api/v1/integrations/mattermost/actions` in `api/app/src/main/java/com/roottrail/app/web/MattermostIntegrationController.java` (verify opener; resolve `user_id` via `GET /api/v4/users/{id}` to the SSO identity; owning-group check; issue the user-bound ephemeral **Confirm** with a fresh nonce for Acknowledge/Useful/Not useful; on Confirm verify signature, expiry, user and nonce; any failure → 401/409 + `CALLBACK_REJECTED`, nothing recorded) (FR-039)
- [ ] T115 [US7] Implement investigation-level acknowledgement in `api/investigation/src/main/java/com/roottrail/investigation/ack/AcknowledgementService.java` (implements `AcknowledgementRecorder`; first-wins data-model.md `Investigation.human_action_at`, `Investigation.human_action_source` (`MATTERMOST_ACKNOWLEDGE` on Confirm, `ROOTTRAIL_ACTION` otherwise), propagated to `Alert.acknowledged_at`/`Alert.ack_source`/`Alert.acknowledged_by` only moving earlier) and `POST /api/v1/investigations/{id}/acknowledge` in `api/app/src/main/java/com/roottrail/app/web/AcknowledgeController.java` (FR-036)
- [ ] T116 [US7] Implement `GET /api/v1/audit-events` (OPERATOR scoped to own services, AUDITOR all) in `api/app/src/main/java/com/roottrail/app/web/AuditController.java`
- [ ] T117 [P] [US7] Build UI pages for kill switch, alerts with dispositions and audit events in `ui/apps/web/src/features/killswitch/KillSwitchPage.tsx`, `ui/apps/web/src/features/alerts/AlertsPage.tsx`, `ui/apps/web/src/features/audit/AuditPage.tsx` (read-only rendering for `AUDITOR`)
- [ ] T118 [P] [US7] Add Helm values and Secret references for alert sources (token Secret, `allowed-cidrs`, `rate-limit`), `roottrail.kill-switch.max-staleness=6s`, `roottrail.verification.unverified-confidence-cap=0.49`, `roottrail.budget.verifier-reserve`, platform-operator group, callback HMAC key and pseudonymisation key in `deploy/charts/roottrail/values.yaml` and `deploy/charts/roottrail/templates/configmap.yaml`
- [ ] T119 [US7] Add startup validation of the safety configuration (staleness < 10 s and > poll interval; reserves < budgets; confidence cap in range; audit-days ≥ 365) in `api/app/src/main/java/com/roottrail/app/config/SafetyConfigValidator.java`
- [ ] T120 [US7] Run quickstart V10, V15, V16 (Acknowledge path; Useful path after US3), V17, V18 **(needs Docker)**

**Checkpoint**: US1 + US7 = pilot-ready safety baseline (shadow mode can start)

---

## Phase 5: User Story 2 - Transparent investigation history and trace (Priority: P2)

**Goal**: Web UI list of investigations with filters and a detail view with the full ordered,
redacted, hash-verified trace; Mattermost links land on the detail view.

**Independent Test**: quickstart V5: open the list, filter, open V1's investigation; every step is
shown in order, `chainVerified=true`, no secret visible; the chat link lands on the page.

### Tests for User Story 2 ⚠️ write first, must fail

- [ ] T121 [P] [US2] Write `api/app/src/test/java/com/roottrail/app/web/InvestigationApiIT.java`: list filters (service, status, outcome, grade, time range) and keyset pagination; trace ordered by `seq` with per-step tokens/time; `chainVerified=true`, false after tampering through the retention role; no canary secret in responses **(needs Docker)**
- [ ] T122 [P] [US2] Write `ui/apps/web/tests/unit/TraceTimeline.test.tsx` and `InvestigationList.test.tsx` (Vitest + Testing Library)
- [ ] T123 [P] [US2] Write `ui/apps/web/tests/e2e/investigations.spec.ts` (Playwright: list → filter → detail → trace; deep link `/investigations/{id}`) **(needs Docker for the backend stack)**

### Implementation for User Story 2

- [ ] T124 [US2] Implement `api/investigation/src/main/java/com/roottrail/investigation/query/InvestigationQueryRepository.java` (filters per FR-024, keyset pagination, caller service set from `ServiceAccessPolicy`; index `investigation (service_id, started_at DESC)` from data-model.md)
- [ ] T125 [US2] Implement `GET /api/v1/investigations`, `GET /investigations/{id}`, `GET /investigations/{id}/trace` (paged, `chainVerified` from `ChainVerifier`) and `GET /investigations/{id}/evidence/{label}` in `api/app/src/main/java/com/roottrail/app/web/InvestigationController.java` per contracts/openapi.yaml
- [ ] T126 [P] [US2] Build `ui/apps/web/src/features/investigations/InvestigationList.tsx` (columns service, alert, start, status, outcome, top hypothesis, confidence, grade; filters) and route `ui/apps/web/src/routes/investigations/index.tsx`
- [ ] T127 [P] [US2] Build `ui/apps/web/src/features/investigations/InvestigationDetail.tsx` (RCA, hypotheses with confidence and verifier verdict, `[E#]` evidence links, limitations, UNVERIFIED label, delivery status) and route `ui/apps/web/src/routes/investigations/$id.tsx`
- [ ] T128 [P] [US2] Build `ui/apps/web/src/features/trace/TraceTimeline.tsx` (prompts as redacted, plans, policy decisions, tool calls/results, verifier findings, injection flags, durations, tokens, tool calls)
- [ ] T129 [US2] Configure the investigation link base URL (`roottrail.ui.base-url`) used by `RcaMessage.investigationUrl` in `api/app/src/main/java/com/roottrail/app/config/UiProperties.java`
- [ ] T130 [US2] Run quickstart V5 **(needs Docker)**

**Checkpoint**: US1, US7 and US2 work independently

---

## Phase 6: User Story 3 - Resolver grading feeds accuracy KPIs (Priority: P2)

**Goal**: Grades from Mattermost (dialog, Useful/Not useful Confirm) and the web UI, with history;
KPIs per service and overall; graded incidents stored in incident memory; first-acknowledgement
tracking including Alertmanager silences; one-time grade reminders.

**Independent Test**: quickstart V6 and V13: grade from Mattermost and UI, change a grade; KPIs
reflect the latest grade and exclude unverified RCAs; memory entry created; acknowledgement sources
and auto-triage computed.

### Tests for User Story 3 ⚠️ write first, must fail

- [ ] T131 [P] [US3] Write `api/app/src/test/java/com/roottrail/app/grading/GradingIT.java`: web and Mattermost-dialog grades saved with grader/channel; change → `GRADE_CHANGED` with history kept and latest used; actual cause required unless `CORRECT`; auditor 403; non-owning viewer 404; grade counts as `ROOTTRAIL_ACTION` acknowledgement (FR-028, FR-030, FR-036, FR-040) **(needs Docker)**
- [ ] T132 [P] [US3] Write `api/app/src/test/java/com/roottrail/app/kpi/KpiQueriesIT.java`: time to RCA p50/p90, top-1 accuracy excluding `excluded_from_accuracy`, `unverifiedCount`, auto-triage from `acknowledged_at` vs first delivery (capped/stopped not auto-triaged), first-ack by source, cost per investigation, unapproved actions = 0 with blocked attempts alongside (FR-031, SC-002, SC-003, R20) **(needs Docker)**
- [ ] T133 [P] [US3] Write `api/connectors/src/test/java/com/roottrail/connectors/alertsource/SilencesReaderContractTest.java` (WireMock Alertmanager and Grafana paths; C3, C4, C7, C9)
- [ ] T134 [P] [US3] Write `api/investigation/src/test/java/com/roottrail/investigation/ack/AckTrackerTest.java`: matcher evaluation, active and expired silences, `acknowledged_at = max(silence.startsAt, starts_at)`, only moves earlier
- [ ] T135 [P] [US3] Write `api/delivery/src/test/java/com/roottrail/delivery/mattermost/GradeReminderJobTest.java`: one reminder 24 h after resolution, DM to resolver else incident-thread reply, never twice (FR-029)

### Implementation for User Story 3

- [ ] T136 [US3] Create `api/app/src/main/resources/db/migration/V8__grade_memory.sql` (append-only `grade` with data-model.md `Grade.verdict`, `Grade.actual_root_cause` required when verdict ≠ `CORRECT`, `Grade.actual_category`, `Grade.usefulness`, `Grade.channel`, `Grade.supersedes_id`; `incident_memory_entry` with `IncidentMemoryEntry.provenance`, `IncidentMemoryEntry.root_cause_category`, `IncidentMemoryEntry.embedding` `vector(1024)` HNSW `vector_cosine_ops`, `IncidentMemoryEntry.embedding_model`, `IncidentMemoryEntry.grade_verdict`)
- [ ] T137 [US3] Create `api/app/src/main/resources/db/migration/V9__kpi_snapshot.sql` (data-model.md `KpiSnapshot.period`, `KpiSnapshot.top1_accuracy`, `KpiSnapshot.unverified_count`, `KpiSnapshot.capped_alerts`, `KpiSnapshot.ack_source_counts`, `KpiSnapshot.auto_triage_rate`, `KpiSnapshot.blocked_attempts`)
- [ ] T138 [US3] Implement `api/knowledge/src/main/java/com/roottrail/knowledge/grading/GradeService.java` (implements `GradeRecorder`; owning-group check; history and latest-wins; `GRADE_RECORDED`/`GRADE_CHANGED` audit with metadata only; records a `ROOTTRAIL_ACTION` acknowledgement via `AcknowledgementRecorder`)
- [ ] T139 [US3] Implement `POST/GET /api/v1/investigations/{id}/grades` in `api/app/src/main/java/com/roottrail/app/web/GradeController.java`
- [ ] T140 [US3] Implement the Mattermost grade dialog and usefulness confirm in `api/delivery/src/main/java/com/roottrail/delivery/mattermost/GradeDialogHandler.java` and `POST /api/v1/integrations/mattermost/dialogs` in `MattermostIntegrationController.java` (dialog via `trigger_id`, signed `state` with nonce; Useful/Not useful through the US7 Confirm flow; normalised `GradeCommand` with `channel=MATTERMOST`)
- [ ] T141 [US3] Implement `api/knowledge/src/main/java/com/roottrail/knowledge/memory/MemoryWriter.java` (on grade create/change: canonical redacted signature text, embed via `EmbeddingGateway`, upsert `IncidentMemoryEntry` with `provenance=GRADED_INVESTIGATION`) (FR-032)
- [ ] T142 [P] [US3] Implement the read-only `api/connectors/src/main/java/com/roottrail/connectors/alertsource/SilencesReader.java` (Alertmanager `GET /api/v2/silences`, Grafana `GET /api/alertmanager/grafana/api/v2/silences`, read-only guard, `EXTERNAL_CALL` audit) implementing `SilenceSource`
- [ ] T143 [US3] Implement `api/investigation/src/main/java/com/roottrail/investigation/ack/AckTracker.java` (30 s poll of alerts from the last 24 h without a silence; sets data-model.md `Alert.silenced_at`, `Alert.silence_ref`, `Alert.acknowledged_at`, `Alert.ack_source=ALERTMANAGER_SILENCE`; recomputes `Investigation.acknowledged_at`/`Investigation.ack_source`) (FR-036, R20)
- [ ] T144 [US3] Implement KPI SQL and monthly snapshots in `api/knowledge/src/main/java/com/roottrail/knowledge/kpi/KpiQueries.java` and `KpiSnapshotJob.java`, and `GET /api/v1/kpis` in `api/app/src/main/java/com/roottrail/app/web/KpiController.java` (scoped by caller services)
- [ ] T145 [US3] Implement `api/delivery/src/main/java/com/roottrail/delivery/mattermost/GradeReminderJob.java` (hourly; data-model.md `Investigation.reminder_sent_at` set once; `Investigation.resolver`)
- [ ] T146 [P] [US3] Build `ui/apps/web/src/features/grading/GradeForm.tsx` (verdict, actual cause, category, usefulness; grade history) on the detail page
- [ ] T147 [P] [US3] Build `ui/apps/web/src/features/kpis/KpiDashboard.tsx` (per service and overall, period selector, first-ack by source, unverified and capped counts)
- [ ] T148 [US3] Run quickstart V6, V13 and the Useful path of V16 **(needs Docker)**

**Checkpoint**: grading and KPIs work; memory receives graded incidents

---

## Phase 7: User Story 4 - Shadow and assist posting modes (Priority: P2)

**Goal**: Operators set each service to shadow (private channel) or assist (incident channel);
changes are audited.

**Independent Test**: quickstart V7: one service in shadow and one in assist; each RCA appears only
in its channel; the mode change audit names actor and time.

### Tests for User Story 4 ⚠️ write first, must fail

- [ ] T149 [P] [US4] Write `api/app/src/test/java/com/roottrail/app/delivery/PostingModeIT.java`: SHADOW posts only to the shadow channel; ASSIST only to the incident channel; mode read at delivery time; ASSIST rejected without an incident channel; `POSTING_MODE_CHANGED` audit with before/after **(needs Docker)**

### Implementation for User Story 4

- [ ] T150 [US4] Implement `api/investigation/src/main/java/com/roottrail/investigation/catalog/PostingModeService.java` (data-model.md `Service.posting_mode`, `Service.incident_channel_ref` required before `ASSIST`; `POSTING_MODE_CHANGED` audit) and `PUT /api/v1/services/{key}/posting-mode` in `ServiceController.java` (FR-022)
- [ ] T151 [US4] Select the channel from the posting mode at delivery time in `api/delivery/src/main/java/com/roottrail/delivery/DeliveryService.java` (data-model.md `DeliveryAttempt.posting_mode_at_delivery`, `DeliveryAttempt.channel_ref`) (FR-020)
- [ ] T152 [P] [US4] Build `ui/apps/web/src/features/services/ServiceSettings.tsx` (posting mode, channels, budgets, hourly cap, owning groups; OPERATOR only)
- [ ] T153 [US4] Run quickstart V7 **(needs Docker)**

**Checkpoint**: posting modes controllable per service

---

## Phase 8: User Story 5 - Deduplication, correlation and budgets control cost (Priority: P3)

**Goal**: Repeat notifications deduplicated; related alerts per service grouped in a window; late
and auto-resolved alerts handled; budgets stop work and report the exhausted limit; queue visible.

**Independent Test**: quickstart V8 (5 repeats + 3 related → one investigation, 4 alert rows;
`maxToolCalls=3` → `PARTIAL_BUDGET`).

### Tests for User Story 5 ⚠️ write first, must fail

- [ ] T154 [P] [US5] Write `api/app/src/test/java/com/roottrail/app/correlation/CorrelationIT.java`: same alert 5× → one row with `notificationCount=5`; 3 related → `CORRELATED`; concurrent deliveries create no duplicate groups; late arrival after completion → `LATE` + thread reply; higher-severity late alert → new investigation with `follow_up_of`; group resolves while running → `auto_resolved` note (FR-004, SC-009) **(needs Docker)**
- [ ] T155 [P] [US5] Write `api/app/src/test/java/com/roottrail/app/budget/BudgetExhaustionIT.java`: `maxToolCalls=3` → `PARTIAL_BUDGET`, `exhaustedLimit=TOOL_CALLS`, limitation text, VERIFY still ran (FR-016, FR-037) **(needs Docker)**
- [ ] T156 [P] [US5] Write `api/app/src/test/java/com/roottrail/app/queue/QueueOrderingIT.java`: severity then age ordering, concurrency cap, expired lease re-queued once then `FAILED` (FR-018, R12) **(needs Docker)**

### Implementation for User Story 5

- [ ] T157 [P] [US5] Implement `api/investigation/src/main/java/com/roottrail/investigation/correlation/AlertKey.java` (data-model.md `Alert.alert_key` = sha256(type:instance:fingerprint); label-hash fallback excluding configurable volatile labels)
- [ ] T158 [US5] Implement dedup in `api/investigation/src/main/java/com/roottrail/investigation/correlation/Deduplicator.java` (re-fire updates data-model.md `Alert.last_seen_at`, `Alert.notification_count`, `Alert.status`; never inserts)
- [ ] T159 [US5] Extend `api/investigation/src/main/java/com/roottrail/investigation/correlation/AlertGrouper.java` with per-service windows (`pg_advisory_xact_lock(hash(service_id))`, data-model.md `Service.correlation_window_s`, `Alert.membership` `PRIMARY`/`CORRELATED`/`LATE`, `Investigation.follow_up_of`, `Investigation.severity_rank` from the highest member)
- [ ] T160 [US5] Handle resolution and late members in `api/investigation/src/main/java/com/roottrail/investigation/intake/AlertIntakeService.java` and `DeliveryService.java` (`Investigation.auto_resolved`; late-member thread replies via `ChatDelivery.reply`; `RcaReport.version` increments for amendments)
- [ ] T161 [US5] Implement `GET /api/v1/queue` in `api/app/src/main/java/com/roottrail/app/web/QueueController.java` and `ui/apps/web/src/features/queue/QueuePage.tsx`
- [ ] T162 [P] [US5] Add `deploy/local/faults/alert-storm.ps1` (same alert 5× + 3 related within 2 min)
- [ ] T163 [US5] Run quickstart V8 **(needs Docker)**

**Checkpoint**: cost controls in place

---

## Phase 9: User Story 6 - Similar past incidents inform the investigation (Priority: P3)

**Goal**: Similar incidents retrieved from memory (graded and imported) as leads, shown with why
they match and only ranked if current evidence supports them; one-time redacted historical import
seeding memory and the replay benchmark.

**Independent Test**: quickstart V9: dry run, real run, re-run (0 new); canary secret absent; V1
re-run lists the imported similar incident labelled "imported".

### Tests for User Story 6 ⚠️ write first, must fail

- [ ] T164 [P] [US6] Write `api/app/src/test/java/com/roottrail/app/importer/HistoricalImportIT.java`: dry run writes nothing; real run report with imported/skipped/redaction counts; re-run updates only; malformed, duplicate or non-pilot records skipped with reasons; canary secret absent; `IMPORT_RUN` audit (FR-033, SC-012) **(needs Docker)**
- [ ] T165 [P] [US6] Write `api/knowledge/src/test/java/com/roottrail/knowledge/importer/ImportSchemaValidationTest.java` against `contracts/historical-incident-import.v1.schema.json` (incl. zip size and entry-count limits)
- [ ] T166 [P] [US6] Write `api/app/src/test/java/com/roottrail/app/memory/SimilarIncidentRetrievalIT.java`: top-20 cosine then deterministic re-score to top 3 with matching features; a contradicted memory cause is not ranked first and is marked `CONTRADICTED` (FR-015, US6-1/2) **(needs Docker)**

### Implementation for User Story 6

- [ ] T167 [US6] Create `api/app/src/main/resources/db/migration/V10__similar_incident_link.sql` (data-model.md `SimilarIncidentLink.similarity`, `SimilarIncidentLink.rerank_score`, `SimilarIncidentLink.matching_features`, `SimilarIncidentLink.disposition`)
- [ ] T168 [US6] Create `api/app/src/main/resources/db/migration/V11__import_benchmark.sql` (data-model.md `ImportRun.status`, `ImportRun.dry_run`, `ImportRun.counts`, `ImportRun.skipped`; `HistoricalIncident.source_system` + `HistoricalIncident.source_id` unique, `HistoricalIncident.root_cause_category`; `BenchmarkCase.origin`, `BenchmarkCase.replayability`, `BenchmarkCase.active`; `BenchmarkRun.regression`, `BenchmarkRun.waiver`, `BenchmarkRun.baseline_run_id`; `BenchmarkResult`)
- [ ] T169 [US6] Implement `api/knowledge/src/main/java/com/roottrail/knowledge/memory/SimilarIncidentRetriever.java` (implements `SimilarIncidentFinder`; service filter, top-20 cosine, re-score by alert-name overlap, category, recency; top 3 with matching features) (R8)
- [ ] T170 [US6] Use memory leads in the pipeline: offer leads in `HypothesizePhase.java`, set `SimilarIncidentLink.disposition` in `RankCalibrator.java`, render similar incidents (labelled "imported" with source link) in `RcaRenderer.java` and `MattermostChatDelivery.java` (FR-015, US6-4)
- [ ] T171 [US6] Implement the importer in `api/knowledge/src/main/java/com/roottrail/knowledge/importer/` (`BundleReader` for zip/directory with size and entry limits, `ImportValidator`, redaction of every text field and attachment before persistence, upsert by source key, `IncidentMemoryEntry` with `provenance=IMPORTED` and `source_ref`, `BenchmarkCase` `REPLAYABLE`/`LABEL_ONLY`, `ImportRun` report, `IMPORT_RUN` audit) (R6)
- [ ] T172 [US6] Implement `POST /api/v1/admin/imports` (`dryRun`) and `GET /admin/imports/{id}` in `api/app/src/main/java/com/roottrail/app/web/ImportController.java` (OPERATOR + platform-operator group) and the CLI import mode `api/app/src/main/java/com/roottrail/app/importer/ImportCommandRunner.java` with Helm Job `deploy/charts/roottrail/templates/import-job.yaml`
- [ ] T173 [P] [US6] Implement the re-embed job for `IncidentMemoryEntry.embedding_model` changes in `api/knowledge/src/main/java/com/roottrail/knowledge/memory/ReembedJob.java`
- [ ] T174 [P] [US6] Create the sample bundle `eval/cases/synthetic/import-bundle/` (`manifest.json`, `incidents.jsonl` incl. a canary secret, malformed and duplicate lines, `attachments/`) and its zip packaging task
- [ ] T175 [US6] Implement the in-cluster pilot suite in `eval/harness/src/main/java/com/roottrail/eval/PilotSuiteRunner.java` (reads `BenchmarkCase`, writes `BenchmarkRun`/`BenchmarkResult`, regression flag, recorded waiver) and Helm Job `deploy/charts/roottrail/templates/eval-job.yaml` (Principle IV)
- [ ] T176 [P] [US6] Build `ui/apps/web/src/features/imports/ImportsPage.tsx` and `ui/apps/web/src/features/investigations/SimilarIncidents.tsx`
- [ ] T177 [US6] Run quickstart V9 **(needs Docker)**

**Checkpoint**: all user stories independently functional

---

## Phase 10: Polish & Cross-Cutting Concerns

**Purpose**: Retention, MCP, deployment hardening, ADRs and full validation

- [ ] T178 [P] Write `api/app/src/test/java/com/roottrail/app/retention/RetentionIT.java` with a clock override: at +366 d trace/evidence/grade/RCA purged, investigation tombstone `PURGED`, memory, KPI snapshots and all audit events kept without content; at +7 y + 31 d audit partitions dropped with a `RETENTION_PURGE` anchor and chain verification passing; startup rejects `audit-days` < 365 (FR-026, FR-035, SC-011) **(needs Docker)**
- [ ] T179 Implement `api/app/src/main/java/com/roottrail/app/retention/RetentionJob.java` and `PartitionMaintainer.java` (role `roottrail_retention`; weekly partition drop > 365 d; row-wise purge of `hypothesis`, `rca_report`, `grade`, `delivery_attempt`, `alert`; tombstones per data-model.md `Investigation.purged_at`; KPI snapshot before purge; audit partitions older than `roottrail.retention.audit-days` (2557) with anchor event; `CallbackNonce` purge after expiry + 1 day; future partitions created ahead) and the CronJob `deploy/charts/roottrail/templates/retention-cronjob.yaml`
- [ ] T180 [P] Write `api/app/src/test/java/com/roottrail/app/mcp/McpEndpointIT.java`: 401 without bearer token, 403 without operator role, no session cookie accepted, tool list equals contracts/mcp-tools.md, no write tools, calls go through policy/redaction/budget (ad-hoc budget 20 tool calls / 10 min) **(needs Docker)**
- [ ] T181 Implement the MCP server in `api/app/src/main/java/com/roottrail/app/mcp/McpServerConfig.java` (Spring AI MCP server starter, streamable HTTP `/mcp`, tools from `ToolDefinitions`, OIDC resource-server JWT validation, per-service access) (R18, plan P3)
- [ ] T182 [P] Add the internal-only Ingress routing `/mcp` in `deploy/charts/roottrail/templates/ingress-internal.yaml` and assert the public Ingress never routes it (plan P3)
- [ ] T183 [P] Add the ServiceMonitor and finish `values-pilot.yaml` in `deploy/charts/roottrail/templates/servicemonitor.yaml` and `deploy/charts/roottrail/values-pilot.yaml`
- [ ] T184 [P] Write the restore runbook `docs/runbooks/restore.md` (PITR within the 35-day window, re-run `RetentionJob` before serving traffic; plan P5)
- [ ] T185 [P] Write ADR-001 to ADR-018 in `docs/adr/` as listed in plan.md (ADR-001 to ADR-009 plus ADR-010 to ADR-018 for P1-P8 and FR-037 to FR-041)
- [ ] T186 [P] Add the log-safety test `api/app/src/test/java/com/roottrail/app/observability/LogRedactionTest.java` (no secrets or unredacted payloads in JSON logs or span attributes)
- [ ] T187 [P] Add performance checks: intake p95 < 300 ms and investigation list p95 < 1 s at 100k seeded investigations in `api/app/src/test/java/com/roottrail/app/perf/ListAndIntakePerfIT.java` **(needs Docker)**
- [ ] T188 Run the Helm smoke test of quickstart §5 on kind with the CNPG operator (cluster Ready, migration Job Completed, `CREATE TABLE` as `roottrail_app` fails, ServiceAccount get/list only, backup retention `35d`, `/mcp` only internal) and V12 egress check **(needs Docker)**
- [ ] T189 Run quickstart V11 (retention) and the complete V1-V18 sequence; commit the synthetic baseline to `eval/baselines/` **(needs Docker)**
- [ ] T190 Prepare the security-and-risk review package for the `safety` module, connector credential handling and callback signing (constitution Development Workflow) in `docs/security/review-001.md`

---

## Dependencies & Execution Order

### Phase Dependencies

- **Setup (Phase 1)**: no dependencies; T001 (Docker) blocks every task marked **(needs Docker)**
- **Foundational (Phase 2)**: depends on Setup; BLOCKS all user stories
- **US1 (Phase 3, P1)**: after Foundational; no story dependency
- **US7 (Phase 4, P1)**: after Foundational; its enforcement tasks extend US1 files
  (`AlertIntakeService`, `InvestigationWorker`, `AlertGrouper`), so in practice after US1
- **US2 (Phase 5, P2)**: after Foundational; uses `ServiceAccessPolicy` from US7 for scoping
  (without it, falls back to role-only checks)
- **US3 (Phase 6, P2)**: after US7 for the Mattermost callback security (`CallbackSigner`,
  `NonceStore`, Confirm flow) and acknowledgement recorder; web grading only needs Foundational
- **US4 (Phase 7, P2)**: after US1 (`DeliveryService`)
- **US5 (Phase 8, P3)**: after US1 (`AlertGrouper`); independent of US2-US4
- **US6 (Phase 9, P3)**: after US3 (V8 creates `incident_memory_entry`, `MemoryWriter`)
- **Polish (Phase 10)**: after the desired stories

### Story completion order

`Setup → Foundational → US1 → US7 → {US2, US4, US5 in parallel} ; US7 → US3 → US6 → Polish`

### Within each user story

- Tests first (must fail), then migrations/models, services, endpoints, UI, validation run
- Tasks touching the same file are sequential (e.g. `AlertGrouper.java`: US1 → US7 → US5;
  `MattermostIntegrationController.java`: US7 → US3; `DeliveryService.java`: US1 → US4 → US5)

### Parallel Opportunities

- Setup: all [P] tasks after T003-T005 (build files, UI, eval, Helm, compose, CI, ADR index)
- Foundational: all safety tests in parallel; redaction, policy, budget, kill switch and trace
  packages in parallel; LLM gateway, security, observability and Helm templates in parallel
- US1: the four connector contract tests and the four connector implementations in parallel;
  schemas, prompts, tool definitions, injection detector and delivery SPI in parallel
- US7: all six safety ITs in parallel; webhook filter, rate limiter and callback signer in parallel
- After US1 + US7: US2, US4 and US5 can be staffed in parallel; US3 → US6 is the longer chain

---

## Parallel Example: User Story 1

```text
# Contract tests together:
Task: "PrometheusConnectorContractTest in api/connectors/src/test/java/com/roottrail/connectors/prometheus/"
Task: "Elasticsearch/OpenSearch contract tests in api/connectors/src/test/java/com/roottrail/connectors/elasticsearch/"
Task: "KubernetesConnectorContractTest in api/connectors/src/test/java/com/roottrail/connectors/kubernetes/"
Task: "GitConnectorContractTest in api/connectors/src/test/java/com/roottrail/connectors/git/"

# Connector implementations together:
Task: "PrometheusConnector.java", "SearchConnector.java", "KubernetesConnector.java", "GitConnector.java"

# Pipeline building blocks together:
Task: "schemas/*.json", "prompts/*.md + PromptEnvelope.java", "ToolDefinitions.java", "InjectionDetector.java", "delivery/spi/*"
```

## Parallel Example: User Story 7

```text
Task: "KillSwitchLatencyIT", "KillSwitchFailClosedIT", "MattermostCallbackAntiReplayIT",
      "PerServiceAccessIT", "WebhookHardeningIT", "ReadOnlyAuditIT"
Task: "WebhookGuardFilter.java", "SourceRateLimiter.java", "CallbackSigner.java + NonceStore.java"
```

---

## Implementation Strategy

### MVP First (first end-to-end investigation)

1. Phase 1 Setup (install Docker first)
2. Phase 2 Foundational (safety module, SPI, gateway, schema, ArchUnit)
3. Phase 3 US1 → **STOP and VALIDATE** with V1-V4, V14: first end-to-end investigation posted to
   the shadow channel
4. Phase 4 US7 → validate V10, V15-V18: the pilot cannot go live without these controls
   (spec US7 rationale); US1 + US7 is the shadow-mode-ready MVP

### Incremental Delivery

1. US1 → demo RCA in the shadow channel
2. US7 → security sign-off items
3. US2 (trace UI) and US3 (grading + KPIs) → shadow-mode measurement (accuracy gate needs grades)
4. US4 → move services to assist after the accuracy gate
5. US5 → cost control under alert storms
6. US6 → historical import before shadow mode starts (SC-012), then similar-incident leads
7. Polish → retention, MCP, Helm smoke test, full V1-V18

### Parallel Team Strategy

- Team completes Setup + Foundational together (safety packages split across people)
- Then: Dev A US1 pipeline; Dev B US1 connectors; Dev C UI shell and Helm
- After US1 + US7: Dev A US3 → US6; Dev B US5; Dev C US2 + US4

---

## Notes

- [P] tasks = different files, no dependencies on incomplete tasks
- Every change touching connectors' credentials, `safety.policy`, `safety.redaction` or
  `safety.killswitch` needs the security and risk partner's review
- Changes affecting RCA behaviour must run the evaluation harness (eval report as CI artifact)
- Commit after each task or logical group; stop at any checkpoint to validate the story
