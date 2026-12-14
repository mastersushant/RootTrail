# RootTrail Helm chart

Deploys `roottrail-api`, `roottrail-worker`, the UI, the Alembic migration Job, the CloudNativePG
database and the NetworkPolicies. Install one release per namespace (object names are fixed).

- `values.yaml`: defaults (profile `pilot`). Every key is commented there.
- `values-pilot.yaml`: pilot overrides. It still holds placeholders (Ingress classes and hosts,
  CIDRs, groups): replace them with the platform team's real values.
- `values-local.yaml`: kind/k3d smoke test (quickstart section 5).

Settings reach the processes as `ROOTTRAIL__<GROUP>__<KEY>` variables, mostly through the ConfigMap
`roottrail-config` (`templates/configmap.yaml`). Both processes run the start-up validator
(`SafetyConfigValidator`) and refuse to start on an unsafe value, so a bad value shows up as a
crash-looping pod with the broken keys listed in its log.

## Secrets

Secrets are never chart values. The chart mounts existing Kubernetes Secrets named in `secrets.*`
under `/var/run/secrets/roottrail/<purpose>`, and **the render fails** when a secret is given
inline. That covers an alert-source `token`, `security.oidc.clientSecret`, `mattermost.token`, any
key named like a password, token or key, an `*.env` variable ending in `TOKEN`, `SECRET`,
`PASSWORD` or `KEY`, and a URL with a password in it.

| Secret (`secrets.*`) | Keys | Mounted in |
|---|---|---|
| `webhookTokens` (`roottrail-webhook-tokens`) | one key per alert source, named like the source | api |
| `callbackHmac` (`roottrail-callback-hmac`) | `key`, and `previous-key` only during a rotation | api, worker |
| `redactionHmac` (`roottrail-redaction-hmac`) | `key` | api, worker |
| `mattermost` (`roottrail-mattermost`) | `token` (bot token) | api, worker |
| `oidcClient` (`roottrail-oidc`) | `client-secret` | api |
| `vllm`, `connectors[]` | see `values.yaml` | worker |
| `settings.ackTracking.sources.<name>.secretName` | `token`, or `username` + `password` (silences API) | worker |

Connector connections (`roottrail.connectors.connections.<name>`, the `connectionRef` of a
service's data sources: type and base URL) have no dedicated chart value yet. Set them on the
worker only, as one JSON variable, for example
`worker.env.ROOTTRAIL__CONNECTORS: '{"connections":{"prom":{"type":"prometheus","options":{"base-url":"http://prometheus.monitoring:9090"}}}}'`
(shape as in `deploy/local/scripts/_roottrail.ps1`), plus a `networkPolicy.egress.*` rule for each
target. Their credentials come from `secrets.connectors`.

## Pilot hardening (Phase 4, US7)

### 1. Mattermost bot: custom role with `create_post_ephemeral` only

`roottrail-api` answers button clicks with ephemeral posts (`POST /api/v4/posts/ephemeral`). That
call needs the `create_post_ephemeral` permission, which ordinary bot accounts don't have. The
2026-12-11 decision is a **custom bot role**: the bot gets exactly this one permission on top of
its defaults. It must not be a system admin and must not get the "post:all" or "post:channels"
bot roles.

Mattermost checks `create_post_ephemeral` as a system-scope permission, so the permission has to
sit in a system role that **only the RootTrail bot holds**. Adding it to `system_user` would give
it to every user. Check the role commands on the pilot's Mattermost version first: the mmctl
permission commands and the System Console screens differ between releases and editions.

With mmctl (a system admin session, `mmctl auth login ...`):

```sh
# 1. The bot (once). Give the token to the platform team for the roottrail-mattermost Secret.
mmctl bot create roottrail --display-name RootTrail
mmctl token generate roottrail roottrail-pilot          # -> key `token` of roottrail-mattermost

# 2. Pick the system role for the bot and check that no other account holds it
#    (System Console > User Management > System Roles, or mmctl user search / the role's members).
ROLE=<role held only by the RootTrail bot>
mmctl permissions show "$ROLE"

# 3. Grant only create_post_ephemeral, then give the role to the bot
mmctl permissions add "$ROLE" create_post_ephemeral
mmctl permissions role assign "$ROLE" roottrail

# 4. Verify: the role lists create_post_ephemeral and nothing you didn't intend, and the bot is
#    not system_admin and has no post:all / post:channels
mmctl permissions show "$ROLE"
mmctl user search roottrail
```

In the System Console: **Integrations > Bot Accounts**. Create the bot with **post:all** and
**post:channels** off and no system-admin role, then add the bot to the RCA channels. Then go to
**User Management > System Roles** (on editions that have it), open the role you reserved for
the bot, enable only **create_post_ephemeral**, and assign the bot under **Assigned People**.

Also set `mattermost.botUserId` (the bot cannot call `GET /api/v4/users/me`), `mattermost.baseUrl`
and `mattermost.actionsUrl`. The last one must point at the internal Ingress (step 3).

Every RCA post links to the web UI at `<ui.baseUrl>/investigations/<id>` (`roottrail.ui.base-url`).
Leave `ui.baseUrl` empty to derive it from the public Ingress (`https://<ingress.public.host>`
when `ingress.public.tlsSecretName` is set); set it when people reach the UI under another URL.

### 2. Trusted proxy CIDRs (`settings.intake.trustedProxyCidrs`)

The intake webhooks check the caller address against each source's `allowed_cidrs`. Behind an
Ingress, the address is the `X-Forwarded-For` entry `settings.intake.trustedProxyHops` from the
right. The chart reads that header **only** when the TCP peer is inside `trustedProxyCidrs`; any
other peer is judged by its own address. Set it to the pod CIDR (or the pod IP range) of the
Ingress controller(s) that front `roottrail-api`, both the public and the internal one. In pilot
the start-up validator refuses an empty list while `trustedProxyHops > 0`. Set
`trustedProxyHops: 0` only when nothing proxies the intake.

Each alert source also needs `allowed_cidrs` (its own networks, never `0.0.0.0/0`) and
`services` in pilot.

### 3. Internal Ingress (`ingress.internal`)

The public Ingress routes only the UI, `/auth` and the browser API prefixes (listed in
`templates/ingress-public.yaml`). It **never** routes the alert intake webhooks
(`/api/v1/intake/*`), the Mattermost callbacks (`/api/v1/integrations/mattermost/*`) or `/mcp`.
Those paths go through the internal Ingress:

```yaml
ingress:
  internal:
    enabled: true
    className: nginx-internal          # a class only internal callers can reach
    host: roottrail-int.internal
    tlsSecretName: roottrail-int-tls
networkPolicy:
  internalIngressController:
    from:
      - namespaceSelector:
          matchLabels:
            kubernetes.io/metadata.name: ingress-nginx-internal
```

The render fails if the internal Ingress has the same host and class as the public one (they would
merge into one public route). Point Alertmanager/Grafana webhooks and `mattermost.actionsUrl` /
`mattermost.dialogCallbackUrls` at the internal host. Set `ingress.internal.intake` or `.mattermost`
to `false` when that caller reaches `roottrail-api` another way (e.g. in-cluster through
`networkPolicy.apiExtraIngressFrom`).

### 4. Metrics port (`api.metricsPort`, default 9465)

`roottrail-api` serves `/metrics` only on this separate listener. The chart adds the container
port `metrics` and the headless Service `roottrail-api-metrics` (port `metrics`). The NetworkPolicy
lets `networkPolicy.monitoring.from` (Prometheus) reach this port, and the worker's
`worker.healthPort`, but **not** the API port. Point your scrape config or ServiceMonitor at the
`metrics` port of `roottrail-api-metrics` and `roottrail-worker-metrics`. The chart ships no
ServiceMonitor. With `api.metricsPort: null`, `/metrics` moves back to the API port and Prometheus
gets no access to the API pods.

### 5. Owner-allowed channel ids (`security.ownerAllowedChannelIds`)

An owning-group OPERATOR may change their service's `shadowChannel` / `incidentChannel` only to a
channel listed here. Any other channel stays a platform-operator change, and an empty list means
owners can't change channels. `roottrail-api` cannot look channels up (its Mattermost guard
allows only callback follow-ups), so **the list is kept by hand**:

1. Get the channel id: in Mattermost, open the channel, then **View Info** (the id is at the
   bottom). Or run `mmctl channel search --team <team> <channel-name> --json`.
2. Add it to `security.ownerAllowedChannelIds` and `helm upgrade`. The API pods roll on the
   config change.
3. Take out the ids of archived or reassigned channels at the same time.

### 6. Rotating the callback HMAC key (`secrets.callbackHmac`)

Button contexts are signed with `key`. To rotate without breaking buttons already posted:

1. Update the Secret: move the current `key` to `previous-key` and put a new random `key`
   (e.g. `openssl rand -base64 48`).
2. Set `mattermost.callbackHmacPreviousKeyNotAfter` to an RFC 3339 instant **at most 30 days**
   ahead (e.g. `2027-01-10T00:00:00Z`) and `helm upgrade`. The pods roll. New posts are signed with
   the new key, and old buttons verify with `previous-key` until that instant.
3. **Within the 30 days**, delete `previous-key` from the Secret, clear
   `callbackHmacPreviousKeyNotAfter` and upgrade again. Callbacks from buttons signed with the
   old key are refused from then on.

### 7. Other pilot values

- `security.platformOperatorGroup`: required in pilot (the validator refuses an empty value).
- `mattermost.identity.authService` (default `openid`): the Mattermost sign-in service that matches
  RootTrail's IdP. `allowUsernameEmailFallback` must stay `false` in pilot (the chart and the
  validator both refuse `true`).
- `mattermost.callbackRateLimit` (5 requests/s, burst 20, per caller address and replica).
- `mattermost.dialogCallbackUrls`: the grade dialog's callback URL as Mattermost reaches the API
  (`https://<internal host>/api/v1/integrations/mattermost/dialogs`). Without it the **Correct** /
  **Partially correct** / **Wrong** buttons cannot open the dialog (the `ChatWriteGuard` refuses a
  dialog URL that is not on this list).

### 8. Monitoring (`serviceMonitor.*`, T183)

With `serviceMonitor.enabled` (on in `values-pilot.yaml`, off by default) the chart renders two
Prometheus Operator `ServiceMonitor`s, `roottrail-api` and `roottrail-worker`. They scrape
`/metrics` (the OpenTelemetry Prometheus exporter) on the port named `metrics` of the headless
Services `roottrail-api-metrics` (`api.metricsPort`, required: the render fails without it) and
`roottrail-worker-metrics` (`worker.healthPort`), never the API port. The cluster needs the
`monitoring.coreos.com` CRDs; set `serviceMonitor.labels` to what the Prometheus
`serviceMonitorSelector` matches, and run Prometheus in a namespace `networkPolicy.monitoring`
admits. `interval` (30s) and `scrapeTimeout` (10s) are per endpoint.

The CNPG cluster runs with `jit: "off"` (`database.postgresqlParameters`): JIT compilation cost
~0.5 s on the investigation list query (UNGRADED filter) that otherwise runs in under 1 ms at 100k
investigations (T187).

## Grading, acknowledgements and reminders (Phase 6, US3)

### Acknowledgement tracking (`settings.ackTracking.*`)

`roottrail-worker` reads the silences of each configured Alertmanager or Grafana alert source and
records a silence that covers an alert as that alert's acknowledgement (`ALERTMANAGER_SILENCE`,
FR-036, research R20). The reads are `GET` only and audited as `EXTERNAL_CALL` `READ`. With no
sources nothing is polled.

| Value | Default | Meaning |
|---|---|---|
| `interval` | `30s` | Poll period (`ROOTTRAIL__ACK_TRACKING__INTERVAL`) |
| `window` | `24h` | Only alerts received within this window are matched against silences |
| `timeout` | `10s` | Timeout of one silences request |
| `maxSilences` | `1000` | Most silences read per source and poll |
| `sources.<name>.baseUrl` | (required) | Absolute `http(s)` URL with no credentials in it. Alertmanager: `GET <baseUrl>/api/v2/silences`; Grafana: `GET <baseUrl>/api/alertmanager/grafana/api/v2/silences` |
| `sources.<name>.type` | `alertSources.<name>.type` | `ALERTMANAGER` or `GRAFANA`. Required when there is no `alertSources.<name>` |
| `sources.<name>.secretName` | none | Existing Secret with key `token` (Bearer, for example a Grafana service-account token) or keys `username` + `password` (Basic). It is mounted only into `roottrail-worker`, at `/var/run/secrets/roottrail/alertsource-<name>`. Leave it out for an unauthenticated in-cluster Alertmanager |
| `sources.<name>.egress` | none | Extra worker NetworkPolicy egress rule for this source, in the same shape as `networkPolicy.egress.*` (`to`, `ports`; `ports` defaults to `networkPolicy.egress.alertmanager.ports`). `0.0.0.0/0` and `::/0` are refused. `networkPolicy.egress.alertmanager` already covers every source it matches |

`<name>` is a lower-case DNS label of at most 40 characters. Use the alert source's name, because
alerts are matched to the silences of the source they came from. The render fails on a bad name, a
bad URL, an unknown `type` or a missing `type`.

```yaml
settings:
  ackTracking:
    sources:
      prod-alertmanager:          # same name as alertSources.prod-alertmanager
        baseUrl: http://alertmanager.monitoring:9093
        egress:
          to: [{namespaceSelector: {matchLabels: {kubernetes.io/metadata.name: monitoring}}}]
          ports: [{port: 9093, protocol: TCP}]
      grafana:
        baseUrl: https://grafana.internal
        type: GRAFANA
        secretName: roottrail-alertsource-grafana
```

### Grade reminders (`settings.gradeReminders.*`)

Every `interval`, `roottrail-worker` reminds the resolver to grade an RCA that is still ungraded
`delay` after its alerts resolved (FR-029). The reminder is a direct message to the Mattermost user
who acknowledged or rated it, or else a reply in the RCA's thread. Each investigation is reminded
once.

| Value | Default | Meaning |
|---|---|---|
| `interval` | `1h` | Run period |
| `delay` | `24h` | Time after the alerts resolved before the reminder is sent |
| `lookback` | `7d` | Investigations that resolved longer ago than this are not reminded |
| `batchLimit` | `100` | Most reminders per run (1-10000) |

Durations take `s`, `m`, `h` or `d` suffixes, or ISO 8601.

## Checks

CI job `helm` (`.github/workflows/ci.yml`) runs `helm lint --strict`, `helm template | kubeconform`
for the default, pilot and local values, then the render assertions:

```sh
uv run --no-project --with pyyaml python deploy/charts/roottrail/tests/assert_render.py
# without a local helm:
HELM="docker run --rm -v $PWD:/w -w /w alpine/helm:3.17.0" \
  uv run --no-project --with pyyaml python deploy/charts/roottrail/tests/assert_render.py
```
