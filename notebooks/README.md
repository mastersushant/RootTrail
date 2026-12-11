# RootTrail onboarding course: AIOps by doing

A one-week course for new team members who are new to AIOps. You learn how production incidents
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
| 2 | [02 · Anatomy of an incident](02_anatomy_of_an_incident.ipynb) | alert → triage → investigation → RCA → fix → postmortem; dedup and grouping | offline |
| 2 | [03 · RootTrail architecture](03_roottrail_architecture.ipynb) | packages, data flow, pipeline phases, trace and audit, import contracts | offline |
| 3 | [04 · Connectors and evidence](04_connectors_and_evidence.ipynb) | the connector SPI, Prometheus/Elasticsearch/Kubernetes/Git, evidence records | offline |
| 3 | [05 · Safety guardrails](05_safety_guardrails.ipynb) | redaction, policy, kill switch, budgets, read-only design, prompt injection | offline |
| 4 | [06 · AI investigation](06_ai_investigation.ipynb) | LLM basics, the model gateway, planner, hypotheses, verifier, confidence | offline (+ optional live) |
| 4 | [07 · Live incident lab](07_live_incident_lab.ipynb) | break the demo app and watch RootTrail investigate it end to end | live |
| 5 | [08 · Capstone](08_capstone.ipynb) | measure RCA quality with the eval harness, write a postmortem, next steps | offline |

Plan about half a day per notebook, with time to read the code they point to.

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
| **AIOps** | Using machine learning and language models to help run production systems, for example to investigate alerts. |
| **Alert** | A rule that watches a signal and notifies people when it crosses a threshold, for example "more than 10% of requests fail". |
| **Alert fatigue** | When alerts fire so often, or for so little, that people stop paying attention and miss the real ones. |
| **Alertmanager** | The Prometheus component that receives firing alerts, groups them and sends notifications (here: a webhook to RootTrail). |
| **Burn rate** | How fast an incident spends the error budget: error rate ÷ (1 − SLO). 1 means exactly on budget. |
| **Change** | Something people altered: a commit, a deploy, a config change. Most incidents follow one. |
| **Connector** | A small read-only adapter that lets RootTrail query one external system (Prometheus, Elasticsearch, Kubernetes, Git). |
| **Correlation / grouping** | Putting related alerts (same service, same time) into one investigation instead of many. |
| **Counter** | A metric that only goes up, such as total requests served; `rate()` turns it into per-second values. |
| **Deduplication (dedup)** | Recognising a repeat notification of an alert that is already known, so it creates no new work. |
| **Error budget** | The amount of failure an SLO allows (1 − SLO), for example 1% of requests for a 99% SLO. |
| **Eval harness** | RootTrail's benchmark (`eval/`): recorded cases with known answers, used to score RCA quality. |
| **Event** | Something the platform reports, such as a Kubernetes pod being restarted or an image pulled. |
| **Evidence** | A query result (metric series, log lines, event, change) that a hypothesis cites. |
| **Fingerprint** | The source's ID for "this alert with these labels"; RootTrail hashes it into the `alert_key`. |
| **Golden signals** | Latency, traffic, errors and saturation: the four things to watch for every service. |
| **Hallucination** | A model stating something that is not supported by the data. |
| **Hypothesis** | A proposed root cause, with a confidence level and the evidence it cites. |
| **Incident** | Any time a service does not work as users expect: slow, failing or down. |
| **Incident memory** | RootTrail's store of past investigations and their real causes, used to inform new ones. |
| **Kubernetes** | The platform that runs containers; it reports state and events RootTrail reads. |
| **Label** | A key/value pair on a metric or alert (`service="podinfo"`), used to filter and group. |
| **Latency** | How long a request takes. |
| **Log** | A line of text a program writes as it works; **structured** logs are JSON with fields. |
| **Log level** | How serious a log line is: debug, info, warn, error. |
| **Metric** | A named number measured repeatedly over time, such as requests per second. |
| **MTTD** | Mean time to detect: from the start of a problem to the first alert. |
| **MTTR** | Mean time to recover (or resolve): from the start of a problem until users are fine again. |
| **MVP** | Minimum viable product: the smallest version worth shipping. RootTrail's first feature is the Investigate MVP. |
| **On-call** | The rota of engineers who respond to alerts, day and night. |
| **p95 (percentile)** | The value 95% of measurements are below; p95 latency is what the slowest 5% of requests exceed. |
| **Pod** | A running copy of an app in Kubernetes. |
| **Port** | A numbered "door" on a machine that a program listens on, such as 9090 for Prometheus. |
| **Prometheus** | The metrics system: it scrapes metrics, stores time series and evaluates alert rules. |
| **PromQL** | Prometheus's query language, for example `rate(http_requests_total[5m])`. |
| **Prompt injection** | Text inside data (a log line, a URL) that tries to give orders to a language model. RootTrail treats it as data. |
| **RCA** | Root-cause analysis: the explanation of why an incident happened. RootTrail's output is a ranked, cited RCA. |
| **Redaction** | Masking secrets and personal data before anything reaches a model or is stored. |
| **Rollout** | Kubernetes replacing the pods of a deployment with a new version. |
| **Root cause** | The underlying reason for an incident, as opposed to its symptoms. |
| **Sample** | One measurement of a metric: a timestamp and a value. |
| **Saturation** | How full a resource is (CPU, memory, connections). |
| **Service** | A program that answers requests, such as a web API. |
| **SLI** | Service level indicator: a measured ratio of what users feel, such as the share of successful requests. |
| **SLO** | Service level objective: the target for an SLI over a window, such as 99% over 30 days. |
| **SPI** | Service provider interface: the contract every connector (or chat delivery) implementation must follow. |
| **SRE** | Site reliability engineering: the discipline of running reliable services with software. |
| **Time series** | The list of samples of one metric with one set of labels. |
| **Trace (request)** | The path of one request through many services, with a timing (span) for each hop. |
| **Trace (investigation)** | RootTrail's step-by-step record of everything it did in an investigation: prompts, tool calls, results. |
| **Verifier** | The step that tries to disprove the leading hypothesis before the RCA is posted. |
| **Webhook** | An HTTP POST that one system sends to another when something happens, such as Alertmanager notifying RootTrail. |
