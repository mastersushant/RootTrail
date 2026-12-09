# RootTrail Vision PRD: Self-Improving AI Reliability Platform

Dec 8, 2026 · @Sushant

## Executive summary

**We propose building RootTrail: an AI reliability platform that we own, run in our own cloud, and that gets better with every incident.** It investigates every production alert, finds the root cause with evidence, tracks performance down to memory dumps, reports ITSM health from ServiceNow, and learns from each resolution, so the same failure is caught earlier next time.

Commercial AI SRE products (represented here by a hypothetical vendor, **AcmeSRE**) prove the category works. They also leave gaps that matter to an enterprise like ours: our data leaves our boundary, the reasoning is a black box, they stop at telemetry and do not cover ITSM reporting or deep runtime analysis, and the learning they do benefits the vendor's model, not an asset we own.

**What leadership gets**

- **Faster recovery**: a target of 50% lower MTTR on pilot services within two quarters of go-live.
- **Less toil**: every alert triaged automatically; on-call engineers start from a ranked root cause, not a blank dashboard.
- **Fewer repeat incidents**: repeat root causes become problem tickets automatically and are tracked to closure.
- **One reliability scorecard**: incidents, problems, backlog, MTTR and alert health by week, month and quarter, in one place.
- **A compounding asset**: our incident history becomes a private reliability model and benchmark that no vendor can resell.

**The ask**: approve a two-quarter pilot with a small cross-functional team (sized in *Build vs. buy*), on 3 to 5 critical services, with clear go/no-go gates tied to MTTR, RCA accuracy and engineer adoption.

*All targets in this document are proposed goals to validate in the pilot, not measured results.*

## Problem and why now

Downtime is getting more expensive, AI-written code is making production less predictable, and the industry is moving from AI assistants to AI agents that operate infrastructure. Enterprises that build their reliability loop now will own a compounding advantage.

**1. Downtime is a board-level cost.** Splunk's 2026 study puts the cost of downtime for the Global 2000 at $600 billion a year, up 50% in two years, or about $300 million per company and roughly $900,000 per hour ([Splunk, Hidden Costs of Downtime 2026](https://www.splunk.com/en_us/pdfs/gated/ebooks/the-hidden-costs-of-downtime-2026.pdf)). New Relic puts the median high-impact outage at $2 million per hour ([Help Net Security](https://www.helpnetsecurity.com/2025/09/23/high-impact-it-outages-costs/)).

**2. AI-generated code is breaking production faster than humans can debug it.** In New Relic's 2026 survey of 200 US technology leaders, 78% report a spike in production incidents tied to AI code, AI code shows about 1.7 times more critical runtime issues, and 86% report more senior-engineer firefighting ([New Relic, State of AI Coding 2026](https://newrelic.com/blog/ai/state-of-ai-coding-2026)). A separate CloudBees study found 81% of enterprise leaders saw more production issues linked to AI code ([The Register](https://www.theregister.com/ai-ml/2026/05/20/ai-code-boom-drives-production-failures-higher-spending/5243787)).

**3. AI agents are becoming the operating model for IT operations.** Gartner predicts that by 2030, half of organizations will use AI agents with minimal human involvement in IT operations, up from nearly zero in 2026, and found that 58% of heads of I&O rank scaling AI proofs of concept as a 12-month priority ([Gartner, Oct 2026](https://www.gartner.com/en/newsroom/press-releases/2026-10-26-gartner-identifies-the-top-ai-trends-in-infrastructure-and-it-operations-for-2027)). Its December 2026 outlook frames the AI agent control plane as the coming operating system for IT operations ([Gartner Predicts 2027](https://www.gartner.com/en/documents/8690025)).

**4. Our own pain points** (to be filled with our data before the review):

- [ ] Monthly P1/P2 incident count and MTTR trend from ServiceNow (ESP)
- [ ] Alert volume per on-call shift and the share that needed no action
- [ ] Top 10 repeat root causes and open PRB backlog
- [ ] Engineer hours spent on incident triage per quarter
- [ ] Current spend on observability and incident tooling

## Vision and product principles

**Vision: production that explains itself, heals itself, and gets more reliable every week, with humans setting the policy and AI doing the toil.**

We get there in three steps. First, every alert gets an evidence-backed diagnosis (human in the loop). Then, known failures are fixed automatically within approved guardrails (human on the loop). Finally, risky changes and emerging failures are caught before customers notice (predictive reliability).

**Principles**

1. **Our cloud, our data.** Runs inside our boundary; telemetry, tickets and dumps never leave it. Any model, including locally hosted ones.
2. **Evidence before answers.** Every conclusion cites the exact query, log line, trace or dump that supports it. "Insufficient evidence" is a valid answer.
3. **Humans set policy, agents do toil.** Autonomy is earned per action type, based on measured accuracy, and can be revoked instantly.
4. **Measured, not claimed.** A continuous benchmark of our own past incidents scores every release of the agent.
5. **Learns from every incident.** Each resolution, correction and postmortem makes the next investigation better.
6. **Open and composable.** Built on open standards (OpenTelemetry, MCP, A2A) so it works with our existing tools and with vendor agents, instead of replacing them.

## Gap analysis: where commercial AI SREs stop

Commercial AI SREs are strong at one job: investigating an alert across telemetry and code. RootTrail matches that job and closes eleven gaps that matter to a regulated enterprise. AcmeSRE below is a hypothetical stand-in for the category; we will validate each row against shortlisted vendors during the pilot.

| Area | Typical commercial AI SRE (AcmeSRE) | RootTrail |
| --- | --- | --- |
| Data residency | SaaS; telemetry, logs and code leave our boundary | Runs in our cloud or on-prem, including fully air-gapped with local models |
| Model choice | Vendor's model, often proprietary | Any model: frontier APIs, open-weight, or our own fine-tuned model, routed per task |
| Who owns the learning | Improvements accrue to the vendor's model and roadmap | Our incident memory, playbooks and fine-tuned models are our IP |
| Transparency | Answers with evidence, but the reasoning pipeline is closed | Every step, prompt, tool call and score is logged, auditable and replayable |
| Accuracy proof | Vendor case studies and claimed MTTR reductions | Continuous benchmark on our own replayed incidents, published per release |
| ITSM and reporting | Reads tickets for context; little operational reporting | Full ServiceNow (ESP) analytics: INC, PRB, requests, backlog, MTTR, run rate, quarter-over-quarter |
| Deep runtime analysis | Telemetry and code level | Adds continuous profiling and automated memory-dump RCA across Java, .NET, Go, Python, Node and native |
| Prevention | Mostly reactive, after the alert fires | Change-risk scoring before deploy, predictive anomaly detection, repeat-cause elimination |
| Remediation control | Vendor-defined actions and approval flows | Our policy engine: per-service, per-action autonomy levels tied to measured accuracy |
| Cost model | Per seat, per host or per investigation; grows with usage | Infrastructure and model cost only; we tune cost per investigation |
| Extensibility | Integrations on the vendor's roadmap | Open MCP and A2A interfaces; any team can add a tool or a specialist agent |

**Where buying still wins today:** time to first value and a polished UI. That is why the pilot plan includes a side-by-side bake-off against at least one commercial product.

## Product scope

RootTrail delivers five capabilities on one shared foundation. The pilot covers Investigate, Report and the first slice of Performance; Resolve and Learn grow as accuracy is proven.

&#91;embedded content: RootTrail capabilities · 5 pillars, 1 foundation\]

Each pillar is a set of specialist agents and services that share the same service graph, incident memory and policy engine, so a gain in one (for example, better memory) improves all of them.

## Beyond state of the art: differentiated features

Today's AI SREs diagnose after the alert. RootTrail aims at the full reliability lifecycle: predict, diagnose, verify, resolve, learn and govern. Features marked **(R)** are research bets for later horizons.

| Stage | Feature | What it does | Why it matters |
| --- | --- | --- | --- |
| Predict | Change-risk scoring | Scores each pull request and deploy using the service graph, blast radius and the incident history of the touched code | Stops the AI-code incident wave before it reaches production |
| Predict | Saturation and SLO forecasting | Forecasts capacity exhaustion and SLO burn days ahead | Turns outages into planned work |
| Predict | Production context in code review | Comments on PRs with the incident history and live performance of the code being changed | Brings runtime truth to developers and coding agents |
| Diagnose | Causal RCA **(R)** | Combines the service graph with causal inference to separate cause from correlated symptoms | Fewer confident wrong answers in cascading failures |
| Diagnose | Adversarial verifier agent | A second agent tries to falsify the leading hypothesis before it is reported | Higher precision; trust from engineers |
| Diagnose | Deep runtime RCA | Continuous profiling plus automated memory and core dump analysis | Finds leaks and hot paths telemetry alone misses |
| Verify | Fix verification in a sandbox | Reproduces the fault, applies the fix and checks for regressions in an isolated copy before touching production | Safe path to autonomous remediation |
| Verify | Digital twin of production **(R)** | A simulated model of our topology and traffic for what-if analysis and fix rehearsal | Test risky changes and responses without risk |
| Resolve | Progressive autonomy | Per-service, per-action autonomy levels that rise only with measured accuracy | Autonomy leadership can control and audit |
| Resolve | Auto-generated fixes | Opens a pull request with the fix, tests and the evidence trail | Shortens repair, not just diagnosis |
| Learn | Self-improving memory | Turns every resolved incident into reusable playbooks and detectors (see *Self-improving agent*) | Each incident makes the next one faster |
| Learn | Incident flight simulator | Replays past incidents and chaos-generated ones to train both agents and new on-call engineers | Faster onboarding; continuous agent evaluation |
| Learn | Repeat-cause elimination | Clusters incidents by true root cause and opens PRBs automatically | Fewer recurring incidents |
| Govern | Agent control plane | Policy as code, budgets, kill switch, full audit, and OpenTelemetry tracing of every agent step | Meets audit, risk and compliance needs |
| Govern | Reliability scorecard | ServiceNow and telemetry metrics by week, month and quarter, with AI-written narratives | One view of reliability for leadership |
| Collaborate | Agent-to-agent federation | Works with cloud providers' SRE agents and vendor agents over A2A and MCP | We orchestrate the ecosystem instead of being locked into one vendor |

## Self-improving agent

**RootTrail gets better with every incident without retraining a model each time.** The model is rented; the learning loop is ours and compounds. Research in 2026 backs this: an SRE agent that turned resolutions into reusable operating procedures resolved recurring faults up to 2.1 times faster and cut token use by up to 47.5% versus a memoryless agent ([Self-Defining Operator, 2026](https://arxiv.org/pdf/2610.14547)). Another 2026 system uses a judge to classify troubleshooting runs by outcome and an evolver to repair failed ones into corrected guidance ([AOI, 2026](https://arxiv.org/html/2603.03378)).

&#91;embedded content: Self-improvement flywheel · 5 steps around our incident memory\]

Only changes that raise benchmark scores on replayed incidents reach production, so the agent cannot quietly get worse.

**What improves, in order of maturity**

1. **Memory and retrieval** (production-ready now): resolved incidents become playbooks, detectors and similar-incident examples; a comparability check stops the agent from reusing a fix when the underlying cause differs.
2. **Routing** (near-term): learn which specialist agents, tools and models work best for each kind of alert, cutting cost and time.
3. **Workflow and prompt evolution** (research): automatically rewrite investigation strategies that keep failing, tested in the flight simulator first.
4. **Fine-tuned private models** (research): train a small open-weight model on our graded incident history for triage and classification; it stays our asset.

This staging follows Salesforce's view of self-improving agents, which describes context adaptation as production-ready, routing as well evidenced, and workflow rewriting as active research ([Salesforce, 2026](https://www.salesforce.com/news/stories/toward-self-improving-agents/)).

## Research frontiers and roadmap

RootTrail is built to absorb the next three years of AI-for-operations research instead of being overtaken by it. Each horizon starts only when the previous gate is met.

&#91;embedded content: Horizon roadmap · 2027 to 2029+, 2 gates\]

Horizon 1 is what the pilot and its scale-out deliver; horizons 2 and 3 are funded only on measured results.

### Research areas we will track and adopt

| Research area | What it could unlock for us | Maturity | Horizon |
| --- | --- | --- | --- |
| Agent memory and experience reuse ([survey, 2026](https://huggingface.co/papers/2607.13104.md)) | Recurring faults resolved faster at lower cost | Ready for production use | 1 |
| Process-level evaluation ([Cloud-OpsBench](https://arxiv.org/html/2603.00468), [ITBench](https://github.com/itbench-hub/ITBench)) | Grade how the agent investigates, not just its answer | Emerging | 1 |
| Multi-agent verification and debate | Fewer confident wrong answers | Emerging | 1 to 2 |
| eBPF and continuous profiling | Evidence with no code changes, including legacy apps | Ready for production use | 1 |
| AI change-risk prediction | Stop bad deploys before they ship | Emerging | 2 |
| Small domain models trained on private incidents | Cheaper, private, faster triage | Emerging | 2 |
| Agent control planes and governance ([Gartner Predicts 2027](https://www.gartner.com/en/documents/8690025)) | Safely manage many agents across teams | Emerging | 2 |
| Reinforcement learning on simulated incidents ([OpenSRE](https://github.com/Tracer-Cloud/opensre)) | Agents trained in our flight simulator, not on live outages | Research | 2 to 3 |
| Causal inference for RCA | Separate cause from symptom in cascading failures | Research | 3 |
| Digital twins of production | Rehearse fixes and changes with zero risk | Research | 3 |

We will run a quarterly research review, publish internal results against our benchmark, and contribute selected work back to CNCF projects, which also helps us hire.

## Success metrics

We will judge RootTrail on business outcomes first and agent quality second. Baselines come from ServiceNow (ESP) and on-call data for the two quarters before the pilot; targets are proposals to confirm once baselines are in.

| KPI | Definition | Pilot target (2 quarters) | Year-1 target |
| --- | --- | --- | --- |
| MTTR, P1/P2 | Mean time from incident open to service restored | 30% lower than baseline | 50% lower |
| Time to root cause | Alert fired to evidence-backed RCA posted | Under 10 minutes | Under 5 minutes |
| Alerts auto-triaged | Share of alerts investigated before a human looks | 80% of pilot services' alerts | 95% across onboarded services |
| RCA accuracy | Top-ranked root cause confirmed correct by the resolver | 60% | 75% |
| Repeat incidents | Incidents whose root cause matches a previous one within 90 days | Baseline measured | 30% lower |
| Toil hours saved | Engineer hours on triage avoided, from on-call surveys and ticket timestamps | Measured and reported | 20% of on-call time returned |
| Engineer trust | On-call engineers rating RCAs useful (monthly survey) | 70% | 85% |
| Safety | Unapproved or harmful agent actions | Zero | Zero |
| Cost per investigation | Model and infrastructure cost per alert investigated | Measured and reported | Below an agreed ceiling |

## Build vs. buy, investment and team

**Recommendation: build the core on open source, and federate with vendor agents where they are stronger.** We own the data, the memory and the policy engine; we stay free to plug in a commercial or cloud-provider agent through A2A or MCP.

| Option | Strengths | Weaknesses |
| --- | --- | --- |
| Buy a commercial AI SRE | Fastest start, polished UI, vendor support | Data leaves our boundary, opaque reasoning, cost grows with usage, no ITSM analytics or dump RCA, learning is not ours |
| Build from scratch | Full control | Slow; reinvents connectors and agent plumbing |
| **Build on open source + federate (recommended)** | Reuses mature CNCF projects (OpenTelemetry, HolmesGPT, kagent, Keep); full data control; our IP compounds | Needs a dedicated team and strong engineering discipline |

**Pilot team (about 6 FTE for two quarters)**

- Product lead (part-time) and tech lead / architect
- 2 platform or SRE engineers (integrations, Kubernetes, safety)
- 1 to 2 AI engineers (agents, evals, memory)
- 1 data engineer (ServiceNow sync, metrics, dashboards)
- Security and risk partner (part-time), plus an on-call champion from each pilot service

**Cost categories** (figures to be completed with Finance): people; LLM inference (API or self-hosted GPUs); compute and storage for telemetry, memory and dumps; optional vendor licence for the bake-off.

**Value model**: annual value = (engineer triage hours saved × loaded hourly cost) + (downtime minutes avoided × our cost per minute) + (repeat incidents avoided × average incident cost). For scale, Splunk's 2026 study averages $15,000 per minute of downtime across the Global 2000; we will use our own figure.

## Risks and mitigations

| Risk | Impact | Mitigation |
| --- | --- | --- |
| Agent gives a confident wrong root cause | Engineers lose time or trust | Adversarial verifier, evidence citations, confidence thresholds, "insufficient evidence" answers, accuracy tracked per release |
| Unsafe automated action in production | Outage made worse | Read-only by default; tiered approvals; sandbox verification; autonomy earned per action type; global kill switch |
| Prompt injection through logs, tickets or runbooks | Agent manipulated by untrusted text | Telemetry treated as data only; actions allowed only from the structured plan through the policy engine |
| Sensitive data exposure (PII, secrets, memory dumps) | Compliance breach | Runs in our boundary; redaction before any model call; encrypted, short-lived dump storage; local-model mode |
| Build takes longer than buying | Delayed value | Reuse CNCF projects; two-quarter pilot with hard gates; bake-off against a vendor |
| Model cost grows with alert volume | Budget overrun | Dedup and correlation before investigation; small models for triage; per-investigation budgets; cost KPI |
| Low adoption by on-call engineers | No impact | Meet engineers in Slack and ServiceNow; champions per team; measure and act on trust survey |
| Key-person dependency | Project stalls | Open architecture, documentation, ADRs, and a team of at least six |
| Rapid change in AI tooling | Rework | Model-agnostic design via LiteLLM, MCP and A2A; quarterly technology review |

## Pilot plan and decision needed

The pilot runs for two quarters on 3 to 5 critical services, moving from shadow mode to limited autonomy only as each gate is met.

1. **Weeks 1 to 4, Foundation**: read-only connectors to telemetry, Kubernetes, Git and ServiceNow; security review; baselines for every KPI. *Gate: security sign-off and baselines published.*
2. **Weeks 5 to 12, Shadow mode**: the agent investigates every alert and posts privately; resolvers grade each RCA. Reporting dashboards go live. *Gate: RCA accuracy of at least 50% on graded incidents.*
3. **Weeks 13 to 20, Assist mode**: RCAs post in incident channels and ServiceNow tickets; performance and memory-dump RCA on one service; self-improving memory switched on. *Gate: 70% of engineers rate RCAs useful.*
4. **Weeks 21 to 26, Limited autonomy and bake-off**: one or two low-risk actions automated with approval; side-by-side comparison with a commercial AI SRE on the same incidents. *Gate: go/no-go to scale, based on the KPI table.*

**Decisions requested from leadership**

- [ ] Approve a two-quarter pilot and a team of about 6 FTE
- [ ] Approve the pilot budget (people, model inference, infrastructure)
- [ ] Nominate 3 to 5 pilot services and their on-call champions
- [ ] Sponsor the security and risk review, including read-only access to ServiceNow (ESP) and production telemetry
- [ ] Agree the go/no-go criteria in *Success metrics*

## Appendix and sources

**Technical design**: architecture, tech stack, performance and memory-dump RCA, reporting metrics, evaluation harness and safety model are detailed in Doc.

**Sources**

- [Splunk, The Hidden Costs of Downtime 2026](https://www.splunk.com/en_us/pdfs/gated/ebooks/the-hidden-costs-of-downtime-2026.pdf)
- [Help Net Security on New Relic's 2025 Observability Forecast](https://www.helpnetsecurity.com/2025/09/23/high-impact-it-outages-costs/)
- [New Relic, State of AI Coding 2026](https://newrelic.com/blog/ai/state-of-ai-coding-2026)
- [The Register on the CloudBees AI code study](https://www.theregister.com/ai-ml/2026/05/20/ai-code-boom-drives-production-failures-higher-spending/5243787)
- [Gartner, top AI trends in I&O for 2027](https://www.gartner.com/en/newsroom/press-releases/2026-10-26-gartner-identifies-the-top-ai-trends-in-infrastructure-and-it-operations-for-2027)
- [Gartner, Predicts 2027: The AI Agent Control Plane](https://www.gartner.com/en/documents/8690025)
- [A Self-Defining Operator for Distributed Applications (arXiv, 2026)](https://arxiv.org/pdf/2610.14547)
- [AOI: closed-loop evolution for SRE agents (arXiv, 2026)](https://arxiv.org/html/2603.03378)
- [Salesforce, Toward Self-Improving Agents](https://www.salesforce.com/news/stories/toward-self-improving-agents/)
- [Self-Improvements in Modern Agentic Systems: A Survey (2026)](https://huggingface.co/papers/2607.13104.md)
- [Cloud-OpsBench (arXiv, 2026)](https://arxiv.org/html/2603.00468) · [ITBench](https://github.com/itbench-hub/ITBench) · [OpenSRE](https://github.com/Tracer-Cloud/opensre)

*AcmeSRE is a hypothetical vendor used to describe the commercial AI SRE category; it does not refer to any real product.*
