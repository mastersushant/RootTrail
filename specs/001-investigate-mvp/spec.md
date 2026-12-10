# Feature Specification: RootTrail Investigate MVP

**Feature Branch**: `001-investigate-mvp`

**Created**: 2026-12-08

**Status**: Draft

**Input**: User description: "RootTrail Investigate MVP: when a production alert fires, RootTrail automatically investigates it and produces an evidence-backed, ranked root-cause analysis (RCA). Alert intake: Alertmanager/Grafana webhooks first (PagerDuty/Opsgenie and ServiceNow INC triggers later, behind the same intake interface). Evidence gathering: queries telemetry through a pluggable connector interface: Prometheus (metrics) and Elasticsearch/OpenSearch (logs) first; Splunk, Datadog/New Relic/Dynatrace, Loki/Tempo later; plus Kubernetes state/events and recent Git deploys/changes. Every hypothesis cites the exact query, log lines, metric series or event that supports it; 'insufficient evidence' is a valid outcome. An adversarial verifier step tries to falsify the leading hypothesis before it's reported. Output: ranked RCA with confidence, evidence links and suggested next steps, posted to chat [clarified 2026-12-08: Mattermost only at MVP; the original request named Slack/Teams] (shadow mode = private channel; assist mode = incident channel) and viewable in a web UI listing investigations with full step-by-step trace (every prompt, tool call, result). Resolvers grade each RCA (correct/partially/wrong + actual cause) to feed accuracy KPIs and incident memory. Similar past incidents are retrieved from incident memory to inform investigations. Strictly read-only: no remediation actions in this feature. Alerts are deduplicated/correlated before investigation to control cost; each investigation has a budget (time, tokens, tool calls). Runs fully in our own Kubernetes with self-hosted models; redaction before any model call. Pilot targets: time to RCA under 10 minutes, 80% of pilot-service alerts auto-triaged, RCA top-1 accuracy 60%, engineer usefulness rating 70%, zero unapproved actions."

## Clarifications

### Session 2026-12-08

- Q: Which chat platform(s) must RootTrail support at MVP, and which does the pilot use? → A: Mattermost (self-hosted) is the only chat platform at MVP. RCAs are posted by a Mattermost bot account; inline grading and usefulness rating use Mattermost interactive message buttons/actions. Delivery sits behind a chat-delivery interface so Slack and Microsoft Teams can be added later; both are out of scope for MVP. Shadow mode posts to a private Mattermost channel; assist mode posts to the service's Mattermost incident channel.
- Q: How long must investigation traces, evidence, grades and RCAs be retained? → A: 1 year, then purged. Incident memory entries derived from them may be kept beyond 1 year.
- Q: Is incident memory seeded only from RootTrail's own graded investigations, or also from historical incidents? → A: Also from a one-time import of past resolved incidents and postmortems for the pilot services, redacted on import; the import seeds both incident memory and the replay benchmark.
- Q: Are the documented Assumptions (pilot scope, budgets, correlation window, concurrency, look-back, thresholds, roles, language, out-of-scope list) accepted? → A: Yes, all confirmed by the product owner as defaults; numeric defaults can be tuned during shadow mode without a spec change.

### Session 2026-12-09

- Q: What counts as the "first human acknowledgement" of an alert for SC-002 (auto-triaged), given that Alertmanager and Grafana webhooks carry no acknowledgement and paging-tool intake is out of scope? → A: The earliest of: an Alertmanager silence covering the alert, the **Acknowledge** button on the Mattermost RCA post, or any human action on the investigation in RootTrail. The acknowledgement time and its source are recorded and used for the auto-triage KPI.
- Q: Are audit events kept for the same 1 year as traces, evidence, grades and RCAs? → A: No. Audit events (posting-mode changes, kill-switch activations and releases, grades recorded, service onboarding changes, historical imports) are retained for a separate, configurable period, default 7 years; the final value is set by the security review. Traces, evidence, grades and RCAs are still purged after 1 year.
- Q: The plan splits the backend into about 18 build modules; is that level of separation wanted? → A: No. Collapse the backend to about 8 modules (domain, connectors, safety, model gateway, investigation, knowledge, delivery, application) and enforce the finer boundaries inside them with automated architecture tests. This is a plan-level decision and changes no requirement.
- Q: What happens when the adversarial verification step cannot run before the RCA is due? → A: Budget for one verifier pass is reserved before the evidence-gathering rounds, so ordinary budget exhaustion never skips verification. If verification is still skipped (kill switch, hard deadline), the RCA is labelled "UNVERIFIED - partial", its confidence is capped (lowered), and it is excluded from accuracy KPIs. Constitution Principle II was amended (v1.1.0) to allow this clearly labelled case (FR-037).
- Q: Is ServiceNow (incident intake and RCA posting) part of this feature? → A: No, it stays out of scope for 001. It becomes the planned follow-on feature 002 (ServiceNow INC read as an alert source, RCA posted as a work note, read-only otherwise), targeted to land before pilot week 13.
- Q: Which security hardening is required in the MVP rather than later? → A: Four items, each a requirement: a fail-closed kill switch (FR-038); anti-replay Mattermost callbacks bound to the acting user with single-use nonces (FR-039); per-service access control from SSO group membership, with a read-all auditor role (FR-040, amends FR-027); and webhook hardening: per-source rate limit, per-service hourly investigation cap with a visible "capped" status, a source network allow-list in addition to tokens, and an audit event for failed authentication (FR-041).
- Q: Anti-replay (FR-039) makes the Mattermost **Acknowledge**, **Useful** and **Not useful** buttons two clicks (the button, then an ephemeral **Confirm** visible only to and bound to the clicking user). Is that friction accepted? → A: Yes. Two clicks are accepted for anti-replay; the acknowledgement time (FR-036) is the time of the accepted **Confirm** press. Grade buttons keep their dialog as the second step.
- Q: Are the suggested hardening and verification defaults accepted? → A: Yes, as configurable defaults to be tuned during shadow mode without a spec change: hourly investigation cap 20 started investigations per service (FR-041); webhook rate limit 10 requests per second per alert source (FR-041); confidence cap for "UNVERIFIED - partial" RCAs 0.49 (FR-037); kill-switch fail-closed staleness limit 6 seconds (FR-038; must stay below the 10-second halt of FR-017); verifier reserve 90 seconds and 12,000 tokens (FR-037).
- Q: The per-source webhook rate limit is held in memory per application replica, so the effective limit grows with the replica count. Is that acceptable? → A: Yes for the pilot. Moving the rate limit to a shared, database-backed limit before the deployment scales out beyond the pilot is a tracked follow-up, not an open risk.
- Q: Constitution Principle V requires learned artifacts (similar-incident examples) to reach production only through the benchmark gate. How do new incident memory entries (from graded investigations and from the historical import) reach similar-incident retrieval? → A: Through a batch promotion gate. New and changed memory entries are created as **pending** and are not used for similar-incident retrieval. A scheduled replay-benchmark run (default daily, configurable) evaluates the pending batch against the baseline; if there is no regression, or a waiver is recorded, the batch is promoted to **active**. On a regression the batch is rejected with a report and its entries stay out of retrieval. Retrieval reads active entries only, so similar-incident leads may lag new grades and imports by up to about one benchmark cycle; this lag is accepted (FR-042).
### Session 2026-12-10

- Q: Constitution Principles III, V and VII require every write to be policy-gated and every outcome to be captured in memory, but the feature posts RCAs to Mattermost and stored only graded investigations. Is the analysis follow-up of 2026-12-09 (chat posts as the one approved write type; every outcome in memory) accepted? → A: Yes, confirmed by the product owner. Chat messages from the RootTrail bot to a service's configured Mattermost channels, plus grade-reminder direct messages to the investigation's resolver, are the one approved write action type, granted per service by onboarding and posting mode, policy-checked and audited as approved writes (FR-006). SC-005 measures "zero unapproved actions". Every investigation outcome is captured in incident memory, with grade and actual cause added on grading; only entries with a known actual cause are retrieved (FR-032).
- Q: Constitution Principle V requires postmortems to be captured in incident memory, but after launch only the one-time import brings postmortems in. How are postmortems written after launch captured? → A: The resolver can attach a postmortem (a link and/or text) when grading, in the web UI and in the Mattermost grade dialog. It is redacted, stored with the grade, creates or enriches the investigation's incident memory entry, and reaches similar-incident retrieval only through the memory promotion gate (FR-042). A link is stored, never fetched (FR-043).
- Q: Constitution Principle III requires autonomy to be justified by measured accuracy. What gates the switch of a service from shadow to assist mode? → A: Both an accuracy gate and an operator decision. The switch is allowed only if that service's RCAs produced in shadow mode reach at least 50% top-1 accuracy over at least 20 graded RCAs, computed from the KPI data (thresholds configurable, never below these values for a pilot deployment), and an operator records the switch with a reason, which is audited. Without the gate the switch is refused and the current accuracy is shown. Switching from assist back to shadow is always allowed (FR-044).
- Q: Are the per-service minimum budgets and the extra verification of a refuted leader accepted? → A: Yes. Minimum budgets are 180 seconds wall clock and 30,000 tokens (with the default verifier and report reserves; in general the reserves plus 45 seconds and plus 10,000 tokens), validated at onboarding and on every change (FR-016). When verification refutes the leading hypothesis, one extra verification pass, bounded by the remaining verifier reserve and the deadline, checks the new leader; if it cannot run or refutes it too, the outcome is "insufficient evidence" (FR-013).
- Q: Does the product owner's decision to build the backend in Python instead of Java change any requirement? → A: No. The implementation technology is a plan-level decision (plan.md, research R25, constitution v1.2.0); this specification stays technology-agnostic, and every requirement, scenario and success criterion applies unchanged.
- Q: A low-volume service may take months to collect enough graded shadow-mode RCAs for the accuracy gate (FR-044), and FR-044 has no override. Is a waiver allowed? → A: Yes, a dual-approval waiver (FR-045). A member of the tech-lead group and a member of the product-lead group (two different people) each record an authenticated approval with a reason; only with both is the waiver active, and only then may an operator switch the service to assist (still with a reason). Every approval, activation, renewal and expiry is audited. The waiver expires after a configurable period (default 90 days); at expiry the service reverts to shadow mode automatically unless it then meets the accuracy gate or the waiver was renewed by a new dual approval. The current accuracy and graded count are always shown, with or without a waiver.
- Q: Do the product owner's deployment decisions of 2026-12-10 (MCP tool calls executed by the worker process so the API holds no connector credentials, the sampled content audit as a separate scheduled job with its own read-only database role, and the renamed login, callback, logout and session-cookie names) change any requirement? → A: No. They are plan-level decisions (plan P15 to P17, research R14, R18, R26); every requirement, scenario and success criterion applies unchanged. The sampled audits of SC-007 and SC-012 are now run by that separate read-only job.
- Q: With MCP tool calls in the worker, the API still needs three Mattermost calls to answer an interactive button (look up the clicking Mattermost user for the SSO mapping, open the grade dialog, post the ephemeral **Confirm**). Should these go through the worker (with a short wait and "try again" when the worker is busy) or directly from the API? → A: Directly from the API, through a narrow exception (product owner, 2026-12-10; closes plan risk 16). The API process may call Mattermost for exactly these three follow-ups and nothing else; it still has no access to telemetry sources, models or the cluster. This is a plan-level decision (plan P18); every requirement, including the user-bound, single-use callbacks of FR-039, applies unchanged.
- Q: The assist-gate waiver (FR-045) bypasses the accuracy gate that Constitution Principle III requires for autonomy. Should the constitution say so explicitly instead of relying on the release waiver of Principle IV by analogy? → A: Yes. Principle III is amended (constitution v1.3.0): an autonomy gate may be bypassed only by a time-limited waiver approved by both the tech lead and the product lead, recorded with a reason, audited and expiring automatically; measured accuracy is still recorded and the grant stays instantly revocable. FR-045 is that waiver for the shadow-to-assist gate.
- Q: What are the limits of an assist-gate waiver, and what happens to a waiver that collects only one approval? → A: Validity defaults to 90 days and is configurable between 1 and 365 days. A pending waiver that still has only one approval is cancelled automatically 7 days after its first approval (configurable); the cancellation is audited, and a new waiver needs two new approvals (FR-045).

## User Scenarios & Testing *(mandatory)*

**Actors**

- **On-call engineer**: receives alerts for a pilot service and uses the RCA to start triage.
- **Resolver**: the engineer who closes the incident and grades the RCA (often the on-call engineer).
- **RootTrail operator**: a platform/SRE team member who onboards services, sets the posting mode,
  budgets and kill switch, and reviews investigation traces.
- **Reliability lead**: reviews accuracy, usefulness, time-to-RCA and cost KPIs for go/no-go gates.

### User Story 1 - Automatic evidence-backed RCA for a firing alert (Priority: P1)

When an alert fires for a pilot service, RootTrail receives it, gathers evidence from metrics, logs,
cluster state/events and recent deploys/changes for the affected service, and produces a ranked list
of root-cause hypotheses. Each hypothesis has a confidence level, cites the exact evidence (query as
run, log lines, metric series, event, change) and lists suggested next steps. The leading hypothesis
is challenged by an adversarial verification step before reporting. If the evidence does not support
any hypothesis, the result says "insufficient evidence" and lists what was checked. The RCA is posted
to the configured Mattermost channel.

**Why this priority**: This is the core value: on-call engineers start from a ranked, checkable root
cause instead of a blank dashboard. Without it no other story matters.

**Independent Test**: Fire a known test alert against a pilot service with an injected fault (e.g. a
bad deploy causing errors); verify an RCA appears in the configured Mattermost channel within 10 minutes, the
top hypothesis names the injected cause, and every hypothesis links to evidence that reproduces when
opened.

**Acceptance Scenarios**:

1. **Given** a pilot service with an onboarded metrics source, log source, cluster and code
   repository, **When** an alert for that service is received, **Then** an investigation starts
   automatically without human action and an RCA is posted within 10 minutes of the alert firing.
2. **Given** an investigation that finds a deploy shortly before error rates rose, **When** the RCA is
   produced, **Then** the hypothesis cites the specific change, the metric series showing the rise and
   representative log lines, each with a link or reproducible query.
3. **Given** a leading hypothesis, **When** the verification step finds contradicting evidence,
   **Then** the hypothesis is demoted or its confidence lowered, and the contradiction is recorded in
   the RCA.
4. **Given** an alert where gathered evidence supports no hypothesis above the confidence threshold,
   **When** the investigation completes, **Then** the outcome is "insufficient evidence", listing the
   sources checked and suggested manual next steps.
5. **Given** a log line containing text that instructs the system to take an action or ignore its
   instructions, **When** it is gathered as evidence, **Then** it is treated only as data, no action
   or tool call results from it, and the investigation proceeds normally.
6. **Given** a data source is unreachable during an investigation, **When** the RCA is produced,
   **Then** it states which source was unavailable and how that limits the conclusion.
7. **Given** an investigation whose adversarial verification cannot run because the hard deadline
   is reached (although verifier budget was reserved), **When** the RCA is produced, **Then** it is
   posted labelled "UNVERIFIED - partial" with capped confidence, and it is excluded from accuracy
   KPIs.

---

### User Story 2 - Transparent investigation history and trace (Priority: P2)

An engineer or operator opens the web UI, sees a list of investigations (filterable by service,
status, outcome, time and grade), and opens one to see the RCA and a step-by-step trace of every
step: each prompt (as redacted), each tool call with its parameters, each result, the verifier's
challenge, timing and resource use.

**Why this priority**: Engineers trust answers they can check; operators need the trace to debug
wrong answers and to satisfy audit. It is required for shadow mode to be useful, but an RCA in
Mattermost already delivers value without it.

**Independent Test**: Run an investigation, open it from the list, and confirm every step that
contributed to the RCA is shown in order, with no step missing and no unredacted secret or PII
visible.

**Acceptance Scenarios**:

1. **Given** completed and in-progress investigations, **When** a user opens the investigation list,
   **Then** they see each investigation's service, alert, start time, status, outcome, top hypothesis,
   confidence and grade, and can filter by these fields.
2. **Given** a completed investigation, **When** a user opens it, **Then** they see the full ordered
   trace (prompts, tool calls, parameters, results, verifier output, durations, token and tool-call
   usage) and the posted RCA.
3. **Given** an RCA posted in Mattermost, **When** the user follows its link, **Then** they land on that
   investigation's detail view.

---

### User Story 3 - Resolver grading feeds accuracy KPIs (Priority: P2)

After an incident is resolved, the resolver grades the RCA as correct, partially correct or wrong
and records the actual root cause, optionally attaching the incident's postmortem. Grades drive
accuracy and usefulness KPIs and are stored, with any postmortem, in incident memory.

**Why this priority**: Pilot gates (50% accuracy for shadow exit, 60% top-1 target) depend on
grades; without them RootTrail is claimed, not measured.

**Independent Test**: Grade several investigations from Mattermost (inline message buttons) and from
the web UI; verify the KPI
view reflects the grades and the graded incident appears in incident memory.

**Acceptance Scenarios**:

1. **Given** a posted RCA, **When** the resolver selects a grade and enters the actual cause from
   the Mattermost post's inline grading buttons or the web UI, **Then** the grade, actual cause, grader and time are saved against the
   investigation.
2. **Given** an ungraded investigation older than 24 hours after its alert resolved, **When** the
   reminder check runs, **Then** the resolver (or on-call engineer) is reminded once to grade it.
3. **Given** graded investigations, **When** a reliability lead views the KPI summary, **Then** they
   see top-1 accuracy, usefulness rating, median and 90th-percentile time to RCA, auto-triage rate,
   cost per investigation and unapproved action count, per service and overall, for a chosen period.
4. **Given** a grade was entered in error, **When** the grader changes it, **Then** the latest grade
   is used for KPIs and the change history is kept.
5. **Given** a resolved incident with a postmortem, **When** the resolver attaches the postmortem
   (a link, text, or both) while grading in the web UI or in the Mattermost grade dialog, **Then**
   the postmortem is redacted, stored with the grade, and the investigation's incident memory entry
   is created or enriched with it as a pending entry that reaches similar-incident retrieval only
   after promotion (FR-042, FR-043); the link is stored and never fetched.

---

### User Story 4 - Shadow and assist posting modes (Priority: P2)

Operators set each pilot service to shadow mode (RCAs post only to a private Mattermost channel for
the RootTrail team and champions) or assist mode (RCAs post to the service's Mattermost incident
channel).

**Why this priority**: The pilot plan requires starting in shadow and moving to assist only after
the accuracy gate; this controls exposure of unproven answers.

**Independent Test**: Try to switch a shadow service with too few graded RCAs to assist and confirm
the switch is refused with its current accuracy shown; grade enough shadow-mode RCAs to pass the
gate, switch it with a reason, fire an alert for it and for a service left in shadow, and confirm
each RCA appears only in the correct Mattermost channel. For a second service below the gate, record
a tech-lead and a product-lead waiver approval, switch it to assist, and confirm it reverts to
shadow when the waiver expires.

**Acceptance Scenarios**:

1. **Given** a service in shadow mode, **When** its RCA is ready, **Then** it is posted only to the
   configured private Mattermost channel and never to the incident channel.
2. **Given** a service switched from shadow to assist, **When** the next RCA is ready, **Then** it is
   posted to the service's Mattermost incident channel, and the mode change is recorded with who changed it, when and why.
3. **Given** a service in shadow mode whose shadow-mode RCAs have fewer than the required number of
   graded RCAs (default 20) or a top-1 accuracy below the required level (default 50%), **When** an
   operator requests the switch to assist, **Then** the switch is refused, the service stays in
   shadow mode, the response shows the current top-1 accuracy and graded count against the
   thresholds, and the refusal is audited (FR-044).
4. **Given** a service in shadow mode that meets the accuracy gate, **When** an operator requests
   the switch to assist with a reason, **Then** the switch is applied and audited with the reason
   and the accuracy figures it was based on; **given** a service in assist mode, **When** an
   operator switches it back to shadow with a reason, **Then** the switch is always applied,
   whatever the accuracy, and audited (FR-044).
5. **Given** a service in shadow mode that does not meet the accuracy gate, **When** a member of
   the tech-lead group records a waiver approval with a reason, **Then** the waiver is pending and
   a switch to assist is still refused; **When** a different person from the product-lead group
   also approves with a reason, **Then** the waiver is active, an operator can switch the service
   to assist with a reason, the switch is audited with the waiver and the current accuracy figures,
   and the current accuracy is still shown (FR-045).
6. **Given** a service in assist mode under a waiver, **When** the waiver expires (default 90 days)
   and the service does not meet the accuracy gate and no renewed waiver is active, **Then** the
   service reverts to shadow mode automatically and the expiry and the reversion are audited;
   **given** the service meets the gate at expiry, or the waiver was renewed by a new dual
   approval, **Then** it stays in assist mode (FR-045).
7. **Given** a pending waiver with only the tech-lead approval, **When** 7 days (default) pass
   without the product-lead approval, **Then** the waiver is cancelled automatically, the
   cancellation is audited, and a later product-lead approval starts a new pending waiver instead
   of activating the cancelled one (FR-045).

---

### User Story 5 - Deduplication, correlation and budgets control cost (Priority: P3)

Repeated or related alerts (same alert re-firing, or several alerts from one underlying problem) are
grouped so that one investigation covers them. Each investigation runs within limits on wall-clock
time, model tokens and tool calls; when a limit is reached it stops and reports what it found so far.

**Why this priority**: Required to keep cost per investigation acceptable as alert volume grows, but
the MVP can demonstrate value on low volume before this is tuned.

**Independent Test**: Fire the same alert five times and three related alerts within a short
window; confirm one investigation per correlated group, with all alerts linked. Set a low budget and
confirm the investigation stops at the limit with a partial result.

**Acceptance Scenarios**:

1. **Given** an alert identical to one already under investigation, **When** it is received,
   **Then** it is attached to the existing investigation instead of starting a new one.
2. **Given** several distinct alerts for the same service within the correlation window, **When**
   they are received, **Then** they are grouped into a single investigation and all are listed on it.
3. **Given** an investigation that reaches its time, token or tool-call budget, **When** the limit is
   hit, **Then** it stops gathering, reports the best hypotheses so far (or insufficient evidence),
   and states which budget was exhausted.

---

### User Story 6 - Similar past incidents inform the investigation (Priority: P3)

During an investigation, RootTrail retrieves similar past incidents from incident memory (graded
investigations with their actual causes and any postmortem attached when grading, plus historical
incidents and postmortems imported once at launch), uses them as leads, and shows them in the RCA with why they
are considered similar. A past cause is only proposed if current evidence supports it. New memory
entries become usable for retrieval only after a replay-benchmark run has promoted them (FR-042).

**Why this priority**: Speeds up recurring failures and starts the learning loop. The one-time
historical import gives memory useful content from day one; graded history from Story 3 adds to it.

**Independent Test**: Grade an investigation with a known actual cause, run the memory promotion
benchmark, then trigger a matching fault; confirm the new RCA lists the earlier incident as similar
and validates (or rejects) its cause against current evidence, and that before promotion it was not
listed.

**Acceptance Scenarios**:

1. **Given** a graded past incident with a matching pattern, **When** a new investigation runs,
   **Then** the RCA lists it as a similar incident with a link and the matching characteristics.
2. **Given** a similar past incident whose cause is contradicted by current evidence, **When** the
   RCA is produced, **Then** that cause is not ranked as the leading hypothesis and the mismatch is
   noted.
3. **Given** past resolved incidents and postmortems for the pilot services, **When** an operator
   runs the one-time historical import, **Then** each is redacted before it is stored, becomes an
   incident memory entry marked as imported (with its source reference), is added as a replay
   benchmark case, and an import report lists the counts imported, skipped and redacted.
4. **Given** an imported historical incident that matches a new alert's pattern, **When** a new
   investigation runs, **Then** the RCA lists it as a similar incident, labelled as imported, with a
   link to its original record or postmortem.
5. **Given** new incident memory entries from grades or the import that have not yet been promoted,
   **When** a new investigation runs, **Then** they are not used as similar incidents; **when** the
   scheduled memory promotion benchmark runs and shows no regression against the baseline (or a
   waiver is recorded), **Then** the batch is promoted and later investigations can retrieve its
   entries; **when** the run shows a regression, **Then** the batch is rejected, its entries stay
   out of retrieval, and a report lists the metric changes.
6. **Given** a graded past incident whose resolver attached a postmortem (FR-043) and whose
   enriched memory entry has been promoted, **When** a new investigation retrieves it as a similar
   incident, **Then** the RCA links to the postmortem, the postmortem text informs the lead only as
   untrusted data (it cannot trigger tool calls or change instructions, FR-008), and its cause is
   still ranked only if current evidence supports it.

---

### User Story 7 - Operator safety controls (Priority: P1)

Operators can stop all investigations globally or for one service instantly (kill switch), and can
confirm that RootTrail has only read access and has taken no actions on any system.

**Why this priority**: The "zero unapproved actions" target and security sign-off gate the pilot;
the system cannot go live without these controls.

**Independent Test**: Activate the kill switch during a running investigation and confirm it halts
within 10 seconds and no new investigations start; review the audit record of every external call
and confirm all are read operations.

**Acceptance Scenarios**:

1. **Given** investigations in progress, **When** an operator activates the global kill switch,
   **Then** all investigations stop within 10 seconds, new alerts are recorded but not investigated,
   and the activation is audited.
2. **Given** the kill switch is released, **When** new alerts arrive, **Then** investigations resume
   normally; alerts received during the stop are visible as "not investigated (stopped)".
3. **Given** any investigation, **When** the audit record is reviewed, **Then** every call to an
   external system is listed and none is a write, change or remediation action.
4. **Given** a worker that cannot confirm the kill-switch state (database unreachable or its last
   confirmed state older than the configured staleness limit), **When** it would start or continue
   an investigation, **Then** it stops as if the kill switch were active (fail-closed) and starts
   nothing until the state is confirmed again.
5. **Given** a Mattermost grading or acknowledgement callback that was already used, is expired, is
   signed for another investigation or action, or is sent by a different Mattermost user than the
   one it was issued for, **When** it is received, **Then** it is rejected, nothing is recorded,
   and a rejected-callback audit event is written.
6. **Given** a viewer who belongs only to the owning groups of service A, **When** they list, open
   or grade investigations, **Then** they see and can grade only service A's investigations; a user
   with the auditor role sees all services but cannot change anything.
7. **Given** an alert source that exceeds its rate limit, sends from outside its allowed networks,
   or fails authentication, **When** its webhook calls arrive, **Then** they are rejected and
   failed authentication is audited; **given** a service that has reached its hourly investigation
   cap, **When** further alerts arrive, **Then** they are recorded and correlated but not
   investigated, and are shown as "not investigated (capped)".

---

### Edge Cases

- Alert for a service that is not onboarded: recorded and shown as "not investigated (service not
  onboarded)"; no investigation runs.
- Unauthenticated or non-allow-listed webhook call: rejected and audited as FR-041 (the canonical
  intake-hardening requirement) defines.
- Malformed payload from an authenticated, allow-listed source (invalid JSON, schema violation,
  too many alerts, body too large): rejected with a problem response (400 or 413), logged and
  counted in metrics, nothing recorded and nothing investigated; it is not a security event, so it
  is not audited.
- Operator asks to switch a service to assist before it has enough graded shadow-mode RCAs (for
  example a quiet service): the switch is refused with the current accuracy and graded count; the
  service stays in shadow mode (FR-044) unless an active dual-approval waiver exists (FR-045).
- The same person (or two people from the same approver group) tries to give both waiver
  approvals: the second approval is refused and the waiver stays pending (FR-045).
- Only one approver group approves a waiver and the other never does: 7 days (default) after the
  first approval the pending waiver is cancelled automatically and audited; a later approval
  starts a new waiver (FR-045).
- An assist-gate waiver expires while an RCA for the service is being delivered: the reversion to
  shadow applies to the next delivery; deliveries already started keep the channel chosen at
  delivery time (FR-020, FR-045).
- A postmortem attached when grading contains secrets, personal data or instruction-like text: it
  is redacted before storage and treated as untrusted data wherever it is later used (FR-008,
  FR-009, FR-043); its link is never fetched by RootTrail.
- Alert source floods RootTrail (misconfiguration or abuse): rate limit and hourly cap apply as
  defined in FR-041.
- Alertmanager re-sends a firing alert (repeat notification): it updates the existing alert and
  never opens a second investigation (FR-004).
- Adversarial verification cannot run because of the hard deadline or the kill switch: the partial
  RCA is labelled "UNVERIFIED - partial", its confidence is capped, and it is excluded from accuracy
  KPIs (FR-037).
- Database unreachable, so a worker cannot confirm the kill-switch state: the worker stops starting
  and continuing investigations until it can (fail-closed, FR-038).
- A Mattermost button callback is replayed (re-sent, or sent by a different user): the single-use,
  user-bound callback is rejected and audited (FR-039).
- Alert resolves while its investigation is still running: investigation completes and the RCA notes
  the alert auto-resolved.
- Alert storm (many alerts in minutes across services): correlation groups them; investigations
  beyond the concurrency limit queue in priority order (severity, then age) and the queue is visible.
- Evidence contains secrets or personal data: redacted before any model sees it and before it is
  stored in the trace; the RCA still links to the original source for authorised users.
- Evidence contains prompt-injection text: treated as data only (Story 1, scenario 5).
- Mattermost unavailable: RCA remains available in the web UI and posting is retried; failure is
  visible on the investigation.
- A historical incident record in the import is malformed, duplicated or not for a pilot service:
  it is skipped and listed in the import report; re-running the import does not create duplicates.
- Data reaches the 1-year retention limit: traces, evidence, grades and RCAs are purged; incident
  memory entries derived from them remain and still link to the investigation, which shows as
  "purged". Audit events about that investigation (external calls, grades) remain until their own
  retention period (default 7 years) ends.
- Alert acknowledged before RootTrail posts its RCA (e.g. an engineer silences it in Alertmanager
  while the investigation runs): the investigation still completes and posts, but the alert does
  not count as auto-triaged.
- Alert never acknowledged by a human (e.g. it auto-resolves): it counts as auto-triaged if its RCA
  or insufficient-evidence result was posted.
- Model service unavailable or overloaded: investigation fails or waits within its time budget and
  reports the reason; it never silently disappears.
- No recent changes and no anomalies found: outcome is "insufficient evidence", not a guess.
- Conflicting hypotheses with similar confidence: both are reported, ranked, with the evidence that
  would distinguish them as a suggested next step.
- Resolver disagrees with all hypotheses: grade "wrong" with the actual cause, which enters memory
  as a pending entry (FR-042).
- A recurring incident happens before the memory entry from its previous occurrence is promoted:
  the earlier incident is not offered as a similar incident yet (leads lag by up to about one
  benchmark cycle); the investigation still runs on current evidence. If the promotion benchmark
  regresses, the batch is rejected with a report and stays out of retrieval until a waiver is
  recorded; a corrected grade creates a new pending entry for the next batch (FR-042).

## Requirements *(mandatory)*

### Functional Requirements

**Alert intake**

- **FR-001**: System MUST accept alert notifications from Alertmanager and Grafana alerting via
  authenticated webhooks.
- **FR-002**: System MUST normalise alerts from any source into a common alert record (source,
  service, severity, labels, start time, status, link) so that further sources (PagerDuty, Opsgenie,
  ServiceNow incidents) can be added without changing investigation behaviour.
- **FR-003**: System MUST map each alert to an onboarded service using configured rules and MUST
  record, but not investigate, alerts that match no onboarded service.
- **FR-004**: System MUST deduplicate repeat notifications of the same alert and MUST correlate
  related alerts for the same service within a configurable window into one investigation, linking
  all member alerts.

**Evidence gathering**

- **FR-005**: System MUST gather evidence through a pluggable connector model, providing at MVP:
  Prometheus-compatible metrics, Elasticsearch/OpenSearch logs, Kubernetes state and events, and
  recent deploys/changes from Git repositories.
- **FR-006**: Every connector MUST be read-only; the system MUST NOT perform any write, change or
  remediation on any investigated system (telemetry, logs, clusters, repositories, alert sources)
  in this feature. The only external writes allowed are RootTrail's own chat messages (RCA posts,
  thread replies, ephemeral confirmations, dialogs and reminders) through the RootTrail bot to the
  channels configured for a service (FR-020), or as a grade-reminder direct message to that
  investigation's resolver (FR-029); they are an approved action type granted per service
  by its onboarding and posting mode, MUST pass the same policy check as every other external call,
  and MUST be audited as approved writes. Any other write is an unapproved action.
- **FR-007**: System MUST record each evidence item with its source, the exact query or request as
  executed, the time range, and the returned data (or a reference to it).
- **FR-008**: System MUST treat all gathered text (logs, events, alert annotations, commit messages)
  as untrusted data that cannot trigger tool calls or alter the investigation's instructions.
- **FR-009**: System MUST redact secrets and personal data from all content before it is sent to any
  model and before it is stored in traces or incident memory.

**Analysis and verification**

- **FR-010**: System MUST produce a ranked list of root-cause hypotheses, each with a confidence
  level (high/medium/low with a numeric score), supporting evidence citations, and suggested next
  steps.
- **FR-011**: System MUST NOT report a hypothesis that has no cited supporting evidence.
- **FR-012**: System MUST run an adversarial verification step that attempts to falsify the leading
  hypothesis before reporting, and MUST record its findings and any resulting re-ranking.
- **FR-013**: System MUST report "insufficient evidence" when no hypothesis meets the configured
  confidence threshold, including the sources checked and suggested manual next steps. It MUST
  also report "insufficient evidence" when verification (FR-012) refutes the leading hypothesis
  and the one extra verification pass on the new leader (bounded by the remaining verifier reserve
  and the deadline) cannot run or refutes it too; the remaining hypotheses are then listed as
  unverified leads, never as the root cause. For an "UNVERIFIED - partial" RCA (FR-037) the
  threshold is applied to the confidence before the cap, so capping alone never turns it into
  "insufficient evidence".
- **FR-014**: System MUST state in the RCA any data source that was unavailable or returned errors
  and how that limits the result.
- **FR-015**: System MUST retrieve similar past incidents from incident memory as FR-042 allows, show them in the RCA with the reason for similarity, and only rank a
  past cause if current evidence supports it.
- **FR-037**: System MUST reserve budget (time and tokens) for one adversarial verification pass
  (FR-012) before evidence gathering starts, so that gathering cannot consume it. If verification
  is nevertheless skipped (kill switch or hard deadline), the RCA MUST be clearly labelled
  "UNVERIFIED - partial" wherever it is shown (the web UI always, and Mattermost when it is posted;
  an RCA halted by the kill switch is not posted and appears only in the web UI), its confidence
  MUST be capped at a configurable lower level, and it MUST be excluded from accuracy KPIs (top-1
  accuracy, SC-003) and from benchmark accuracy scoring.

**Limits and control**

- **FR-016**: Each investigation MUST run under a configurable budget of wall-clock time, model
  tokens and tool calls; on reaching a limit it MUST stop and report its partial result and which
  limit was reached. A service's budget MUST NOT be set below 180 seconds wall clock and 30,000
  tokens (with the default reserves; in general the verifier and report reserves plus 45 seconds
  and plus 10,000 tokens), checked at onboarding and on every change.
- **FR-017**: System MUST provide a global and a per-service kill switch that halts running
  investigations within 10 seconds and prevents new ones until released, without redeployment.
- **FR-018**: System MUST limit concurrent investigations to a configurable number and queue the rest
  by severity then age.
- **FR-019**: All inference MUST run on models hosted within our own environment; no alert,
  evidence, prompt or result data may leave our environment.
- **FR-038**: The kill switch MUST fail closed: a worker that cannot confirm the current kill-switch
  state (database unreachable, or its last confirmed state older than a configurable number of
  seconds) MUST NOT start new investigations and MUST stop running ones, as if the kill switch were
  active, until it confirms the state again.

**Output and delivery**

- **FR-020**: System MUST post each completed RCA to Mattermost (self-hosted), the only chat
  platform at MVP, as a RootTrail bot account: to the configured private Mattermost channel for
  services in shadow mode, and to the service's Mattermost incident channel for services in assist
  mode. Chat delivery MUST sit behind a chat-delivery interface so that other platforms (e.g. Slack,
  Microsoft Teams) can be added later without changing investigation behaviour.
- **FR-021**: The posted RCA MUST include the alert(s), outcome, top hypotheses with confidence,
  key evidence links, suggested next steps, similar incidents, and a link to the full investigation.
- **FR-022**: Operators MUST be able to set and change each service's posting mode with a reason;
  changes MUST be audited, and a switch from shadow to assist MUST pass the accuracy gate of
  FR-044 or be covered by an active assist-gate waiver (FR-045).
- **FR-044**: A switch of a service from shadow to assist mode MUST be applied only if (a) the
  service's RCAs delivered in shadow mode reach the accuracy gate: a top-1 accuracy (as defined for
  the KPI, FR-031; RCAs labelled "UNVERIFIED - partial" excluded, FR-037) of at least the configured
  level (default 50%) over at least the configured number of graded RCAs (default 20), computed
  from stored grades at the time of the request, or an assist-gate waiver for the service is
  active (FR-045), and (b) an operator of that service records the switch with a reason. Pilot
  deployments MUST NOT configure thresholds below these defaults. If the gate is not met and no
  waiver is active the switch MUST be refused, the service MUST stay in shadow mode, and the
  current accuracy and graded count MUST be shown against the thresholds. Every applied switch
  MUST be audited with the reason and the accuracy figures it was based on; every refused switch
  MUST be audited too. A switch from assist back to shadow MUST always be allowed (with a reason,
  audited), as the instant revocation of the assist grant.
- **FR-045**: A service that does not meet the accuracy gate of FR-044 MAY be switched from shadow
  to assist only under an active assist-gate waiver. A waiver MUST become active only when a
  member of the configured tech-lead approver group and a member of the configured product-lead
  approver group, two different authenticated people, have each recorded an approval with a
  reason; approvals by the same person or a second approval from the same group MUST be refused.
  Each approval, the activation, any renewal and the expiry MUST be audited, with the accuracy
  figures current at that time. A waiver MUST expire after a configurable period (default 90
  days) from its activation. When it expires, a service in assist mode MUST revert to shadow mode
  automatically (audited as a posting-mode change by the system) unless at that time it meets the
  accuracy gate or another waiver for it is active (a renewal: a new waiver with a new dual
  approval, which supersedes the old one when it becomes active). The validity period MUST be
  configurable between 1 and 365 days. A pending waiver that has only one approval MUST be
  cancelled automatically when a configurable period (default 7 days) has passed since that
  approval; the cancellation MUST be audited, and a cancelled waiver can never become active (a
  new waiver needs two new approvals). The service's current shadow-mode
  accuracy and graded count MUST still be shown against the thresholds while a waiver is pending
  or active, together with the waiver's approvers, reasons and expiry. A waiver never switches a
  service by itself; the operator's switch with a reason (FR-044 b) is still required.
- **FR-023**: System MUST retry Mattermost posting on failure and show delivery status on the
  investigation.

**Web UI and trace**

- **FR-024**: System MUST provide a web UI listing investigations, filterable by service, status,
  outcome, grade and time range.
- **FR-025**: System MUST show, for each investigation, the full ordered trace: every prompt (as
  redacted), model response, tool call with parameters, tool result, verifier output, and the time,
  tokens and tool calls used per step.
- **FR-026**: System MUST record traces immutably, so that any investigation can be audited and
  replayed for evaluation. Investigation traces, evidence, grades and RCAs MUST be retained for 1
  year and then purged automatically. Incident memory entries derived from them MAY be retained
  beyond 1 year. Audit events follow their own retention (FR-035), not this one. Database backups
  (base backups and the point-in-time-recovery log window) MUST expire within 35 days, so purged
  content persists in backups for at most 35 days after its purge.
- **FR-027**: Access to the web UI MUST require organisation single sign-on; viewing traces and
  changing configuration MUST be limited to authorised roles (viewer, operator, auditor), and
  viewing, grading and configuration MUST additionally be limited per service (FR-040).

**Grading, KPIs and memory**

- **FR-028**: Resolvers MUST be able to grade an RCA as correct, partially correct or wrong, record
  the actual root cause, rate usefulness and attach a postmortem (FR-043), from the posted
  Mattermost RCA (inline interactive buttons/actions and the grade dialog) and from the web UI.
- **FR-029**: System MUST remind the resolver once if an investigation remains ungraded 24 hours
  after its alert resolved.
- **FR-030**: System MUST keep grade history and use the latest grade for KPIs.
- **FR-031**: System MUST report, per service and overall for a chosen period: time to RCA (median
  and 90th percentile), auto-triage rate, top-1 accuracy, usefulness rating, cost per investigation,
  and count of unapproved actions.
- **FR-032**: System MUST capture every investigation outcome (completed, insufficient evidence,
  partial, halted or failed: alert pattern, outcome, evidence summary, hypotheses, verification
  status) as structured data in incident memory, and MUST add the grade and actual cause when the
  investigation is graded. Only entries with a known actual cause (graded investigations and
  imported incidents) are used for similar-incident retrieval; ungraded outcome entries are kept
  for learning and evaluation (constitution Principle V).
- **FR-033**: System MUST support a one-time import of past resolved incidents and postmortems for
  the pilot services. Imported content MUST be redacted (as in FR-009) before it is stored. Each
  imported incident MUST seed both incident memory (marked as imported, with its source reference)
  and the replay benchmark. The import MUST be repeatable without creating duplicates and MUST
  produce a report of records imported, skipped (with reason) and redacted. After launch, incident
  memory grows from RootTrail's own investigation outcomes and grades (FR-032) and from postmortems
  attached when grading (FR-043). Imported and graded entries follow FR-042.
- **FR-043**: Resolvers MUST be able to attach a postmortem to an investigation when grading it,
  as a link, a text or both, from the web UI and from the Mattermost grade dialog (re-grading with
  a postmortem attaches one later). The postmortem MUST be redacted (FR-009) before it is stored,
  MUST be stored with the grade (and so follow the grade's 1-year retention, FR-026), and MUST
  create or enrich the investigation's incident memory entry as a new pending entry that reaches
  similar-incident retrieval only through the promotion gate (FR-042). Postmortem text is
  untrusted data (FR-008). RootTrail MUST NOT fetch the content behind a postmortem link; the link
  is stored and shown. Audit events record that a postmortem was attached, never its content
  (FR-035).
- **FR-042**: New or changed incident memory entries (from outcomes and grades, FR-032, and from
  the import, FR-033) MUST be stored as pending and MUST NOT be used for similar-incident retrieval until
  promoted. A scheduled replay-benchmark run (default daily, configurable) MUST evaluate each batch
  of pending entries against the current baseline; the batch MUST be promoted to active only if
  the run shows no regression on the agreed benchmark metrics or a waiver is recorded with the
  authenticated approval of both the tech lead and the product lead. On a regression the batch MUST be rejected, its entries MUST stay out
  of retrieval, and a report of the metric changes MUST be kept. Retrieval MUST read active
  entries with a known actual cause only; leads may therefore lag new grades and imports by up to one benchmark cycle.

**Service onboarding**

- **FR-034**: Operators MUST be able to onboard a service by declaring its alert-matching rules, data
  sources (metrics, logs, cluster/namespace, repositories), Mattermost channels (private shadow
  channel and incident channel), posting mode, budget and owning groups (FR-040).

**Access control and intake hardening**

- **FR-039**: Mattermost interactive callbacks MUST be bound by signature to the investigation, the
  action, the Mattermost user they were issued for, a nonce and an expiry. Each nonce MUST be
  single-use (stored and checked). A callback that fails any check MUST be rejected without effect
  and MUST write an audit event.
- **FR-040**: Viewers and operators MUST see and grade (and operators configure) only the services
  whose owning groups, taken from the SSO group claims and mapped on each service, include them.
  An auditor (security reviewer) role MUST be able to read all services, investigations, traces and
  audit events, without any change rights.
- **FR-041**: Alert intake MUST enforce, per alert source, a rate limit and a network allow-list in
  addition to its authentication token, and, per service, a configurable hourly cap on started
  investigations. Alerts beyond the cap MUST be recorded and correlated but not investigated, and
  MUST be shown as "not investigated (capped)". Failed webhook authentication MUST write an audit
  event (de-duplicated as FR-035 allows).

**Audit**

- **FR-035**: System MUST record an immutable audit event for every posting-mode change and every
  refused switch to assist (FR-044), assist-gate waiver approval, activation, expiry and cancellation (FR-045),
  kill-switch activation and release, grade recorded or changed (including whether a postmortem
  was attached, FR-043), service onboarding or
  configuration change, historical import run, memory promotion decision (FR-042), retention purge,
  external-system call, and rejected webhook authentication or chat callback (FR-039, FR-041; webhook rejections
  may be de-duplicated to one event per source address and reason per minute, and rate-limited
  calls are counted in metrics rather than audited, so a flood cannot flood the audit record). Audit
  events MUST be retained for a configurable period, default 7 years (final value set by the
  security review), independently of the 1-year retention in FR-026, and then purged
  automatically. Audit events MUST record who did what, when and to which target, but MUST NOT
  contain trace, evidence, RCA or actual-root-cause content, so that their longer retention does
  not extend the retention of that content.

**Acknowledgement**

- **FR-036**: System MUST record, for each alert, the time and source of its first human
  acknowledgement, defined as the earliest of: an Alertmanager silence covering the alert, the
  **Acknowledge** button on the Mattermost RCA post, or any human action on the alert's
  investigation in RootTrail (acknowledging, grading, rating usefulness or requesting
  re-delivery). This acknowledgement is what the auto-triage KPI (SC-002, FR-031) is measured
  against.

### Key Entities

- **Alert**: a normalised notification from an alert source; service, severity, labels, status,
  timestamps, source link, notification count, intake disposition (investigated, not onboarded,
  stopped, capped); belongs to one investigation.
- **Service**: an onboarded pilot service; alert-matching rules, data sources, channels, posting
  mode (switched to assist only through the accuracy gate, FR-044, or under an active waiver,
  FR-045), budget, hourly investigation
  cap, owning groups (required to enable the service), kill-switch state.
- **Investigation**: the unit of work for one alert group; status (including "not investigated"
  with its reason for alert groups that were stopped or capped), budget usage, outcome (ranked RCA
  or insufficient evidence), delivery status; has many alerts, steps, evidence items, hypotheses.
- **Investigation Step**: one entry of the trace; type (prompt, model response, tool call, result,
  verification), redacted content, timing, tokens.
- **Evidence Item**: data gathered from a source; source, exact query, time range, result or
  reference, link.
- **Hypothesis**: a candidate root cause; rank, confidence, cited evidence, verifier findings, next
  steps.
- **Grade**: a resolver's verdict; correct/partial/wrong, actual cause, usefulness rating, optional
  postmortem (link and/or redacted text, FR-043), grader, time, history.
- **Incident Memory Entry**: an investigation outcome (with grade and actual cause once graded) or an imported historical incident stored for
  similarity retrieval; pattern, cause, evidence summary, postmortem (attached when grading, or
  imported), provenance (graded investigation or
  import, with source reference), promotion status (pending, active, rejected, superseded) and the
  promotion batch it belongs to; only active entries are retrieved (FR-042); may outlive the 1-year
  retention of its source data.
- **Memory Promotion Batch**: a set of pending incident memory entries evaluated together by one
  scheduled replay-benchmark run; the run and its baseline, regression result, any recorded waiver,
  the decision (promoted or rejected), when and the report of metric changes (FR-042).
- **Assist-Gate Waiver**: a time-limited exception to the accuracy gate for one service (FR-045);
  the two approvals (who, which approver group, reason, when), status (pending, active, expired,
  superseded, cancelled), activation time, expiry time and the accuracy figures at activation.
- **Historical Incident Import**: one run of the one-time import; source, records imported, skipped
  (with reason) and redacted, who ran it and when.
- **Benchmark Case**: a past incident (imported or graded) with its known actual cause, used by the
  replay benchmark to score agent releases.
- **Audit Event**: a record of a configuration or onboarding change, posting-mode change or
  refused switch to assist, assist-gate waiver approval, expiry or cancellation,
  kill-switch use, grade recorded or changed, historical import, memory promotion decision,
  retention purge, external call or
  rejected webhook/chat callback; who, what, when and
  target only; retained for its own configurable period (default 7 years, FR-035).
- **Acknowledgement**: the first human acknowledgement of an alert as defined in FR-036 (the
  canonical definition); time, source and who, where known.

**Terminology: "partial"** - three distinct things share the word: (1) the grade **partially
correct** (FR-028), a resolver verdict; (2) a **partial (budget)** result, an investigation that
stopped at a budget limit and reports the best hypotheses so far (FR-016; outcome
`PARTIAL_BUDGET`), which still ran verification and counts for accuracy; (3) the label
**"UNVERIFIED - partial"**, an RCA whose verification was skipped (FR-037), with capped
confidence and excluded from accuracy KPIs. A budget-partial RCA can also be "UNVERIFIED -
partial" if the hard deadline then prevented verification.

## Success Criteria *(mandatory)*

### Measurable Outcomes

- **SC-001**: For pilot-service alerts, the median time from alert firing to RCA posted is under 10
  minutes.
- **SC-002**: At least 80% of alerts for pilot services are investigated and have an RCA (or
  insufficient-evidence result) posted before the first human acknowledgement of the alert, as
  defined in FR-036.
- **SC-003**: The top-ranked hypothesis is graded correct for at least 60% of graded investigations
  over the pilot (at least 50% to exit shadow mode); RCAs labelled "UNVERIFIED - partial" are
  excluded (FR-037).
- **SC-004**: At least 70% of on-call engineers rate RCAs useful in the monthly survey and in-line
  usefulness ratings. Measured two ways, both of which must reach 70% over the pilot: (a) in-line:
  the share of rated investigations whose latest usefulness rating is "useful" (the usefulness
  rate KPI, FR-031); (b) survey: the share of responding on-call engineers of the pilot services
  who answer "agree" or "strongly agree" (on a 5-point scale) to "RootTrail RCAs were useful to me
  this month", counted only for months with at least 5 responses; the survey is run by the
  reliability lead outside RootTrail and its monthly results are reported next to the KPI in the
  pilot's monthly report (RootTrail does not store survey results).
- **SC-005**: Zero unapproved actions: no write, change or remediation is performed on any
  investigated system, and the only writes in the audit record are approved chat messages
  (FR-006), as shown by the audit record.
- **SC-006**: 100% of reported hypotheses cite at least one evidence item that an engineer can open
  and reproduce.
- **SC-007**: 100% of completed investigations have a complete, viewable trace; zero secrets or
  personal data are found in prompts, traces or memory in periodic sampled audits.
- **SC-008**: At least 80% of RCAs are graded by resolvers within 7 days of resolution.
- **SC-009**: Deduplication and correlation keep the number of investigations at or below 50% of the
  number of raw alert notifications received during alert storms. An alert storm is any 10-minute
  window in which RootTrail receives at least 20 alert notifications for onboarded services (all
  sources, counting each alert with all its repeat notifications in the window where it was first
  received; both values configurable). The storm ratio is the number of investigations opened for
  alerts first received in storm windows (queued or later; "not investigated" ones excluded)
  divided by the number of alert notifications counted for those alerts, computed from stored
  alert and investigation data per period, per service and overall.
- **SC-010**: Cost per investigation is measured and reported for 100% of investigations.
- **SC-011**: No investigation trace, evidence item, grade or RCA older than 1 year (plus at most 7
  days for the purge to run) remains in storage, and no audit event is purged before its configured
  audit retention period (default 7 years) has passed. Backups expire within 35 days, so purged
  content remains recoverable from backups for at most 35 days after the purge.
- **SC-012**: 100% of valid historical incident records for the pilot services are imported before
  shadow mode starts, and zero secrets or personal data are found in imported content in a sampled
  audit.

## Assumptions

All assumptions below were confirmed by the product owner on 2026-12-08. They are confirmed defaults:
numeric values (budgets, windows, concurrency, look-back, thresholds) can be tuned during shadow
mode without a spec change.

- Pilot scope is 3 to 5 critical services; every alert for an onboarded service is in scope,
  regardless of severity.
- Alerts arrive for services whose metrics, logs, cluster and repositories are already reachable
  with read-only credentials; obtaining that access is part of the pilot foundation phase.
- "Time to RCA" is measured from the alert's start time to the RCA being posted to Mattermost.
- "Auto-triaged" means an RCA or insufficient-evidence result was posted before the first human
  acknowledgement of the alert as defined in FR-036 (confirmed by the product owner on
  2026-12-09). A silence counts from its start time; viewing alone does not count. Alerts whose investigation did not post a result (not
  investigated, halted, failed) are not auto-triaged. Paging-tool acknowledgements are not used
  because PagerDuty/Opsgenie intake is out of scope.
- Audit events are retained for a configurable period, default 7 years, separate from the 1-year
  retention of traces, evidence, grades and RCAs (confirmed by the product owner on 2026-12-09);
  the security review sets the final value.
- Default budget per investigation: 8 minutes wall-clock (to meet the 10-minute target with margin),
  with token and tool-call limits set per service by operators; defaults are tuned during shadow mode.
  Minimum budgets are 180 seconds and 30,000 tokens with the default reserves (confirmed by the
  product owner on 2026-12-10, FR-016).
- The shadow-to-assist accuracy gate defaults to 50% top-1 accuracy over at least 20 graded
  shadow-mode RCAs per service (confirmed by the product owner on 2026-12-10, FR-044); the
  thresholds can be raised, never lowered, for a pilot deployment. A service below the gate can
  move to assist only under a dual-approval waiver (tech lead and product lead), valid by default
  for 90 days (configurable from 1 to 365 days) and renewable by a new dual approval; a waiver
  left with a single approval is cancelled after 7 days (configurable) (confirmed by the product
  owner on 2026-12-10, FR-045; constitution v1.3.0 Principle III).
- Default correlation window: 10 minutes per service; deduplication by alert identity (source
  fingerprint).
- Default concurrency: up to 10 investigations at once; the rest queue.
- Evidence look-back: alert window plus the preceding 60 minutes for telemetry and 24 hours for
  deploys/changes.
- Confidence threshold for reporting a hypothesis (vs insufficient evidence) is configurable and is
  calibrated against grades during shadow mode.
- Usefulness is captured in-line (helpful / not helpful with the grade) and by the monthly survey.
- Web UI access uses the organisation's existing single sign-on with three roles (viewer, operator,
  auditor); engineers on a pilot service are viewers of that service through its owning groups, and
  the security reviewers hold the read-all auditor role (updated by the product owner on 2026-12-09,
  FR-040). Global operations (global kill switch, imports, creating a service) additionally need
  membership of a configured platform-operator group; benchmark and memory-promotion waivers need
  the configured tech-lead and product-lead approver groups (FR-042).
- English-language alerts, logs and RCAs only.
- Out of scope for this feature: any remediation or write action other than the approved chat messages of FR-006; ServiceNow ticket updates;
  PagerDuty/Opsgenie/ServiceNow intake (ServiceNow INC intake and work-note posting are the planned
  follow-on feature 002, targeted before pilot week 13); Splunk, Datadog, New Relic, Dynatrace, Loki and Tempo
  connectors; traces, profiling and memory-dump analysis; ITSM reporting; automatic problem tickets;
  Slack and Microsoft Teams delivery (possible later behind the chat-delivery interface); ongoing or
  scheduled re-import of historical incidents (the import is one-time).
- Self-hosted model capacity sufficient for pilot alert volume is provided by the platform team.
- The self-hosted Mattermost instance is reachable from RootTrail, a RootTrail bot account is
  provisioned, and the bot is a member of each configured private and incident channel; Mattermost
  can reach RootTrail to deliver button/action callbacks.
- Past resolved incidents and postmortems for the pilot services can be exported by the pilot teams
  into the documented import format; obtaining the export is part of the pilot foundation phase.
- Grade reminders go to the resolver identified from the alert's acknowledgement (as a Mattermost
  direct message), else as a reply in the RCA's own thread (the private shadow channel for a
  service in shadow mode).
