# RootTrail local dev stack

Everything RootTrail's Investigate MVP runs against on a laptop: a demo workload that can be
broken on demand, the metrics, alerting, logs and chat systems RootTrail reads and posts to, and
the PostgreSQL + pgvector database it stores its data in. RootTrail itself is not part of this
stack. Run it on the host at `http://localhost:8080` (see `specs/001-investigate-mvp/quickstart.md`).

**LOCAL ONLY.** Every port is bound to `127.0.0.1`. All credentials are throwaway dev values from
`.env.example`. Never reuse them anywhere else.

## Start / stop

```powershell
# from the repo root (PowerShell 7 or Windows PowerShell 5.1)
pwsh deploy/local/scripts/up.ps1          # creates .env from .env.example, starts, waits for healthy,
                                          # bootstraps Mattermost, prints the URL table
pwsh deploy/local/scripts/down.ps1        # stop (data kept)
pwsh deploy/local/scripts/down.ps1 -Volumes   # stop and wipe all data
```

Plain compose works too: `docker compose -f deploy/local/compose.yaml up -d --wait`. Copy
`.env.example` to `.env` first and run `scripts/mattermost-bootstrap.ps1` once afterwards.

On first start the images are about 4 GB. The stack then uses about 2 GB of RAM (measured: about 2.0 GB, most of it Elasticsearch). Containers
have memory limits that add up to about 5.3 GB.

## URLs and credentials

| Service | URL | Credentials (local-only) |
|---|---|---|
| Grafana (dashboard "podinfo overview") | http://localhost:3000 | `admin` / `admin`; anonymous users are Viewers |
| Prometheus | http://localhost:9090 (alerts: `/alerts`) | none |
| Alertmanager | http://localhost:9093 | none |
| Elasticsearch | http://localhost:9200 (index `podinfo-logs-YYYY.MM.DD`) | none (security disabled) |
| Mattermost | http://localhost:8065 (team `roottrail`) | `rtadmin` / `LocalOnly-Admin-1`; bot `roottrail-bot`, token in `.env` `MATTERMOST_BOT_TOKEN` |
| podinfo (demo workload) | http://localhost:9898 | none |
| PostgreSQL 16 + pgvector 0.8.0 | `localhost:5432`, db `roottrail` | `postgres` / `local-only-postgres`, `roottrail_migrator` / `local-only-migrator`, `roottrail_app` / `local-only-app`, `roottrail_retention` / `local-only-retention` |

JDBC for RootTrail: `jdbc:postgresql://localhost:5432/roottrail`. Use `roottrail_migrator` for
Alembic (`uv run alembic upgrade head`, migrate-only) and `roottrail_app` at runtime.

## What's in it

| Service | Image | Notes |
|---|---|---|
| `postgres` | `pgvector/pgvector:0.8.0-pg16` | `postgres/init/01-roottrail.sh` runs on first start only. It creates the roles `roottrail_migrator` (can create schemas and objects in `roottrail`), `roottrail_app` (CONNECT only; the migrations grant it DML, and it cannot create anything) and `roottrail_retention`. It runs `CREATE EXTENSION vector` in `roottrail` and creates **Mattermost's database `mattermost` (owner `mmuser`) on the same server** to save memory. |
| `podinfo` | `ghcr.io/stefanprodan/podinfo:6.7.1` | Demo workload. Prometheus metrics are at `/metrics` (`http_requests_total{status}`, `http_request_duration_seconds_bucket{method,path,status}`). Fault endpoints: `/status/{code}`, `/delay/{seconds}`, `/panic`. It runs at `--level=debug`, so every request is logged as JSON (`msg="request started"`, `uri`, `method`, `user-agent`). |
| `loadgen` | `curlimages/curl:8.11.1` | `loadgen/loadgen.sh`: about 5 req/s across `/`, `/api/info`, `/version` and `/env`. Every 50th request goes to `/status/500`, a baseline error rate of about 2%, below the 10% threshold. |
| `faultgen` | `curlimages/curl:8.11.1` | Profile `fault`. It runs only when started by `trigger-fault.ps1` (`loadgen/fault.sh`). |
| `prometheus` | `prom/prometheus:v3.1.0` | Scrapes podinfo, Alertmanager and itself every 10 s. The rules are in `prometheus/alerts.yml`. |
| `alertmanager` | `prom/alertmanager:v0.28.0` | One webhook receiver: `http://host.docker.internal:8080/api/v1/intake/alertmanager?source=local-alertmanager` with `Authorization: Bearer $ALERTMANAGER_INTAKE_TOKEN`. The path and `source` parameter come from `contracts/openapi.yaml`. |
| `elasticsearch` | `elasticsearch:8.17.0` | Single node, security off, 1 GB heap, ML and Watcher off. `es-setup` (one-shot) installs the `podinfo-logs` index template with 0 replicas, so the cluster stays green. |
| `fluent-bit` | `fluent/fluent-bit:3.2.4-debug` | Tails the Docker json-file logs (`/var/lib/docker/containers`, which on Docker Desktop is the VM path). It keeps only lines whose `attrs.logship == podinfo`; the podinfo service sets the container label `logship` and the json-file option `labels: logship`. It parses podinfo's JSON and ships to `podinfo-logs-*`. |
| `grafana` | `grafana/grafana:11.4.0` | Provisioned datasources: Prometheus (uid `prometheus`), Elasticsearch (uid `elasticsearch`), Alertmanager. Dashboard `podinfo-overview` shows request rate, 5xx ratio, p50/p95/p99 latency, up, and logs. |
| `mattermost` | `mattermost/mattermost-team-edition:10.5.1` | Bot accounts and personal access tokens are enabled. Local mode is on (`mmctl --local`). Untrusted internal connections to `host.docker.internal` are allowed, so callbacks can reach RootTrail on the host. |

### Alert rules (`prometheus/alerts.yml`)

| Alert | Fires when | `for` | severity |
|---|---|---|---|
| `DemoHighErrorRate` | 5xx share of podinfo requests > 10% over 1 m | 30 s | critical |
| `DemoHighLatency` | podinfo p95 latency > 1 s over 1 m | 30 s | warning |
| `DemoTargetDown` | `up{job="podinfo"} == 0` | 30 s | critical |

All three carry the labels `job="podinfo"`, `service="podinfo"` and `namespace="demo"`. Alertmanager groups them by `alertname, service`, with `group_wait` 10 s, `group_interval` 1 m and `repeat_interval` 1 h, and sends resolved notifications too.

## Trigger a fault and watch the alert fire

```powershell
pwsh deploy/local/scripts/trigger-fault.ps1 -Mode errors  -Minutes 3   # DemoHighErrorRate (~40 s)
pwsh deploy/local/scripts/trigger-fault.ps1 -Mode latency -Minutes 3   # DemoHighLatency   (~80 s)
pwsh deploy/local/scripts/trigger-fault.ps1 -Mode down    -Minutes 2   # DemoTargetDown    (~50 s; podinfo stopped, auto-restarted)
pwsh deploy/local/scripts/trigger-fault.ps1 -Stop                      # end any fault now
```

The script starts the fault in the background, then polls until the alert is `firing` in
Prometheus and `active` in Alertmanager. Use `-NoWait` to skip the polling. To watch it yourself:

- Prometheus: http://localhost:9090/alerts (pending, then firing)
- Alertmanager: http://localhost:9093/#/alerts, or `curl http://localhost:9093/api/v2/alerts`
- Grafana: http://localhost:3000/d/podinfo-overview
- Logs: `curl "http://localhost:9200/podinfo-logs-*/_count?q=uri:%22/status/500%22"`, or the logs panel in Grafana
- Webhook delivery: `docker compose -f deploy/local/compose.yaml logs alertmanager`. Until RootTrail
  listens on `:8080` you will see `Notify attempt failed ... connection refused`. That is expected.

You can also send a one-off synthetic alert, with no fault needed:

```powershell
docker compose -f deploy/local/compose.yaml exec alertmanager amtool alert add DemoHighErrorRate service=podinfo severity=critical --alertmanager.url=http://localhost:9093
```

## Kubernetes and Git sources (`scripts/kind-demo.ps1`)

The compose stack has no Kubernetes API and no Git history, so the Kubernetes and change connectors
would have nothing to cite. `kind-demo.ps1` adds both (validation V1, V4, V13). It is optional and
idempotent; re-running it converges.

**Prerequisites** (not installed by the script): Docker Desktop, [kind](https://kind.sigs.k8s.io/)
v0.26+ (`winget install Kubernetes.kind`), `kubectl` (Docker Desktop ships one) and `git`.

```powershell
pwsh deploy/local/scripts/up.ps1                 # first, so Prometheus can scrape the kind podinfo
pwsh deploy/local/scripts/kind-demo.ps1          # repo + cluster + podinfo + read-only kubeconfig
pwsh deploy/local/scripts/kind-demo.ps1 -Sync    # roll out Git commits not yet in the cluster
pwsh deploy/local/scripts/kind-demo.ps1 -Delete  # remove cluster, kubeconfig, Prometheus target
```

What it sets up:

| Piece | Where | Notes |
|---|---|---|
| Demo Git repo | `%LOCALAPPDATA%\RootTrail\demo-repo` (or `$env:ROOTTRAIL_DEMO_REPO`), branch `main`, file `deploy/podinfo.yaml` | Created if missing with three back-dated commits: `initial deployment 6.7.0` (-3 d), `scale to 2 replicas` (-30 h), `upgrade to 6.7.1` (-5 h). Same repo and manifest format as `bad-deploy.ps1`, which appends the bad change. |
| kind cluster | `roottrail` (kubectl context `kind-roottrail`), node image `kindest/node:v1.31.4` | podinfo images and `curlimages/curl` are side-loaded with `kind load`. |
| Workload | namespace `demo`: Deployment + NodePort Service `podinfo` (http://127.0.0.1:9899), Deployment `loadgen` (~2 req/s, every 50th request `/status/500`) | Each commit of `deploy/podinfo.yaml` is rolled out in order with change-cause `git <sha>: <subject>` and pod annotation `roottrail.dev/commit`, so `kubectl rollout history deployment/podinfo -n demo` mirrors `git log`. `randomError: true` in the manifest adds `--random-error --random-delay`. |
| Read-only kubeconfig | `%LOCALAPPDATA%\RootTrail\kind\roottrail-reader.kubeconfig` | ServiceAccount `roottrail-system/roottrail-reader`: `get`/`list` on pods, events, deployments, replicasets, statefulsets, daemonsets in `demo` and on nodes, namespaces cluster-wide. No `secrets`, no `watch`, no `exec`/`logs`/`proxy`, no writes; the script verifies this with `kubectl auth can-i` and fails otherwise. Token valid for up to a year; re-run to renew. |
| Prometheus target | `prometheus/targets/kind-podinfo.json` (file_sd, git-ignored) | The kind node joins `roottrail-local_default`; Prometheus job `podinfo-kind` scrapes `roottrail-control-plane:30898` with labels `job=podinfo`, `service=podinfo`, `namespace=demo`, `cluster=kind-roottrail`, so the same `Demo*` rules fire for it (aggregated per `cluster`, separately from the compose podinfo). |

RootTrail connections for it (the script prints them):

- Kubernetes: kubeconfig `%LOCALAPPDATA%\RootTrail\kind\roottrail-reader.kubeconfig`, cluster
  `kind-roottrail`, namespaces `[demo]`.
- Git: remote `file:///C:/Users/<you>/AppData/Local/RootTrail/demo-repo`, allowed protocols `file`
  (local only; production allows `https`/`ssh` only), branches `[main]`, paths `[deploy]`.

A bad deploy for V1/V4: `bad-deploy.ps1` commits the change to the demo repo and breaks the compose
podinfo; run `kind-demo.ps1 -Sync` afterwards to roll the same commit out in kind, so the
investigation can cite both the commit and the matching rollout (revision with change-cause
`git <sha>: deploy(podinfo): enable the new error-handling path`).

## Running RootTrail against the stack

```powershell
pwsh deploy/local/scripts/run-roottrail.ps1      # keys + env, migrate, start api (:8080) + worker (:9464)
pwsh deploy/local/scripts/onboard-demo.ps1       # once: onboard "podinfo" (SHADOW, posts to rt-shadow)
pwsh deploy/local/scripts/trigger-fault.ps1 -Mode errors -Minutes 3
pwsh deploy/local/scripts/run-roottrail.ps1 -Stop
```

Prerequisites: this stack (`up.ps1`, including the Mattermost bootstrap), `kind-demo.ps1`, Ollama
serving `qwen3:8b` (fits a 12 GB GPU; larger models that spill into RAM can exhaust memory next to the Docker stack) on `http://localhost:11434/v1` (override with `$env:ROOTTRAIL_OLLAMA_MODEL` /
`$env:ROOTTRAIL_OLLAMA_URL`) and `uv sync --all-packages`.

| Piece | Value |
|---|---|
| Profile | `ROOTTRAIL_PROFILE=local` (loopback model endpoints, `file` Git remotes and `job onboard` are allowed only with `local`/`test`) |
| Key and token files | `%LOCALAPPDATA%\RootTrail\secrets\{redaction-hmac,callback-hmac}\key` (generated once), `mattermost\token` and `webhook-tokens\local-alertmanager` (copied from `.env` on every run; never printed) |
| Database | `roottrail_app` at runtime, `roottrail_migrator` for `roottrail-worker job migrate` |
| Connections | `local-prometheus` (`http://localhost:9090`), `local-elasticsearch` (`http://localhost:9200`, message fields `msg,message,log`), `local-kind` (reader kubeconfig, cluster `kind-roottrail`), `demo-repo` (`file:///.../RootTrail/demo-repo`) |
| Model | every chat role on the Ollama profile; the embedding route (graded incident-memory entries) on `$env:ROOTTRAIL_OLLAMA_EMBEDDING_MODEL`, default the chat model. Ollama serves no embeddings for `qwen3:8b`: pull a 1024-dimension embedding model (for example `bge-m3`) and set the variable, or the worker logs `memory embedding tick failed` and the entries stay without an embedding |
| Mattermost | `http://localhost:8065`, bot `MATTERMOST_BOT_USER_ID`; button callbacks to `http://host.docker.internal:8080/api/v1/integrations/mattermost/actions`; `ROOTTRAIL__MATTERMOST__IDENTITY__ALLOW_USERNAME_EMAIL_FALLBACK=true` (local only: the local Mattermost has no SSO, so a callback matches a RootTrail session by username/email); grade dialog callback `http://host.docker.internal:8080/api/v1/integrations/mattermost/dialogs` (`ROOTTRAIL__MATTERMOST__DIALOG_CALLBACK_URLS`) |
| Acknowledgement tracking | the worker reads `http://127.0.0.1:9093/api/v2/silences` every 30 s (`ROOTTRAIL__ACK_TRACKING__SOURCES`, source `local-alertmanager`, no credentials); a silence covering an alert acknowledges it (`ALERTMANAGER_SILENCE`) |
| Logs | `%LOCALAPPDATA%\RootTrail\logs\{api,worker}.log` (and `.err.log`) |
| Demo service | `roottrail/demo-service.template.yaml` rendered to `%LOCALAPPDATA%\RootTrail\demo-service.yaml` with `MATTERMOST_SHADOW_CHANNEL_ID`, applied by `roottrail-worker job onboard --file` as the system actor (no IdP locally) |

If Alertmanager logs `connection refused` for `host.docker.internal:8080` although the API is up,
Docker Desktop is not forwarding to the host's loopback: set `$env:ROOTTRAIL__API__HOST = '0.0.0.0'`
before `run-roottrail.ps1` (local only; the firewall then decides who can reach port 8080).

### Settings reference

- Alert source `local-alertmanager`, token = `ALERTMANAGER_INTAKE_TOKEN` in `.env`. Alertmanager posts to
  `POST http://localhost:8080/api/v1/intake/alertmanager?source=local-alertmanager`.
- Prometheus `http://localhost:9090`, Elasticsearch `http://localhost:9200` (index `podinfo-logs-*`),
  Alertmanager silences `http://localhost:9093/api/v2/silences`.
- Elasticsearch / OpenSearch outside this stack: set the cluster setting
  `search.allow_expensive_queries: false` on the clusters RootTrail reads. The connector already
  refuses regular expressions and leading wildcards in log queries; the cluster setting also stops
  other expensive query types server-side.
- Mattermost `http://localhost:8065`, bot token `MATTERMOST_BOT_TOKEN`, channel ids
  `MATTERMOST_SHADOW_CHANNEL_ID` (`rt-shadow`, private) and `MATTERMOST_INCIDENTS_CHANNEL_ID` (`incidents`).

## Mattermost bootstrap

`scripts/mattermost-bootstrap.ps1` is idempotent, and `up.ps1` runs it. It:

1. creates the system admin `rtadmin` with `mmctl --local user create --system-admin` inside the container;
2. logs in through the REST API and creates the team `roottrail` (invite-only);
3. creates the channels `rt-shadow` (private) and `incidents` (public);
4. creates the bot `roottrail-bot` and adds it to the team and both channels;
5. issues a bot access token and writes it, together with the bot, team and channel ids, to `.env`.
   If the token already in `.env` still works, it is kept.

Manual equivalent, if the script fails: log in to http://localhost:8065 as the admin. Create the team
and channels. Go to **System Console > Integrations > Bot Accounts > Add Bot Account**, then
**Create New Token**, and paste the token into `.env`.

## Troubleshooting

- **`docker` not found in a shell**: refresh PATH. The scripts do this for you:
  `$env:Path = [Environment]::GetEnvironmentVariable('Path','Machine') + ';' + [Environment]::GetEnvironmentVariable('Path','User')`
- **Port already in use**: something else is listening on 5432, 3000, 9090, 9093, 9200, 8065 or 9898.
  Stop it, or change the left side of the `ports:` entry in `compose.yaml`.
- **Elasticsearch restarts or exits with code 78**: on Linux hosts, run `sysctl -w vm.max_map_count=262144`.
  Docker Desktop already sets this.
- **No logs in Elasticsearch**: check that `docker compose logs fluent-bit` lists `inotify_fs_add ... -json.log`.
  If Docker Desktop stops exposing `/var/lib/docker/containers`, for example with a non-json-file log driver,
  switch podinfo to `logging: driver: fluentd` and add a `forward` input to Fluent Bit.
- **Postgres roles or passwords changed in `.env` but have no effect**: the init script only runs on an
  empty volume. Run `down.ps1 -Volumes`, then `up.ps1`.
- **The Mattermost bot token is lost or invalid**: re-run `scripts/mattermost-bootstrap.ps1`. It issues a new one.
- **The alert doesn't fire**: check that http://localhost:9090/targets shows `podinfo` UP, and that
  the fault container is running (`docker ps --filter name=roottrail-fault`).
- **Memory**: `docker stats --no-stream`. Elasticsearch (about 1.6 GB, 1 GB of it heap) uses the most. Everything else together is under 0.5 GB.
