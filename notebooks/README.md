# RootTrail onboarding course: AIOps by doing

A one-week course (plus two operations days) for new team members who are new to AIOps. You learn how production incidents
are noticed, investigated and fixed, and how RootTrail automates the investigation, by running
RootTrail's own code in Jupyter notebooks.

![RootTrail in one picture](images/roottrail-in-one-picture.svg)

## Who this is for

You know basic Python and can use a terminal. You have **not** done on-call before, and you have
not used Prometheus, Kubernetes or large language models in depth. That is fine: every term is
explained the first time it appears, and the [glossary](#glossary) below collects them all.

## The week

| Day | Notebooks | Topic | Mode |
|---|---|---|---|
| 1 | [00 · Setup and tour](00_setup_and_tour.ipynb) | check your machine, what RootTrail does, the repo layout, tests, specs | offline (+ optional live checks) |
| 1 | [01 · AIOps fundamentals](01_aiops_fundamentals.ipynb) | metrics, logs, traces, events, changes; golden signals; SLI/SLO; alerts; MTTR | offline |
| 2 | [02 · Anatomy of an incident](02_anatomy_of_an_incident.ipynb) | alert → triage → investigation → RCA → fix → postmortem; dedup, grouping, late alerts, the hourly cap | offline |
| 2 | [03 · RootTrail architecture](03_roottrail_architecture.ipynb) | packages, data flow, pipeline phases, trace, history API and audit log, import contracts | offline |
| 3 | [04 · Connectors and evidence](04_connectors_and_evidence.ipynb) | the connector SPI, Prometheus/Elasticsearch/Kubernetes/Git, evidence records | offline |
| 3 | [05 · Safety guardrails](05_safety_guardrails.ipynb) | redaction, policy, kill switch, budgets, read-only design, prompt injection, roles, signed buttons, webhook hardening | offline |
| 4 | [06 · AI investigation](06_ai_investigation.ipynb) | LLM basics, the model gateway, planner, hypotheses, verifier, confidence | offline (+ optional live) |
| 4 | [07 · Live incident lab](07_live_incident_lab.ipynb) | break the demo app and watch RootTrail investigate it end to end | live |
| 5 | [08 · Capstone](08_capstone.ipynb) | measure RCA quality with the eval harness, write a postmortem, next steps | offline |
| 6 | [09 · The learning loop](09_learning_loop.ipynb) | grading, KPIs, acknowledgements, incident memory, similar incidents, historical import, promotion and release gates | offline |
| 7 | [10 · Operating RootTrail](10_operating_roottrail.ipynb) | shadow/assist modes and waivers, budgets and the queue, retention, MCP, content audit, runbooks | offline |

Plan about half a day per notebook, with time to read the code they point to. Days 1-5 are the core course and end
with the capstone; days 6 and 7 build on it (09 reuses 08's baselines and waivers) and are for anyone who will grade
RCAs or operate RootTrail.

## Install and start Jupyter

From the repository root, in PowerShell or any terminal:

```powershell
uv sync --group notebooks                     # the workspace packages + Jupyter, nbclient, matplotlib
uv run python -m poethepoet sac-fix           # Windows only (Smart App Control), after every uv sync
uv run python -m jupyterlab notebooks         # opens JupyterLab in your browser
```

Then open `00_setup_and_tour.ipynb` and run the cells from top to bottom with **Shift+Enter**.

Notes:

- [uv](https://docs.astral.sh/uv/) installs Python 3.13 and every dependency into `.venv`; you do
  not need to install Python yourself.
- On Windows, always run tools as `uv run python -m <tool>`. Smart App Control blocks the `.exe`
  launchers in `.venv\Scripts`, and the `sac-fix` task renames SQLAlchemy's compiled extensions it
  would block.
- The notebooks find the repository root themselves, so you can also open them from VS Code.

## Offline and live notebooks

Each notebook declares its mode in its metadata (`"roottrail": {"mode": "offline"}` or `"live"`).

- **Offline** notebooks need no network, Docker, GPU, model server or database. They use recorded
  data: connector results recorded from the local stack
  (`backend/packages/safety/tests/redaction/recorded/`) and the eval harness's synthetic cases
  (`eval/cases/`). They run in under two minutes and CI runs them on every pull request.
- A few offline notebooks have **optional live cells**. A first cell sets `LIVE` by probing a local
  port with a 1-second timeout; live cells print `skipped: local stack not running` when it is
  `False`.
- The **live** notebook (07) needs the local stack and RootTrail running.

### Live-stack prerequisites

Everything is described in [deploy/local/README.md](../deploy/local/README.md). In short, you need
Docker Desktop, kind and kubectl, git, several GB of free RAM, and Ollama serving a local model
(`qwen3:8b` by default). Then:

```powershell
pwsh deploy/local/scripts/up.ps1               # Prometheus, Alertmanager, Elasticsearch, Grafana, Mattermost, podinfo, Postgres
pwsh deploy/local/scripts/kind-demo.ps1        # Kubernetes (kind) and the demo Git repository
pwsh deploy/local/scripts/run-roottrail.ps1    # RootTrail api (:8080) and worker
```

Use `127.0.0.1` rather than `localhost` in your own code: on Windows `localhost` may try IPv6
first and add a delay.

## Checking the notebooks (for contributors)

```powershell
uv run python -m poethepoet notebooks                                   # all notebooks
uv run python scripts/dev/run_notebooks.py notebooks/01_aiops_fundamentals.ipynb   # just one
```

`scripts/dev/run_notebooks.py` fails if any notebook is saved with outputs or execution counts,
and executes every offline notebook without saving. Before you commit a notebook, use
**Edit → Clear Outputs of All Cells** and save. Diagrams live in `images/` as draw.io sources
(`*.drawio`) with an exported `*.svg` next to them.

## Glossary

| Term | Meaning |
|---|---|
| **127.0.0.1 vs localhost** | `127.0.0.1` is your own machine over IPv4. The course always uses it, because on Windows `localhost` may try IPv6 first and add a ~2 s delay. (see 00, 07) |
| **4xx / 5xx** | HTTP status code families: 4xx means the client sent something wrong (e.g. 429 Too Many Requests), 5xx means the server failed. Alerts usually watch 5xx. (see 01, 04) |
| **Acceptance scenario** | A *Given / When / Then* example in a spec: a starting state, an action, the expected result. Scenarios become tests. (see 00) |
| **Acknowledgement (ack)** | The moment a human first takes an incident: the Mattermost **Acknowledge** button, any RootTrail action (a grade, the UI's acknowledge), or an Alertmanager **silence** that covers the alert. It decides the auto-triage KPI. (see 09) |
| **ADR** | Architecture decision record: a short document in `docs/adr/` that records one design decision and why it was made. (see 08) |
| **AIOps** | Using machine learning and language models to help run production systems, for example to investigate alerts. (see 01) |
| **Alert** | A rule that watches a signal and notifies people when it crosses a threshold, for example "more than 10% of requests fail". (see 01) |
| **Alert fatigue** | When alerts fire so often, or for so little, that people stop paying attention and miss the real ones. (see 01) |
| **Alert key** | RootTrail's identity for an alert: a SHA-256 hash of source type, source name and fingerprint. Deduplication works on it. (see 01, 02) |
| **Alert rule** | A Prometheus rule with a PromQL expression, a `for:` duration and labels such as `severity`; when it stays true long enough, the alert fires. (see 02, 07) |
| **Alertmanager** | The Prometheus component that receives firing alerts, groups them and sends notifications (here: a webhook to RootTrail). (see 02) |
| **Allow-list** | A list of what is permitted; everything else is denied by default. RootTrail's tools, HTTP paths, Kubernetes calls and git commands are all allow-listed. (see 05) |
| **Analyst** | The model role that proposes up to five root-cause hypotheses, each citing evidence. (see 06) |
| **Anchor (audit)** | The hash of the last audit event in a dropped partition, stored in the `RETENTION_PURGE` event, so the remaining chain still verifies. (see 03, 10) |
| **Annotation** | Human-readable text on an alert (summary, description, runbook link). Unlike labels, annotations are not part of the alert's identity. (see 02) |
| **API process (`roottrail-api`)** | The RootTrail process that faces the network: webhook intake, UI and chat callbacks. It holds no connector or model credentials. (see 03) |
| **Append-only** | A table you can only add rows to, never change or delete. RootTrail's trace and audit tables are append-only in the database itself. (see 03) |
| **Approver group** | One of the groups in `roottrail.benchmark.waiver.approver-groups` (a tech lead group and a product lead group); a waiver needs one approval from each, by two different people. (see 09, 10) |
| **Assist accuracy gate** | The rule for switching a service from shadow to assist mode: at least 20 graded shadow RCAs in 90 days and top-1 accuracy of at least 0.50, or an active dual-approval waiver (90 days). (see 10) |
| **Assist mode** | The posting mode in which RCAs go to the service's incident channel, next to the alert; allowed only through the assist accuracy gate. Going back to shadow is always instant. (see 10) |
| **Audit event** | A hash-chained, metadata-only record of what people and the system did: logins, setting and posting-mode changes, kill-switch flips, grades, rejected callbacks, imports, waivers, purges and external calls (`audit_event` table, kept ~7 years). (see 03, 05, 10) |
| **Baseline** | The scores of the last accepted release for a benchmark suite; a new run must not fall below them by more than the tolerance. (see 08) |
| **Benchmark case** | A frozen, replayable incident: the alert, recorded evidence, a human label and the recorded outcome. The `synthetic` suite has five made-up cases (`syn-bad-deploy`, ...); the `pilot` suite grows from graded investigations and imported incidents (`REPLAYABLE` or `LABEL_ONLY`). (see 00, 08, 09) |
| **Blameless** | The rule that a postmortem describes systems and decisions, never "who broke it". The fix is to change the system. (see 02, 08) |
| **Blast radius** | How much damage a bug or breach in one part can do. RootTrail keeps it small by giving the API no investigation secrets. (see 03) |
| **Budget** | Per-investigation limits on wall-clock time, model tokens, tool calls and refinement rounds, enforced by the `BudgetLedger`. (see 00, 05) |
| **Burn rate** | How fast an incident spends the error budget: error rate ÷ (1 − SLO). 1 means exactly on budget. (see 01) |
| **Calibration** | A system is calibrated when its confidence matches reality: "high confidence" answers are right most of the time. RootTrail's *calibrated confidence* is the model's score adjusted by fixed rules from the verifier's verdict; grades measure how well it works. (see 06, 08, 09) |
| **Canary** | Rolling a change out to a small share of traffic first, so a bad deploy hurts few users before it is caught. (see 08) |
| **Capability** | One kind of question a connector can answer, such as `METRICS_RANGE_QUERY`, `LOGS_SEARCH` or `K8S_EVENTS`. (see 04) |
| **Change** | Something people altered: a commit, a deploy, a config change. Most incidents follow one. (see 01) |
| **Change cause** | The `kubernetes.io/change-cause` annotation on a rollout that says why it happened; the demo writes the Git commit there. (see 01, 04) |
| **CI** | Continuous integration: the automatic checks (lint, types, import contracts, tests, notebooks, eval gate) that run on every change. (see 00, 08) |
| **CIDR** | A way to write a network range, like `10.20.0.0/16`. Each alert source lists the CIDRs it may call from; others get 403. (see 05) |
| **Citation** | A hypothesis's reference to evidence labels (`E2`, `E3`). No citation, no claim; unknown labels are removed. (see 04, 06) |
| **Composition root** | The one place (`roottrail_app`) where concrete classes are chosen and wired together; everywhere else sees only interfaces. (see 03) |
| **Confidence band** | HIGH (score ≥ 0.75), MEDIUM (≥ 0.50) or LOW. The top hypothesis is reported as the root cause only if it also reaches the service's confidence threshold (e.g. 0.50). (see 06, 08) |
| **Connector** | A small read-only adapter that lets RootTrail query one external system (Prometheus, Elasticsearch, Kubernetes, Git). (see 04) |
| **Constitution** | `.specify/memory/constitution.md`: the project's non-negotiable principles, such as "every claim cites evidence". (see 08) |
| **Container** | A packaged, isolated running program. Docker runs containers on your machine; Kubernetes runs them in a cluster. (see 00, 01) |
| **Content audit** | A sampled, independent scan of stored data for secrets and personal data, run as a CronJob with the read-only `roottrail_auditor` role and two rule sets; the report holds metadata only, exit 1 means a finding. (see 10) |
| **Context window** | How much text a model can look at in one go, measured in tokens (about 40 000 for `qwen3:8b`). (see 06) |
| **Contract (import-linter)** | A written architecture rule that CI checks on every import. The main one is *layers*: app → (investigation, knowledge, delivery) → llm → safety → connectors → domain; a package may only import packages below it. (see 03) |
| **Contradicted lead** | A similar past incident whose cause today's evidence contradicts (`CONTRADICTED`): its hypothesis is ranked below every non-contradicted one and never reported as the root cause. (see 09) |
| **Correlation / grouping** | Putting related alerts (same service, same time) into one investigation instead of many. Alertmanager also groups alerts (`group_by`) before sending them. (see 01, 02) |
| **Cosine similarity** | How closely two embeddings point in the same direction: 1 means the same meaning, 0 unrelated. Used to find similar past incidents. (see 09) |
| **Counter** | A metric that only goes up, such as total requests served; `rate()` turns it into per-second values. (see 01) |
| **Decorator** | A wrapper with the same interface as the thing it wraps, which adds a check before or after passing the call on. (see 03, 05) |
| **Deduplication (dedup)** | Recognising a repeat notification of an alert that is already known, so it creates no new work. (see 01, 02) |
| **Defence in depth** | Several independent locks on the same door, so one bug or misconfiguration does not open it (e.g. scope checked twice, guards plus RBAC). (see 04, 05) |
| **Deployment** | A Kubernetes object that says "keep N pods of image X running"; changing it creates a new ReplicaSet. Also, loosely, a deploy (shipping a new version). (see 01, 04) |
| **Docker** | The tool that runs containers; the local demo stack is a set of Docker containers (Docker Desktop on Windows). (see 00, 07) |
| **Elasticsearch** | The log store RootTrail searches (OpenSearch is its fork). Logs are JSON *documents* in *indices*, often one per day; an *index pattern* such as `podinfo-logs-*` searches many at once. (see 04) |
| **Embedding** | A list of numbers (1024 here) that a model computes for a text so that similar meanings get similar lists. Incident memory signatures are embedded in the worker. (see 09) |
| **Error budget** | The amount of failure an SLO allows (1 − SLO), for example 1% of requests for a 99% SLO. (see 01) |
| **Error signature** | A log message with its variable parts (numbers, IPs, ids) masked, so thousands of similar lines collapse into one line with a count. (see 04) |
| **Eval harness** | RootTrail's benchmark (`eval/`): recorded cases with known answers, replayed and scored to measure RCA quality. The default *replay runner* needs no model, so CI can run it. (see 00, 08) |
| **Event** | Something the platform reports, such as a Kubernetes pod being restarted or an image pulled. Kubernetes events expire after about an hour. (see 01, 04) |
| **Evidence** | A query result (metric series, log lines, event, change) that a hypothesis cites. Each is stored as an *evidence item* labelled `E1`, `E2`, ... with the exact query, time range, status, records and a source link; `E1` is the alert group. (see 04, 06) |
| **Evidence status** | `OK` or `EMPTY` (citable: an empty answer is still a fact) versus `ERROR`, `TIMEOUT`, `DENIED`, `REDACTION_FAILED` (not citable; they become limitations). (see 04) |
| **Fail closed** | When a safety mechanism itself breaks, stop rather than let data through, like a door that locks when the power fails. (see 05) |
| **Fake** | A stand-in for a real system in tests or offline notebooks, such as a scripted model, a `FixtureConnector` or an in-memory store. (see 02, 04, 06) |
| **Feature flag** | A setting that turns a code path on or off without a new deploy; flipping one is a change like any other. (see 01) |
| **Fingerprint** | A stable hash of an alert's label set (Alertmanager's, or computed by RootTrail); it goes into the alert key. (see 01, 02) |
| **Firing / pending / resolved** | An alert rule that is true is *pending*; after the `for:` duration it is *firing* and goes to Alertmanager; when it stops it is *resolved*. (see 02, 07) |
| **Fixture (recorded data)** | Real query results saved (and scrubbed) from an earlier run, so tests and notebooks can replay them offline. (see 02, 04, 08) |
| **Flapping** | An alert that goes firing → resolved → firing again and again. Since Phase 8 RootTrail keeps it on one alert row and one investigation while that investigation is open and for the correlation window after; good alert rules still avoid it with a `for:` clause and margins. (see 02, 07) |
| **Follow-up investigation** | A new investigation for an alert that arrives just after an RCA and is more severe than the original; it points back with `follow_up_of`. (see 02) |
| **`for:` clause** | The time an alert rule must stay true before it fires (30 s in the demo), so a short blip does not page anyone. (see 01, 02) |
| **Functional requirement (FR)** | A numbered "System MUST ..." rule in a spec (`FR-001`); code comments cite them. (see 00) |
| **Gate (release gate)** | A step that compares a benchmark run with the last accepted one and fails if any gated metric (top-1, top-3, citation validity, injection pass rate) regressed beyond its tolerance, unless a waiver accepts it. CI gates the synthetic suite; a Helm pre-upgrade hook gates each pilot release, and the first release with no baseline passes and becomes it. (see 08, 09) |
| **Git** | The version control system that records changes as *commits* (who, when, which files, a message) on *branches*. RootTrail reads a read-only mirror and never pushes. (see 04) |
| **Golden signals** | Latency, traffic, errors and saturation: the four things to watch for every service. (see 01) |
| **GPU** | The graphics card that runs a local model; the model must fit in its memory (12 GB in the lab) or it becomes very slow. (see 06, 07) |
| **Grade reminder** | One message per ungraded investigation, 24 h after it resolved: a direct message to the resolver, or a reply in the RCA thread in the shadow channel only. (see 09) |
| **Grading** | A human (the resolver) marking an RCA `CORRECT`, `PARTIALLY_CORRECT` or `WRONG`, with the actual cause unless correct, plus *Useful / Not useful*. Grades are redacted and append-only (the latest counts) and feed the KPIs, the assist gate, incident memory and the pilot benchmark. (see 00, 08, 09) |
| **Grafana** | The dashboard tool for metrics; evidence source links can open the same query in Grafana. (see 04) |
| **`group_by`** | The Alertmanager setting for which labels put alerts in the same notification (here `alertname` and `service`); `group_wait` and `group_interval` set how long it waits for related alerts and how often it sends updates. (see 02, 07) |
| **Guardrail** | A control that keeps a system within safe limits even when something goes wrong: a bug, a bad prompt, a confused model or an attacker. (see 05) |
| **Hallucination** | A model stating something that sounds right but is not supported by the data, such as an invented log line or a citation that does not exist. Its cousin *overconfidence* is a wrong answer that sounds sure. (see 01, 06) |
| **Hash chain** | Records where each *hash* (SHA-256, a fingerprint of data) includes the previous record's hash, so editing a step in the middle breaks every link after it. A copy of a recent hash kept elsewhere (an *anchor*) protects the end. (see 03) |
| **Health endpoint** | A cheap URL that answers "are you ready?". *Liveness* means the process is alive; *readiness* means it can do its job now. (see 07) |
| **Helm chart** | A package of Kubernetes configuration; RootTrail's is in `deploy/charts/`. (see 00) |
| **Historical import** | Loading past incidents (from Jira, Confluence, ...) as a bundle (`manifest.json` + `incidents.jsonl`), validated and redacted line by line, into incident memory (`PENDING`) and the pilot benchmark. (see 09) |
| **HLD** | High-level design: the architecture document in `docs/hld/HLD.md`. (see 00, 08) |
| **HMAC** | A hash that needs a secret key; RootTrail uses it to make pseudonyms that cannot be reversed or joined across investigations. (see 05) |
| **Hourly cap** | `max_investigations_per_hour` (default 20) per service; beyond it alerts are still recorded but marked `NOT_INVESTIGATED` with reason `CAPPED`. (see 02, 10) |
| **Hypothesis** | A proposed root cause, with a confidence level and the evidence it cites. (see 04, 06) |
| **Import-linter** | The tool that checks which Python packages may import which, from contracts in `pyproject.toml`. (see 00, 03) |
| **Incident** | An unplanned event in which a service does not work as its users expect (it is slow, returns errors, is down or loses data), or soon will not. (see 01, 02) |
| **Incident commander (IC)** | In a big incident, the one person who coordinates (assigns tasks, decides, communicates) instead of debugging. (see 02) |
| **Incident lifecycle** | Detect → triage → investigate → mitigate → resolve → learn. RootTrail helps most with *investigate*. (see 02) |
| **Incident memory** | RootTrail's store of past incidents and their real causes (graded investigations and imported incidents). New entries are `PENDING` until the memory promotion gate makes them `ACTIVE`; only `ACTIVE` entries are offered as similar past incidents. (see 00, 03, 09) |
| **Injection flag** | A mark set when the injection detector finds suspicious instructions in evidence. It flags, it never blocks, so an attacker cannot hide evidence. (see 05) |
| **Insufficient evidence** | An allowed, honest outcome (`INSUFFICIENT_EVIDENCE`): "I don't know, here is what I checked" instead of a guess. (see 02, 06) |
| **Intake** | The first step: receive an alert webhook, validate, redact, route, deduplicate and group it, and queue an investigation. (see 00, 02) |
| **Investigation** | One RootTrail run on a group of alerts, from `QUEUED` to an outcome such as an RCA. (see 02) |
| **Investigation pipeline** | The code-driven state machine that runs an investigation's *phases*: CONTEXT → PLAN → GATHER (→ REFINE) → HYPOTHESIZE → VERIFY → RANK → REPORT → DELIVER. (see 03, 06) |
| **Investigation status** | Where a run is: `RECEIVED`, `QUEUED`, `RUNNING`, `REPORTING`, `COMPLETED`, or `HALTED`, `FAILED`, `NOT_INVESTIGATED`, and finally `PURGED`. (see 02) |
| **JSON Schema** | A machine-readable description of the allowed fields and types of a JSON object. Model replies are *structured output*: JSON that must match one, validated with Pydantic and retried once. (see 06) |
| **Kill switch** | The big red button: a human halts all agent activity, or one service's, within seconds. If its state is unknown, RootTrail treats it as on. (see 00, 05) |
| **kind** | "Kubernetes in Docker": a tiny Kubernetes cluster on your laptop, used in the live lab. (see 07) |
| **KPI** | Key performance indicator: a number the team agrees to watch, such as time to RCA, top-1 accuracy, 7-day grading rate or auto-triage rate. RootTrail computes them from stored data and keeps monthly snapshots. (see 09) |
| **Kubernetes** | The platform that runs containers; it reports state and events RootTrail reads. `kubectl` is its command-line tool. (see 01, 04) |
| **Label (benchmark)** | The ground truth of a benchmark case, decided by a human after the fact: expected outcome, root-cause category (DEPLOY, CODE, ...) and keywords the right answer must mention. (see 08) |
| **Label (metric/alert)** | A key/value pair on a metric or alert (`service="podinfo"`), used to filter and group. For alerts, labels are identity. (see 01, 02) |
| **Language model (LLM)** | A program trained on a huge amount of text to predict the next piece of text; like phone autocomplete, scaled up. (see 06) |
| **Late alert** | An alert that belongs to an investigation whose RCA was already written; it is attached as a `LATE` member and the RCA gets an amendment instead of a new investigation. (see 02) |
| **Latency** | How long a request takes (or, for RootTrail itself, how long an answer takes). (see 01, 08) |
| **Lease** | A time-limited claim on a queued investigation that a worker must keep renewing; if the worker crashes, the lease expires and the run is retried. (see 02, 03) |
| **Leave-one-out** | When replaying a benchmark case, hiding the memory entries made from that same case, so the case cannot "remember" its own answer. (see 09) |
| **Limitation** | A note in the RCA about a source that could not be checked (`{source, problem, impact}`), so the reader knows where it was blind. (see 04, 07) |
| **LISTEN/NOTIFY** | Postgres's built-in way for one connection to wake up others; the API uses it to wake the workers. (see 02, 03) |
| **Load generator** | A program that sends steady fake traffic to the demo app so there are metrics and logs to read. (see 01, 07) |
| **Local model** | A self-hosted model (Ollama on a laptop, vLLM in a cluster): prompts stay on your network and there is no per-token bill, unlike a *hosted* cloud model. Locally it is stored *quantized* (about 4 bits per number) to fit the GPU. (see 06) |
| **Log** | A line of text a program writes as it works; **structured** logs are JSON with fields. (see 01, 04) |
| **Log level** | How serious a log line is: debug, info, warn, error. (see 01) |
| **Look-back cap** | How far into the past a service's investigations may query. (see 04) |
| **Lucene / query DSL** | Two ways to search Elasticsearch: a query string like `level:error AND status:500`, or a JSON query. (see 04) |
| **Mattermost** | The team chat tool where RootTrail posts its RCAs. (see 00, 07) |
| **`max_tokens`** | The cap on how long a model reply may be. Thinking tokens count against it. (see 06) |
| **MCP** | Model Context Protocol: a standard that lets an AI assistant call a server's tools. RootTrail serves its seven read-only tools at `/mcp`, on the internal ingress only, for OPERATOR bearer tokens; a worker runs each call through the guardrails. (see 03, 06, 10) |
| **Memory promotion gate** | The nightly check that replays the pilot benchmark with and without the open batch of `PENDING` memory; no regression → `PROMOTED` (entries `ACTIVE`), regression → `REJECTED` unless waived. (see 09) |
| **Metric** | A named number measured repeatedly over time, such as requests per second. (see 01) |
| **Mitigation** | Stopping user pain quickly, for example rolling back a deploy. It usually comes before the real fix. (see 02) |
| **Model gateway** | The single place (`roottrail_llm`) through which every model call goes; it picks the model and enforces kill switch, redaction check, budget and trace. (see 03, 06) |
| **Model profile** | A named model setup: endpoint, model, `max-tokens`, temperature, reasoning and timeout. A *route* maps each task role to a profile. (see 06) |
| **MTTD** | Mean time to detect: from the start of a problem (impact start) to detection, the first alert. (see 01, 02) |
| **MTTR** | Mean time to recover (or resolve): from the start of a problem (impact start, not the alert) until users are fine again (recovery). It includes MTTD. (see 01, 02, 07) |
| **MVP** | Minimum viable product: the smallest version worth shipping. RootTrail's first feature is the Investigate MVP. (see 00) |
| **Namespace** | A named section of a Kubernetes cluster (such as `demo`); a service's scope says which namespaces it may read. (see 04, 05) |
| **NaN / Inf** | "Not a number" and infinity: legal floats but not valid JSON, so connectors drop such samples. (see 04) |
| **Nonce** | A random value used once. RootTrail wraps untrusted data in blocks delimited by a per-investigation nonce that an attacker cannot guess, and each Mattermost **Confirm** button carries a single-use nonce. (see 05, 06) |
| **Normalisation** | Turning alerts from any source into one common shape (`NormalisedAlert`), e.g. mapping severity labels to `Severity`. (see 02) |
| **Notebook** | A page that mixes text and code cells; Shift+Enter runs a cell, and the *kernel* is the Python process behind it. *Offline* notebooks use recorded data only; *live* cells talk to the local stack and print `skipped` when it is down. (see 00) |
| **Offline notebook** | A notebook that needs only the repository and recorded data, so it gives the same result everywhere (00–06, 08). (see 00) |
| **OIDC / single sign-on** | OpenID Connect, the standard behind "log in with your company account". RootTrail's web UI and MCP use it; group claims map to roles and service ownership. (see 05, 10) |
| **Ollama** | A program that runs language models on your own machine with an OpenAI-compatible API; used for local development. (see 06, 07) |
| **Onboarded service** | A service someone has registered with RootTrail (data sources, scope, budget, chat channel). Alerts for others are recorded as `NOT_ONBOARDED`, not investigated. (see 02, 07) |
| **On-call** | The rota of engineers who take turns responding to alerts, day and night; "the on-call" is the engineer carrying the pager this week. (see 01, 02) |
| **OOMKilled** | Out of memory: the container hit its memory limit and was killed. (see 01) |
| **OpenAI-compatible** | A server that speaks the same HTTP API shape (`POST /v1/chat/completions`), so the same client code works with Ollama and vLLM. (see 06) |
| **Opener (button)** | A Mattermost button on the RCA post whose signed context changes nothing by itself; it leads to a user-bound, single-use second step (a **Confirm** button or the grade dialog). (see 05, 07) |
| **Outcome** | What a finished investigation concluded: `RCA`, `INSUFFICIENT_EVIDENCE`, `PARTIAL_BUDGET` or `FAILED`. Status says *where* a run is; outcome says *what* it found. (see 02) |
| **Output cleaning** | Removing links and defusing `@` mentions in model-written text before it reaches the chat post. (see 05) |
| **p95 (percentile)** | The value 95% of measurements are below; p95 latency is what the slowest 5% of requests exceed. (see 01, 04) |
| **Package** | A folder of Python code you can import. RootTrail has 9 importable `roottrail_*` packages, one job each: the 8 backend packages under `backend/packages/` plus `roottrail_eval` in `eval/`. (see 00, 03) |
| **Page / paging** | An urgent notification that wakes up the on-call engineer. (see 02) |
| **Partial result** | An RCA built after a budget limit was hit; it says "Partial result (budget limit reached)". (see 05) |
| **Partition** | A slice of a large table (here one week of trace steps, or one month of audit events) that Postgres stores separately, so retention can drop it in one cheap step. (see 10) |
| **PII** | Personally identifiable information: data that identifies a person, such as e-mail, phone number, card number or IP address. (see 05) |
| **Planner** | The model role that proposes which read-only queries to run (a query plan); it never runs anything itself. (see 03, 06) |
| **Pod** | A running copy of an app (one or more containers) in Kubernetes. (see 01, 04) |
| **podinfo** | The small demo web app the local stack monitors and that you break in the live lab. (see 02, 07) |
| **Poethepoet (poe)** | The task runner for RootTrail's developer tasks (`test`, `lint`, `check`, `notebooks`), configured in `pyproject.toml`. (see 00) |
| **Policy** | The checks before every tool call (kill switch, then scope and look-back, then budget); each refusal is written to the trace. (see 03, 05) |
| **Port (interface)** | An interface the core needs (e.g. a repository) without saying how it is implemented. See *Ports and adapters*. (see 03) |
| **Port (network)** | A numbered "door" on a machine that a program listens on, such as 9090 for Prometheus. (see 00) |
| **Ports and adapters** | The architecture (also called hexagonal) where the core uses ports and the composition root plugs in adapters. (see 03) |
| **Postgres (PostgreSQL)** | The database that holds everything RootTrail knows, and also serves as its job queue. (see 02, 03) |
| **Posting mode** | Where a service's RCAs go: `SHADOW` (private channel, default) or `ASSIST` (incident channel). (see 10) |
| **Postmortem** | A short, blameless review after an incident: summary, impact, timeline, root cause and action items. (see 02, 08) |
| **PRD** | Product requirements document: the vision document that says where RootTrail is going. (see 01, 08) |
| **Process** | A running program with its own memory. RootTrail runs as two processes: the API and the worker. (see 03) |
| **Prometheus** | The metrics system: it scrapes metrics, stores time series and evaluates alert rules. (see 01, 04) |
| **Prompt** | The text sent to a model: a *system* message (standing instructions, from versioned files only) and a *user* message (the task and the data). (see 06) |
| **Prompt injection** | Text inside data (a log line, a URL) that tries to give orders to a language model. RootTrail treats it as data. (see 01, 05) |
| **PromQL** | Prometheus's query language, for example `rate(http_requests_total[5m])`. (see 01, 04) |
| **Pseudonymisation** | Replacing personal data with a stable token such as `<EMAIL:8f696df478>`, so the model can still see "the same user" without seeing who. (see 02, 05) |
| **Pull request (PR)** | A request to merge your branch into `main`, reviewed and checked by CI first. (see 08) |
| **Pydantic** | A Python library that validates data against type hints; RootTrail's queries, records and model replies are Pydantic models. (see 04, 06) |
| **Query plan** | The planner's JSON answer: a list of *intents* (a tool name plus arguments) that deterministic code checks before anything runs. (see 05, 06) |
| **Queue** | Where investigations wait for a worker. In RootTrail it is the Postgres `investigation` table: most severe first, then oldest, at most `max-concurrent` (10) running, services with an active kill switch skipped. (see 03, 10) |
| **Range query / step** | A PromQL query evaluated at every *step* (e.g. every 10 s) between a start and an end time. (see 04) |
| **RBAC** | Role-based access control: Kubernetes's permissions. A Role lists allowed verbs on resources; a RoleBinding gives it to an identity. (see 05) |
| **RCA** | Root-cause analysis: the explanation of why an incident happened. RootTrail's output is a ranked, cited RCA. (see 00, 04) |
| **RCA amendment** | A new version of an RCA that lists late alerts (or notes auto-resolution) and is posted as a thread reply, instead of rewriting history. (see 02) |
| **Read-only** | RootTrail only reads; it never restarts, scales, rolls back or deletes anything. Enforced by the SPI, wire guards and RBAC. (see 02, 05) |
| **Reasoning model** | A model that "thinks out loud" in hidden tokens before answering; RootTrail turns this off locally (`reasoning: off`) to save time and tokens. (see 06, 07) |
| **Record** | A typed row a connector returns: `Series`, `LogLine`, `K8sEvent`, `WorkloadState`, `Rollout` or `Commit`. (see 01, 04) |
| **Redaction** | Masking secrets and personal data before anything reaches a model or is stored. (see 02, 05) |
| **Regression** | Something that used to work and got worse; in the eval, a gated metric worse than baseline beyond its tolerance. (see 08) |
| **`repeat_interval`** | How often Alertmanager re-sends a still-firing alert group as a reminder; RootTrail deduplicates these. (see 01, 02) |
| **ReplicaSet / revision** | Each change to a Deployment creates a ReplicaSet, which is one *revision*; the list of revisions is the rollout history. (see 04) |
| **Re-score** | The deterministic second step of similar-incident retrieval: cosine 55%, alert-name overlap 25%, category 10%, key labels 5%, recency 5%; the best 3 become leads. (see 09) |
| **Reserve (budget)** | Budget held back from the start so VERIFY and REPORT can always run. Model calls *reserve then settle*: book the maximum cost first, record the real cost after. (see 03, 05) |
| **Resolution** | The lasting fix after mitigation, for example fixing the bug and redeploying. (see 02) |
| **Resolver** | The person who handled the incident (the one who acknowledged it, or the on-call); RootTrail asks them for the grade. (see 09) |
| **Retention** | Deleting data after a fixed time: investigation content after 365 days (leaving tombstones), audit events after ~7 years, by dropping partitions. (see 10) |
| **Retryable / permanent error** | Connector errors that may work if tried again later (`SourceUnavailable`, `SourceTimeout`) versus ones that will fail the same way (`SourceRejected`, `QueryInvalid`, ...). (see 04) |
| **Role (VIEWER / OPERATOR / AUDITOR)** | What a signed-in user may do, mapped from identity-provider groups: viewers read and grade their services, operators also configure them, auditors read everything and change nothing. (see 05) |
| **Rollout** | Kubernetes replacing the pods of a deployment with a new version. (see 01, 04) |
| **Root cause** | The underlying reason for an incident, as opposed to its symptoms. (see 01, 08) |
| **Routing (alert)** | Sending an alert to the onboarded service whose label matchers fit it. In Alertmanager, routing picks the receiver (here a webhook). (see 02) |
| **Sample** | One measurement of a metric: a timestamp and a value. (see 01) |
| **Saturation** | How full a resource is (CPU, memory, connections). (see 01) |
| **Scope** | What a service's investigations may touch: data sources, label matchers, indices, namespaces, repositories and the look-back. Checked before any network call. (see 04, 05) |
| **Scrape** | Prometheus pulling the current metrics from a target over HTTP; the `up` metric says whether a target could be scraped. (see 00, 07) |
| **Secret** | A password, token or key. Secrets are masked completely (`<SECRET:rule-id>`); Kubernetes Secrets are never read. (see 04, 05) |
| **Service** | A program that answers requests, such as a web API. (see 01) |
| **ServiceAccount** | An identity for a program (not a person) in Kubernetes; RootTrail's has get/list rights only. (see 05) |
| **Service ownership** | Each service lists its `owning_groups`; users see, grade and configure only services that share a group with them (others answer 404). (see 05) |
| **Severity** | How bad an alert is (`critical`, `warning`, ...). RootTrail normalises it into five values with a queue *rank*: 1 is most urgent, `UNKNOWN` is 5 and runs last. (see 01, 02) |
| **Shadow mode** | The default posting mode: RCAs go to the service's private shadow channel, not to the incident channel, so the team can grade RootTrail without misleading anyone. (see 07, 08, 10) |
| **Silence** | An Alertmanager "mute": label matchers plus a time range. RootTrail reads silences (read-only) and counts one that covers an alert as an acknowledgement. (see 09) |
| **Similar past incident** | An `ACTIVE` incident memory entry that matches a new alert group, offered to the analyst as a lead, never as evidence. (see 09) |
| **SLI** | Service level indicator: a measured ratio of what users feel, such as the share of successful requests. (see 01) |
| **SLO** | Service level objective: the target for an SLI over a window, such as 99% over 30 days. "Three nines" is 99.9%. (see 01) |
| **Smart App Control** | A Windows feature that blocks unsigned `.exe` launchers, which is why the course runs tools as `uv run python -m <tool>`. (see 00, 08) |
| **Spec** | The document set a feature is built from (`spec.md`, `plan.md`, `research.md`, `tasks.md` with task ids `T001`...). RootTrail is built spec-first with Spec Kit. (see 00, 08) |
| **SPI** | Service provider interface: the contract every connector (or chat delivery) implementation must follow. (see 03, 04) |
| **SRE** | Site reliability engineering: the discipline of running reliable services with software. (see 01) |
| **SSRF** | Server-side request forgery: tricking a server into calling an internal address. *Host pinning* (calls only to the configured host) stops it. (see 05) |
| **State machine** | A list of allowed moves between states; RootTrail's investigation statuses can only change along these moves. (see 02, 03) |
| **Success criterion (SC)** | A measurable target in a spec (`SC-001`), such as "median time to RCA under 10 minutes". (see 00) |
| **Summarizer** | The model role that writes the 1–3 sentence summary of the RCA. (see 06) |
| **Symptom** | What you observe ("podinfo is not responding"), as opposed to the cause that explains it. A symptom ranked first is a wrong RCA. (see 08) |
| **Task role** | The job a model call does: `planner`, `analyst`, `verifier`, `summarizer` (or `embedding`). (see 06) |
| **Temperature** | How adventurous a model's word choice is. Low (0–0.2) gives repeatable answers, not truer ones. (see 06) |
| **Testcontainers** | A library that starts throw-away Docker containers (such as Postgres) for integration tests. (see 00) |
| **Time series** | The list of samples of one metric with one set of labels. (see 01, 04) |
| **Timeline** | The time-ordered list of what happened in an incident; every postmortem starts with one. (see 02, 08) |
| **Toil** | Repetitive manual work, such as the first ten minutes of gathering data in an incident, that AIOps can take over. (see 01) |
| **Token** | A chunk of text (about 4 characters, roughly ¾ of a word, in English) that models read and write. Context, cost, speed and budgets are all measured in tokens. (see 05, 06) |
| **Token bucket** | A rate limit that allows a steady rate (10 requests/s per alert source) plus short bursts (up to 50); beyond it the intake answers 429. (see 05) |
| **Tombstone** | What remains of an investigation after retention: ids, service, timestamps, outcome and KPI fields, status `PURGED`; content and identities are deleted. (see 10) |
| **Tool calling** | A model asking the program around it to run a function. In RootTrail the model only *proposes* calls; code checks them and runs one of seven read-only tools. (see 05, 06) |
| **Top-1 / top-3 accuracy** | How often hypothesis #1 is the real cause, and how often the real cause is in the first three. (see 08) |
| **Trace (investigation)** | RootTrail's step-by-step record of everything it did in an investigation: prompts, tool calls, results. It is redacted, hash-chained and append-only. (see 01, 03) |
| **Trace (request)** | The path of one request through many services, with a timing (span) for each hop. (see 01) |
| **Trace step** | One entry of the investigation trace, such as `PROMPT`, `MODEL_RESPONSE`, `TOOL_CALL`, `TOOL_RESULT` or `POLICY_DECISION`. (see 03, 06) |
| **Triage** | Deciding how bad an incident is and who owns it. (see 02) |
| **Untrusted data** | Anything from outside RootTrail (logs, alerts, commit messages). It is redacted and fenced into nonce-delimited blocks, never treated as instructions. (see 02, 05) |
| **Unverified** | An RCA whose verifier could not run (deadline or kill switch), labelled "UNVERIFIED - partial" and excluded from accuracy. (see 05, 08) |
| **User story (US)** | "Who wants what, and why" in a spec (`US1`, ...), with a priority (P1 is most important). (see 00) |
| **uv / workspace** | The Python package manager RootTrail uses; a *workspace* is several packages developed together with one lock file. (see 00) |
| **Verdict** | The verifier's judgement of a hypothesis: `SUPPORTED`, `WEAKENED`, `REFUTED` or `NOT_VERIFIED`; it adjusts the score. (see 06) |
| **Verifier** | The step that tries to disprove the leading hypothesis and its close contenders (scoring within 0.1 of it, at most 3 in all) before the RCA is posted, with up to 3 extra read-only *falsification queries* in total. If the leader is refuted, the new leader gets one more pass. (see 00, 06) |
| **vLLM** | A server for running open models; RootTrail uses it in the cluster for production. (see 06) |
| **Volatile label** | An alert label that changes between re-fires of the same problem (`pod`, `instance`, ...); it is left out of the alert's identity so the re-fire is recognised. (see 02) |
| **Waiver** | A time-limited acceptance of something a gate refused (an eval regression, a rejected memory batch, or assist mode below the accuracy gate), approved by a tech lead and a product lead: two different people, each with a reason, audited. (see 08, 09, 10) |
| **Webhook** | An HTTP POST that one system sends to another when something happens, such as Alertmanager notifying RootTrail. (see 00, 02) |
| **Wire guard** | A check inside RootTrail on every outgoing request (HTTP method and path, Kubernetes verb, git command) against an allow-list. (see 04, 05) |
| **Worker (`roottrail-worker`)** | The RootTrail process that claims queued investigations, runs the pipeline and posts results; only it can reach data sources and models. (see 03) |
