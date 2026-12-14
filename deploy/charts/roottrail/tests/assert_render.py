"""Render assertions for the RootTrail Helm chart (Phase 4 safety controls, Phase 6 settings).

Renders the chart with `helm template` and checks the output:

- H1(e): the public Ingress never routes the intake webhooks, the Mattermost callbacks or /mcp;
  the optional internal Ingress routes exactly those paths.
- M1: with `api.metricsPort` the API gets a named `metrics` container port and a headless Service
  port, and the NetworkPolicy lets Prometheus reach only that port, never the API port.
- L7: an alert-source token (or any other secret) given inline fails the render.
- The Phase 4 settings reach roottrail-config / the API env with safe defaults.
- Phase 6: ack-tracking sources (worker-only Secret mount, per-source egress, validation),
  grade reminders and KPI storm keys in roottrail-config.
- Phase 7: assist-gate thresholds, waiver validity / pending timeout and the waiver approver
  groups in roottrail-config.
- Phase 8: roottrail.intake.volatile-labels in roottrail-config, its label-name validation.
- Phase 9: roottrail.models (with API keys from the vLLM Secret) reaches roottrail-worker and the
  eval, release-gate and memory-promotion Jobs, never roottrail-api; it is validated at render.
- Phase 10: the content-audit CronJobs (T186a) run as roottrail_auditor with only its Secret.
- Phase 10: optional ServiceMonitors for the api/worker metrics ports (T183, on in pilot), the
  finished pilot values, and JIT off on the CNPG cluster (T187).

Run from the repository root (CI job `helm`):

    uv run --no-project --with pyyaml python deploy/charts/roottrail/tests/assert_render.py

`HELM` overrides the helm command, e.g. a container:
    HELM="docker run --rm -v $PWD:/w -w /w alpine/helm:3.17.0"
(the chart is passed as a path relative to the repository root, so a container needs the
repository mounted as its working directory).
"""

import json
import os
import shlex
import subprocess
import sys
from collections.abc import Callable, Iterable
from typing import Any

import yaml

CHART = "deploy/charts/roottrail"
DIGEST = "sha256:" + "0" * 64
BASE = [
    "--set",
    f"images.backend.digest={DIGEST},images.ui.digest={DIGEST},images.eval.digest={DIGEST}",
    "--set",
    "database.backup.destinationPath=s3://ci/roottrail-db",
]
PRIVATE_PATHS = ("/api/v1/intake", "/api/v1/integrations", "/mcp")

Doc = dict[str, Any]


class RenderError(Exception):
    pass


def helm_template(*args: str) -> list[Doc]:
    helm = shlex.split(os.environ.get("HELM", "helm"))
    cmd = [*helm, "template", "roottrail", CHART, "-n", "roottrail", *BASE, *args]
    proc = subprocess.run(cmd, capture_output=True, text=True, check=False)
    if proc.returncode != 0:
        raise RenderError(proc.stderr.strip())
    return [d for d in yaml.safe_load_all(proc.stdout) if d]


def find(docs: Iterable[Doc], kind: str, name: str) -> Doc | None:
    for d in docs:
        if d.get("kind") == kind and d["metadata"]["name"] == name:
            return d
    return None


def get(docs: Iterable[Doc], kind: str, name: str) -> Doc:
    d = find(docs, kind, name)
    assert d is not None, f"{kind}/{name} not rendered"
    return d


def ingress_paths(ing: Doc) -> list[tuple[str, str, str]]:
    out: list[tuple[str, str, str]] = []
    for rule in ing["spec"]["rules"]:
        for p in rule["http"]["paths"]:
            svc = p["backend"]["service"]
            out.append((p["path"], svc["name"], svc["port"].get("name", "")))
    return out


def container(docs: list[Doc], deployment: str, name: str) -> Doc:
    pod = get(docs, "Deployment", deployment)["spec"]["template"]["spec"]
    return next(c for c in pod["containers"] if c["name"] == name)


def env_of(c: Doc) -> dict[str, str]:
    return {e["name"]: e.get("value", "") for e in c.get("env", [])}


def config(docs: list[Doc]) -> dict[str, str]:
    return get(docs, "ConfigMap", "roottrail-config")["data"]


def rule_ports(rule: Doc) -> set[int]:
    return {int(p["port"]) for p in rule.get("ports", [])}


def is_monitoring_rule(rule: Doc) -> bool:
    return any(
        (f.get("namespaceSelector") or {}).get("matchLabels", {}).get("kubernetes.io/metadata.name")
        == "monitoring"
        for f in rule.get("from", [])
    )


def expect_fail(fragment: str, *args: str) -> None:
    error = ""
    try:
        helm_template(*args)
    except RenderError as err:
        error = str(err)
    assert error, f"render succeeded; expected a failure mentioning {fragment!r}"
    assert fragment in error, f"render failed, but without {fragment!r}: {error}"


# --- H1(e): split Ingress ---------------------------------------------------------------------


def test_public_ingress_has_no_machine_paths() -> None:
    docs = helm_template()
    paths = ingress_paths(get(docs, "Ingress", "roottrail-public"))
    for path, _, _ in paths:
        assert path != "/api", "public Ingress routes the whole /api prefix"
        assert not path.startswith(PRIVATE_PATHS), f"public Ingress routes {path}"
    api = {p for p, svc, _ in paths if svc == "roottrail-api"}
    assert {"/auth", "/api/v1/investigations", "/api/v1/services", "/api/v1/me"} <= api
    assert ("/", "roottrail-ui", "http") in paths
    assert find(docs, "Ingress", "roottrail-internal") is None, "internal Ingress is opt-in"


def test_internal_ingress_routes_only_machine_paths() -> None:
    docs = helm_template(
        "--set",
        "ingress.internal.enabled=true,ingress.internal.className=nginx-internal",
        "--set",
        "ingress.internal.annotations.team=platform",
    )
    ing = get(docs, "Ingress", "roottrail-internal")
    assert ing["spec"]["ingressClassName"] == "nginx-internal"
    assert ing["metadata"]["annotations"] == {"team": "platform"}
    assert ingress_paths(ing) == [
        ("/api/v1/intake", "roottrail-api", "http"),
        ("/api/v1/integrations/mattermost", "roottrail-api", "http"),
        ("/mcp", "roottrail-api", "http"),
    ]
    only_intake = helm_template(
        "--set",
        "ingress.internal.enabled=true,ingress.internal.mattermost=false,ingress.internal.mcp=false",
    )
    assert [p for p, _, _ in ingress_paths(get(only_intake, "Ingress", "roottrail-internal"))] == [
        "/api/v1/intake"
    ]


def test_mcp_is_routed_only_by_the_internal_ingress() -> None:
    """T182 (plan P3): /mcp only on the internal Ingress, never on the public one."""
    docs = helm_template("--set", "ingress.internal.enabled=true")
    public = ingress_paths(get(docs, "Ingress", "roottrail-public"))
    for path, service, _ in public:
        # No public path reaches roottrail-api's /mcp (only `/`, the UI, is a prefix of it).
        assert not (service == "roottrail-api" and "/mcp".startswith(path)), path
        assert not path.startswith("/mcp"), path
    internal = ingress_paths(get(docs, "Ingress", "roottrail-internal"))
    assert ("/mcp", "roottrail-api", "http") in internal
    only_mcp = helm_template(
        "--set",
        "ingress.internal.enabled=true,ingress.internal.intake=false,"
        "ingress.internal.mattermost=false",
    )
    assert ingress_paths(get(only_mcp, "Ingress", "roottrail-internal")) == [
        ("/mcp", "roottrail-api", "http")
    ]
    settings = config(docs)
    assert settings["ROOTTRAIL__MCP__AUDIENCES"] == "[]"
    assert settings["ROOTTRAIL__MCP__ADHOC_MAX_TOOL_CALLS"] == "20"
    assert settings["ROOTTRAIL__MCP__ADHOC_WINDOW"] == "PT10M"
    assert settings["ROOTTRAIL__MCP__ENABLED"] == "true"
    # Pilot must name the access-token audience (the start-up validator refuses an empty list).
    pilot = config(helm_template("-f", f"{CHART}/values-pilot.yaml"))
    assert json.loads(pilot["ROOTTRAIL__MCP__AUDIENCES"]), "pilot /mcp needs an audience"
    expect_fail(
        "none of intake, mattermost and mcp is routed",
        "--set",
        "ingress.internal.enabled=true,ingress.internal.intake=false,"
        "ingress.internal.mattermost=false,ingress.internal.mcp=false",
    )


def test_internal_ingress_must_not_merge_with_public() -> None:
    expect_fail(
        "equal the public Ingress",
        "--set",
        "ingress.internal.enabled=true,ingress.internal.host=roottrail.internal",
    )


# --- M1: metrics port -------------------------------------------------------------------------


def test_metrics_port_and_split_network_policy() -> None:
    docs = helm_template("--set", "api.metricsPort=9465")
    api = container(docs, "roottrail-api", "api")
    ports = {p["name"]: p["containerPort"] for p in api["ports"]}
    assert ports == {"http": 8080, "metrics": 9465}
    env = env_of(api)
    assert env["ROOTTRAIL__OBSERVABILITY__API_METRICS_PORT"] == "9465"
    assert env["ROOTTRAIL__OBSERVABILITY__API_METRICS_HOST"] == "0.0.0.0"  # noqa: S104
    svc = get(docs, "Service", "roottrail-api-metrics")
    assert svc["spec"]["clusterIP"] == "None"
    assert svc["spec"]["ports"] == [
        {"name": "metrics", "port": 9465, "targetPort": "metrics", "protocol": "TCP"}
    ]
    main = get(docs, "Service", "roottrail-api")
    assert [p["name"] for p in main["spec"]["ports"]] == ["http"]

    rules = get(docs, "NetworkPolicy", "roottrail-api")["spec"]["ingress"]
    monitoring = [r for r in rules if is_monitoring_rule(r)]
    assert monitoring, "Prometheus has no rule for the metrics port"
    for r in monitoring:
        assert rule_ports(r) == {9465}, f"Prometheus may reach {rule_ports(r)}"
    for r in rules:
        if 8080 in rule_ports(r):
            assert not is_monitoring_rule(r), "Prometheus may reach the API port"


def test_metrics_port_unset_gives_prometheus_nothing() -> None:
    docs = helm_template("--set", "api.metricsPort=null")
    api = container(docs, "roottrail-api", "api")
    assert [p["name"] for p in api["ports"]] == ["http"]
    assert "ROOTTRAIL__OBSERVABILITY__API_METRICS_PORT" not in env_of(api)
    assert find(docs, "Service", "roottrail-api-metrics") is None
    rules = get(docs, "NetworkPolicy", "roottrail-api")["spec"]["ingress"]
    assert not any(is_monitoring_rule(r) for r in rules)


def test_metrics_port_must_differ_from_api_port() -> None:
    expect_fail("must differ from api.port", "--set", "api.metricsPort=8080")


# --- L7: no inline secrets --------------------------------------------------------------------


def test_inline_alert_source_token_fails() -> None:
    expect_fail(
        "inline alert-source tokens are refused",
        "--set-json",
        'alertSources={"alertmanager":{"type":"ALERTMANAGER","token":"s3cr3t"}}',
    )


def test_alert_source_without_token_renders() -> None:
    docs = helm_template(
        "--set-json",
        'alertSources={"alertmanager":{"type":"ALERTMANAGER",'
        '"allowed_cidrs":["10.43.0.0/16"],"services":["payments"]}}',
    )
    value = config(docs)["ROOTTRAIL__ALERT_SOURCES"]
    assert "payments" in value
    assert "token" not in value


def test_other_inline_secrets_fail() -> None:
    expect_fail("secrets are not chart values", "--set", "security.oidc.clientSecret=x")
    expect_fail("secrets are not chart values", "--set", "mattermost.token=x")
    expect_fail("secrets are not chart values", "--set", "api.env.ROOTTRAIL__X__TOKEN=x")
    expect_fail("secrets are not chart values", "--set", "worker.env.VLLM_API_KEY=x")
    expect_fail(
        "carries a password",
        "--set",
        "config.env.ROOTTRAIL__DB__URL=postgresql://u:pw@db:5432/x",
    )
    # *_FILE path settings and Secret names stay allowed
    helm_template("--set", "api.env.ROOTTRAIL__X__TOKEN_FILE=/var/run/secrets/x")


# --- Phase 4 settings -------------------------------------------------------------------------


def test_phase4_settings_defaults() -> None:
    docs = helm_template()
    data = config(docs)
    assert data["ROOTTRAIL__INTAKE__TRUSTED_PROXY_HOPS"] == "1"
    assert data["ROOTTRAIL__INTAKE__TRUSTED_PROXY_CIDRS"] == "[]"
    assert data["ROOTTRAIL__MATTERMOST__IDENTITY__AUTH_SERVICE"] == "openid"
    assert data["ROOTTRAIL__MATTERMOST__IDENTITY__ALLOW_USERNAME_EMAIL_FALLBACK"] == "false"
    assert data["ROOTTRAIL__MATTERMOST__CALLBACK_RATE_LIMIT__REQUESTS_PER_SECOND"] == "5"
    assert data["ROOTTRAIL__MATTERMOST__CALLBACK_RATE_LIMIT__BURST"] == "20"
    assert "ROOTTRAIL__MATTERMOST__CALLBACK_HMAC_PREVIOUS_KEY_NOT_AFTER" not in data
    assert data["ROOTTRAIL__KILL_SWITCH__MAX_STALENESS"] == "PT6S"
    env = env_of(container(docs, "roottrail-api", "api"))
    assert env["ROOTTRAIL__SECURITY__OWNER_ALLOWED_CHANNEL_IDS"] == "[]"
    assert env["ROOTTRAIL__OBSERVABILITY__API_METRICS_PORT"] == "9465"  # safe default: split
    for d in docs:  # every secret comes from a Secret reference; the chart renders none inline
        if d.get("kind") == "Secret":
            assert d["metadata"]["name"].startswith("roottrail-db-"), d["metadata"]["name"]


def test_phase4_settings_values() -> None:
    docs = helm_template(
        "--set-json",
        'settings.intake.trustedProxyCidrs=["10.42.0.0/16"]',
        "--set-json",
        'security.ownerAllowedChannelIds=["abc123"]',
        "--set",
        "mattermost.callbackHmacPreviousKeyNotAfter=2027-01-10T00:00:00Z",
    )
    data = config(docs)
    assert data["ROOTTRAIL__INTAKE__TRUSTED_PROXY_CIDRS"] == '["10.42.0.0/16"]'
    assert data["ROOTTRAIL__MATTERMOST__CALLBACK_HMAC_PREVIOUS_KEY_NOT_AFTER"] == (
        "2027-01-10T00:00:00Z"
    )
    env = env_of(container(docs, "roottrail-api", "api"))
    assert env["ROOTTRAIL__SECURITY__OWNER_ALLOWED_CHANNEL_IDS"] == '["abc123"]'
    expect_fail("RFC 3339", "--set", "mattermost.callbackHmacPreviousKeyNotAfter=next month")


def test_identity_fallback_refused_in_pilot() -> None:
    expect_fail(
        "allowUsernameEmailFallback must be false",
        "--set",
        "mattermost.identity.allowUsernameEmailFallback=true",
    )
    docs = helm_template(
        "--set",
        "global.profile=local,mattermost.identity.allowUsernameEmailFallback=true",
    )
    assert config(docs)["ROOTTRAIL__MATTERMOST__IDENTITY__ALLOW_USERNAME_EMAIL_FALLBACK"] == "true"


def test_pilot_values() -> None:
    docs = helm_template("-f", f"{CHART}/values-pilot.yaml")
    data = config(docs)
    assert data["ROOTTRAIL__INTAKE__TRUSTED_PROXY_CIDRS"] != "[]"
    assert data.get("ROOTTRAIL__SECURITY__PLATFORM_OPERATOR_GROUP")
    assert data["ROOTTRAIL__MATTERMOST__IDENTITY__ALLOW_USERNAME_EMAIL_FALLBACK"] == "false"
    internal = get(docs, "Ingress", "roottrail-internal")
    assert internal["spec"]["ingressClassName"] != get(docs, "Ingress", "roottrail-public")[
        "spec"
    ].get("ingressClassName")


# --- Phase 5 settings -------------------------------------------------------------------------


def test_ui_base_url() -> None:
    """T129: RCA posts link to <roottrail.ui.base-url>/investigations/<id>."""
    assert config(helm_template())["ROOTTRAIL__UI__BASE_URL"] == "http://roottrail.internal"
    pilot = config(helm_template("-f", f"{CHART}/values-pilot.yaml"))
    assert pilot["ROOTTRAIL__UI__BASE_URL"] == "https://roottrail.internal"
    explicit = config(helm_template("--set", "ui.baseUrl=https://ops.example/roottrail/"))
    assert explicit["ROOTTRAIL__UI__BASE_URL"] == "https://ops.example/roottrail"
    expect_fail("absolute http(s) URL", "--set", "ui.baseUrl=roottrail.internal")


# --- Phase 6 settings -------------------------------------------------------------------------

ACK_SOURCES = (
    '{"local-alertmanager":{"baseUrl":"http://alertmanager.monitoring:9093/",'
    '"egress":{"to":[{"namespaceSelector":{"matchLabels":'
    '{"kubernetes.io/metadata.name":"monitoring"}}}]}},'
    '"grafana":{"baseUrl":"https://grafana.internal","type":"grafana",'
    '"secretName":"roottrail-alertsource-grafana"}}'
)


def test_phase6_settings_defaults() -> None:
    docs = helm_template()
    data = config(docs)
    assert data["ROOTTRAIL__ACK_TRACKING__INTERVAL"] == "PT30S"
    assert data["ROOTTRAIL__ACK_TRACKING__WINDOW"] == "PT24H"
    assert data["ROOTTRAIL__ACK_TRACKING__TIMEOUT"] == "PT10S"
    assert data["ROOTTRAIL__ACK_TRACKING__MAX_SILENCES"] == "1000"
    assert data["ROOTTRAIL__ACK_TRACKING__SOURCES"] == "{}"
    assert data["ROOTTRAIL__GRADE_REMINDERS__INTERVAL"] == "PT1H"
    assert data["ROOTTRAIL__GRADE_REMINDERS__DELAY"] == "PT24H"
    assert data["ROOTTRAIL__GRADE_REMINDERS__LOOKBACK"] == "P7D"
    assert data["ROOTTRAIL__GRADE_REMINDERS__BATCH_LIMIT"] == "100"
    assert data["ROOTTRAIL__KPI__STORM__WINDOW"] == "PT10M"
    assert data["ROOTTRAIL__KPI__STORM__MIN_NOTIFICATIONS"] == "20"
    worker = container(docs, "roottrail-worker", "worker")
    assert not any("alertsource" in m["mountPath"] for m in worker["volumeMounts"])


def test_ack_tracking_sources_mount_and_egress() -> None:
    docs = helm_template(
        "--set-json",
        f"settings.ackTracking.sources={ACK_SOURCES}",
        "--set-json",
        'alertSources={"local-alertmanager":{"type":"ALERTMANAGER"}}',
        "--set",
        "settings.gradeReminders.delay=12h,settings.kpi.storm.minNotifications=30",
    )
    data = config(docs)
    assert yaml.safe_load(data["ROOTTRAIL__ACK_TRACKING__SOURCES"]) == {
        "local-alertmanager": {"base-url": "http://alertmanager.monitoring:9093"},
        "grafana": {
            "base-url": "https://grafana.internal",
            "type": "GRAFANA",
            "secret-dir": "/var/run/secrets/roottrail/alertsource-grafana",
        },
    }
    assert data["ROOTTRAIL__GRADE_REMINDERS__DELAY"] == "PT12H"
    assert data["ROOTTRAIL__KPI__STORM__MIN_NOTIFICATIONS"] == "30"
    # The Secret is mounted into the worker only (R14a)
    worker = container(docs, "roottrail-worker", "worker")
    mounts = {m["mountPath"]: m["name"] for m in worker["volumeMounts"]}
    assert mounts["/var/run/secrets/roottrail/alertsource-grafana"] == "secret-alertsource-grafana"
    pod = get(docs, "Deployment", "roottrail-worker")["spec"]["template"]["spec"]
    volume = next(v for v in pod["volumes"] if v["name"] == "secret-alertsource-grafana")
    assert volume["secret"]["secretName"] == "roottrail-alertsource-grafana"
    api = container(docs, "roottrail-api", "api")
    assert not any("alertsource" in m["mountPath"] for m in api.get("volumeMounts", []))
    # The per-source egress rule lands on the worker policy, with the Alertmanager ports
    egress = get(docs, "NetworkPolicy", "roottrail-worker")["spec"]["egress"]
    monitoring = [
        r
        for r in egress
        if any(
            (p.get("namespaceSelector") or {})
            .get("matchLabels", {})
            .get("kubernetes.io/metadata.name")
            == "monitoring"
            for p in r["to"]
        )
    ]
    assert monitoring, "no egress rule for the ack source"
    assert rule_ports(monitoring[0]) == {9093, 3000, 443}
    api_egress = get(docs, "NetworkPolicy", "roottrail-api")["spec"]["egress"]
    assert monitoring[0] not in api_egress


def test_ack_tracking_sources_are_validated() -> None:
    expect_fail(
        "type is required",
        "--set-json",
        'settings.ackTracking.sources={"am":{"baseUrl":"http://am:9093"}}',
    )
    expect_fail(
        "absolute http(s) URL",
        "--set-json",
        'settings.ackTracking.sources={"am":{"baseUrl":"http://u:p@am:9093","type":"ALERTMANAGER"}}',
    )
    expect_fail(
        "DNS label",
        "--set-json",
        'settings.ackTracking.sources={"Bad_Name":{"baseUrl":"http://am","type":"ALERTMANAGER"}}',
    )
    expect_fail(
        "is not allowed",
        "--set-json",
        'settings.ackTracking.sources={"am":{"baseUrl":"http://am","type":"ALERTMANAGER",'
        '"egress":{"to":[{"ipBlock":{"cidr":"0.0.0.0/0"}}]}}}',
    )
    # L7: credentials are never values, here either
    expect_fail(
        "secrets are not chart values",
        "--set-json",
        'settings.ackTracking.sources={"am":{"baseUrl":"http://am","type":"GRAFANA",'
        '"token":"s3cr3t"}}',
    )
    expect_fail(
        "secrets are not chart values",
        "--set-json",
        'settings.ackTracking.sources={"am":{"baseUrl":"http://am","type":"GRAFANA",'
        '"password":"s3cr3t"}}',
    )


# --- Phase 7 settings -------------------------------------------------------------------------


def test_phase7_settings_defaults() -> None:
    data = config(helm_template())
    assert data["ROOTTRAIL__POSTING_MODE__ASSIST_GATE__MIN_TOP1_ACCURACY"] == "0.50"
    assert data["ROOTTRAIL__POSTING_MODE__ASSIST_GATE__MIN_GRADED"] == "20"
    assert data["ROOTTRAIL__POSTING_MODE__ASSIST_GATE__LOOKBACK_DAYS"] == "90"
    assert data["ROOTTRAIL__POSTING_MODE__ASSIST_GATE__WAIVER__VALIDITY_DAYS"] == "90"
    assert data["ROOTTRAIL__POSTING_MODE__ASSIST_GATE__WAIVER__PENDING_TIMEOUT_DAYS"] == "7"
    assert data["ROOTTRAIL__BENCHMARK__WAIVER__APPROVER_GROUPS"] == '["tech-lead","product-lead"]'


def test_phase7_settings_values() -> None:
    data = config(
        helm_template(
            "--set",
            "settings.postingMode.assistGate.minTop1Accuracy=0.6,"
            "settings.postingMode.assistGate.minGraded=30,"
            "settings.postingMode.assistGate.lookbackDays=60,"
            "settings.postingMode.assistGate.waiver.validityDays=30,"
            "settings.postingMode.assistGate.waiver.pendingTimeoutDays=3",
            "--set-json",
            'settings.benchmark.waiver.approverGroups=["sre-leads","product-owners"]',
        )
    )
    assert data["ROOTTRAIL__POSTING_MODE__ASSIST_GATE__MIN_TOP1_ACCURACY"] == "0.6"
    assert data["ROOTTRAIL__POSTING_MODE__ASSIST_GATE__MIN_GRADED"] == "30"
    assert data["ROOTTRAIL__POSTING_MODE__ASSIST_GATE__LOOKBACK_DAYS"] == "60"
    assert data["ROOTTRAIL__POSTING_MODE__ASSIST_GATE__WAIVER__VALIDITY_DAYS"] == "30"
    assert data["ROOTTRAIL__POSTING_MODE__ASSIST_GATE__WAIVER__PENDING_TIMEOUT_DAYS"] == "3"
    assert data["ROOTTRAIL__BENCHMARK__WAIVER__APPROVER_GROUPS"] == (
        '["sre-leads","product-owners"]'
    )


# --- Phase 8 settings -------------------------------------------------------------------------


def test_phase8_volatile_labels() -> None:
    data = config(helm_template())
    assert data["ROOTTRAIL__INTAKE__VOLATILE_LABELS"] == '["pod","instance","container_id","__*"]'
    data = config(helm_template("--set-json", 'settings.intake.volatileLabels=["pod","k8s_*"]'))
    assert data["ROOTTRAIL__INTAKE__VOLATILE_LABELS"] == '["pod","k8s_*"]'
    data = config(helm_template("--set-json", "settings.intake.volatileLabels=[]"))
    assert data["ROOTTRAIL__INTAKE__VOLATILE_LABELS"] == "[]"
    expect_fail("is not a label name", "--set-json", 'settings.intake.volatileLabels=["a-b"]')
    expect_fail("is not a label name", "--set-json", 'settings.intake.volatileLabels=["*"]')
    expect_fail("must be a list", "--set", "settings.intake.volatileLabels=pod")


# --- Phase 9: pilot benchmark Job and release-gate hook (T175, T175d) -------------------------


def _job_pod(docs: list[Doc], name: str) -> Doc:
    return get(docs, "Job", name)["spec"]["template"]["spec"]


def _secret_refs(c: Doc) -> set[str]:
    return {
        e["valueFrom"]["secretKeyRef"]["name"]
        for e in c.get("env", [])
        if "secretKeyRef" in e.get("valueFrom", {})
    }


def _mounted_secrets(pod: Doc) -> set[str]:
    return {v["secret"]["secretName"] for v in pod.get("volumes", []) if "secret" in v}


def test_phase9_jobs_off_by_default() -> None:
    docs = helm_template()
    assert find(docs, "Job", "roottrail-eval") is None
    assert find(docs, "Job", "roottrail-release-gate") is None
    # The api/worker settings reject roottrail.benchmark.release-gate.* (extra="forbid", T188):
    # it reaches only the release-gate hook Job (test_phase9_release_gate_hook)
    assert "ROOTTRAIL__BENCHMARK__RELEASE_GATE__TOLERANCE" not in config(docs)


def test_phase9_eval_job() -> None:
    docs = helm_template("--set", "evalJob.enabled=true")
    sa = get(docs, "ServiceAccount", "roottrail-eval")
    assert sa["automountServiceAccountToken"] is False
    pod = _job_pod(docs, "roottrail-eval")
    assert pod["serviceAccountName"] == "roottrail-eval"
    assert pod["automountServiceAccountToken"] is False
    assert pod["securityContext"]["runAsNonRoot"] is True
    [c] = pod["containers"]
    assert c["command"] == ["roottrail-eval", "run", "--suite", "pilot"]
    assert "eval" in c["image"]
    assert c["resources"]["limits"]["memory"] == "1Gi"
    assert get(docs, "Job", "roottrail-eval")["spec"]["activeDeadlineSeconds"] == 14400
    env = env_of(c)
    assert "roottrail_app:" in env["ROOTTRAIL__DB__URL"]
    assert "ROOTTRAIL__DB__MIGRATOR_URL" not in env
    assert _secret_refs(c) == {"roottrail-db-app"}  # never the migrator or gate role
    assert "roottrail-db-migrator" not in _mounted_secrets(pod)
    assert not any(
        r.get("kind") in {"Role", "ClusterRole", "RoleBinding"}
        and "roottrail-eval" in str(r.get("subjects", ""))
        for r in docs
    )


def test_phase9_release_gate_hook() -> None:
    docs = helm_template("-f", f"{CHART}/values-pilot.yaml", "--set", "releaseGate.release=1.6.0")
    job = get(docs, "Job", "roottrail-release-gate")
    hook = job["metadata"]["annotations"]
    assert hook["helm.sh/hook"] == "pre-upgrade"
    migrate = get(docs, "Job", "roottrail-migrate")["metadata"]["annotations"]
    assert int(hook["helm.sh/hook-weight"]) < int(migrate["helm.sh/hook-weight"])
    sa = get(docs, "ServiceAccount", "roottrail-release-gate")
    assert sa["metadata"]["annotations"]["helm.sh/hook"] == "pre-upgrade"
    assert int(sa["metadata"]["annotations"]["helm.sh/hook-weight"]) < int(
        hook["helm.sh/hook-weight"]
    )
    assert sa["automountServiceAccountToken"] is False
    pod = _job_pod(docs, "roottrail-release-gate")
    assert pod["serviceAccountName"] == "roottrail-release-gate"
    assert pod["automountServiceAccountToken"] is False
    [c] = pod["containers"]
    assert c["command"] == ["roottrail-eval", "run", "--suite", "pilot", "--release", "1.6.0"]
    env = env_of(c)
    assert "roottrail_gate:" in env["ROOTTRAIL__DB__GATE_URL"]
    assert (
        env["ROOTTRAIL__DB__GATE_URL"].endswith("/postgres")
        or "/postgres?" in env["ROOTTRAIL__DB__GATE_URL"]
    )
    assert "roottrail_app:" in env["ROOTTRAIL__DB__URL"]
    assert "ROOTTRAIL__DB__MIGRATOR_URL" not in env
    assert env["ROOTTRAIL__BENCHMARK__RELEASE_GATE__TOLERANCE"] == "0.0"
    # Pilot configures settings.models (T183), so the gate also reads the vLLM API keys.
    assert _secret_refs(c) == {"roottrail-db-app", "roottrail-db-gate", "roottrail-vllm"}
    assert "roottrail-db-migrator" not in _mounted_secrets(pod)
    # Release defaults to the chart appVersion
    docs = helm_template("--set", "releaseGate.enabled=true")
    [c] = _job_pod(docs, "roottrail-release-gate")["containers"]
    assert c["command"][-2] == "--release"
    assert c["command"][-1]


# --- Phase 9: roottrail.models reaches the worker and the eval Jobs, never the API (T175d) ------

MODELS = {
    "allowedCidrs": ["10.0.0.0/8"],
    "profiles": {
        "large-reasoner": {
            "baseUrl": "http://vllm-large.vllm:8000/v1",
            "model": "qwen-large",
            "temperature": 0.1,
            "maxTokens": 4096,
            "apiKeySecretKey": "large-reasoner",
        },
        "embedder": {
            "baseUrl": "http://vllm-embed.vllm:8000/v1",
            "model": "bge-m3",
            "dimensions": 1024,
        },
    },
    "routes": {
        "planner": "large-reasoner",
        "analyst": "large-reasoner",
        "verifier": "large-reasoner",
        "summarizer": "large-reasoner",
        "embedding": "embedder",
    },
    "roleApiKeySecretKeys": {"verifier": "verifier-key"},
}
MODEL_WORKLOADS = ("worker", "eval", "release-gate", "memory-promotion")


def _models_args(models: Any = None) -> list[str]:
    return [
        "--set",
        "evalJob.enabled=true,releaseGate.enabled=true",
        "--set-json",
        "settings.models=" + json.dumps(MODELS if models is None else models),
    ]


def _model_containers(docs: list[Doc]) -> dict[str, Doc]:
    cron = get(docs, "CronJob", "roottrail-memory-promotion")
    return {
        "worker": container(docs, "roottrail-worker", "worker"),
        "eval": _job_pod(docs, "roottrail-eval")["containers"][0],
        "release-gate": _job_pod(docs, "roottrail-release-gate")["containers"][0],
        "memory-promotion": cron["spec"]["jobTemplate"]["spec"]["template"]["spec"]["containers"][
            0
        ],
        "api": container(docs, "roottrail-api", "api"),
    }


def test_phase9_models_not_rendered_by_default() -> None:
    docs = helm_template("--set", "evalJob.enabled=true,releaseGate.enabled=true")
    for name, c in _model_containers(docs).items():
        assert not any(e["name"].startswith("ROOTTRAIL__MODELS") for e in c.get("env", [])), name
    assert "ROOTTRAIL__MODELS" not in config(docs)


def test_phase9_models_reach_worker_and_jobs_not_api() -> None:
    docs = helm_template(*_models_args())
    containers = _model_containers(docs)
    for name in MODEL_WORKLOADS:
        env = env_of(containers[name])
        models = json.loads(env["ROOTTRAIL__MODELS"])
        assert models["routes"]["embedding"] == "embedder", name
        assert models["allowed-cidrs"] == ["10.0.0.0/8"]
        large = models["profiles"]["large-reasoner"]
        assert large == {
            "base-url": "http://vllm-large.vllm:8000/v1",
            "model": "qwen-large",
            "temperature": 0.1,
            "max-tokens": 4096,
        }, name
        assert models["profiles"]["embedder"]["dimensions"] == 1024
        keys = {
            e["name"]: e["valueFrom"]["secretKeyRef"]
            for e in containers[name]["env"]
            if e["name"].startswith("ROOTTRAIL__MODELS__")
        }
        assert keys == {
            "ROOTTRAIL__MODELS__PROFILES__large-reasoner__API_KEY": {
                "name": "roottrail-vllm",
                "key": "large-reasoner",
            },
            "ROOTTRAIL__MODELS__ROLE_API_KEYS__verifier": {
                "name": "roottrail-vllm",
                "key": "verifier-key",
            },
        }, name
    api = containers["api"]
    assert not any(e["name"].startswith("ROOTTRAIL__MODELS") for e in api.get("env", []))
    assert "ROOTTRAIL__MODELS" not in config(docs)
    assert "qwen-large" not in json.dumps(get(docs, "Deployment", "roottrail-api"))


def test_phase9_models_are_validated() -> None:
    inline = json.loads(json.dumps(MODELS))
    inline["profiles"]["embedder"]["apiKey"] = "sk-123"
    expect_fail("secrets are not chart values", *_models_args(inline))
    unknown_route = json.loads(json.dumps(MODELS))
    unknown_route["routes"]["verifier"] = "missing"
    expect_fail('unknown profile "missing"', *_models_args(unknown_route))
    no_route = json.loads(json.dumps(MODELS))
    del no_route["routes"]["planner"]
    expect_fail("settings.models.routes.planner is required", *_models_args(no_route))
    bad_key = json.loads(json.dumps(MODELS))
    bad_key["profiles"]["embedder"]["dims"] = 1
    expect_fail("is not a model profile setting", *_models_args(bad_key))
    bad_url = json.loads(json.dumps(MODELS))
    bad_url["profiles"]["embedder"]["baseUrl"] = "http://u:p@vllm/v1"
    expect_fail("must be an absolute http(s) URL", *_models_args(bad_url))
    bad_name = json.loads(json.dumps(MODELS))
    bad_name["profiles"]["Big_One"] = bad_name["profiles"].pop("embedder")
    bad_name["routes"]["embedding"] = "Big_One"
    expect_fail("lower-case DNS label", *_models_args(bad_name))


# --- Phase 10: content-audit CronJob (T186a; plan P16, research R26) ---------------------------


def _cron_pod(docs: list[Doc], name: str) -> Doc:
    return get(docs, "CronJob", name)["spec"]["jobTemplate"]["spec"]["template"]["spec"]


def test_phase10_content_audit_cronjobs() -> None:
    docs = helm_template("--set", "settings.contentAudit.sampleSize=500")
    sa = get(docs, "ServiceAccount", "roottrail-content-audit")
    assert sa["automountServiceAccountToken"] is False
    for name, scope, suspended in (
        ("roottrail-content-audit", "all", False),
        ("roottrail-content-audit-import", "import", True),
    ):
        cron = get(docs, "CronJob", name)
        assert cron["spec"]["schedule"] == "0 4 1 * *"
        assert cron["spec"]["concurrencyPolicy"] == "Forbid"
        assert cron["spec"]["suspend"] is suspended
        assert cron["spec"]["jobTemplate"]["spec"]["backoffLimit"] == 0
        pod = _cron_pod(docs, name)
        assert pod["serviceAccountName"] == "roottrail-content-audit"
        assert pod["automountServiceAccountToken"] is False
        assert pod["securityContext"]["runAsNonRoot"] is True
        [c] = pod["containers"]
        assert c["command"] == ["roottrail-worker", "job", "content-audit"]
        assert c["args"] == ["--scope", scope]
        assert "backend" in c["image"]
        assert c["securityContext"]["readOnlyRootFilesystem"] is True
        env = env_of(c)
        assert "roottrail_auditor:" in env["ROOTTRAIL__DB__AUDITOR_URL"]
        assert env["ROOTTRAIL__CONTENT_AUDIT__SAMPLE_SIZE"] == "500"
        assert not {"ROOTTRAIL__DB__URL", "ROOTTRAIL__DB__MIGRATOR_URL"} & set(env)
        assert _secret_refs(c) == {"roottrail-db-auditor"}  # its own Secret, nothing else
        assert _mounted_secrets(pod) == set()
        assert "envFrom" not in c
    assert not any(
        r.get("kind") in {"Role", "ClusterRole", "RoleBinding", "ClusterRoleBinding"}
        and "roottrail-content-audit" in str(r.get("subjects", ""))
        for r in docs
    )
    netpol = get(docs, "NetworkPolicy", "roottrail-db-only-jobs")
    [expr] = netpol["spec"]["podSelector"]["matchExpressions"]
    assert "content-audit" in expr["values"]
    # The auditor Secret reaches no other workload.
    for d in docs:
        if d.get("kind") in {"Deployment", "Job"}:
            assert "roottrail-db-auditor" not in json.dumps(d), d["metadata"]["name"]


def test_phase10_content_audit_schedule_and_disable() -> None:
    docs = helm_template("--set", "settings.contentAudit.schedule=0 3 * * 1")
    assert get(docs, "CronJob", "roottrail-content-audit")["spec"]["schedule"] == "0 3 * * 1"
    docs = helm_template("--set", "contentAuditJob.enabled=false")
    assert find(docs, "CronJob", "roottrail-content-audit") is None
    assert find(docs, "ServiceAccount", "roottrail-content-audit") is None


# --- Phase 10: ServiceMonitors, finished pilot values (T183), JIT off (T187) ------------------


def test_phase10_service_monitors_off_by_default() -> None:
    docs = helm_template()
    assert not [d for d in docs if d.get("kind") == "ServiceMonitor"]


def test_phase10_service_monitors_in_pilot() -> None:
    docs = helm_template("-f", f"{CHART}/values-pilot.yaml")
    monitors = {d["metadata"]["name"]: d for d in docs if d.get("kind") == "ServiceMonitor"}
    assert set(monitors) == {"roottrail-api", "roottrail-worker"}
    for component, monitor in (
        ("api", monitors["roottrail-api"]),
        ("worker", monitors["roottrail-worker"]),
    ):
        assert monitor["apiVersion"] == "monitoring.coreos.com/v1"
        assert monitor["metadata"]["labels"]["release"] == "kube-prometheus-stack"
        selector = monitor["spec"]["selector"]["matchLabels"]
        assert selector["app.kubernetes.io/component"] == component
        assert monitor["spec"]["namespaceSelector"] == {"matchNames": ["roottrail"]}
        [endpoint] = monitor["spec"]["endpoints"]
        assert endpoint["port"] == "metrics"
        assert endpoint["path"] == "/metrics"
        # The named port exists only on the component's headless metrics Service, never on the
        # API Service (security review M1).
        services = [
            d
            for d in docs
            if d.get("kind") == "Service"
            and all(d["metadata"]["labels"].get(k) == v for k, v in selector.items())
        ]
        with_metrics = [
            d["metadata"]["name"]
            for d in services
            if any(p.get("name") == "metrics" for p in d["spec"]["ports"])
        ]
        assert with_metrics == [f"roottrail-{component}-metrics"], with_metrics


def test_phase10_service_monitor_needs_api_metrics_port() -> None:
    expect_fail(
        "serviceMonitor.enabled needs api.metricsPort",
        "--set",
        "serviceMonitor.enabled=true,api.metricsPort=null",
    )


def test_phase10_pilot_values_finished() -> None:
    docs = helm_template("-f", f"{CHART}/values-pilot.yaml")
    data = config(docs)
    worker_env = env_of(container(docs, "roottrail-worker", "worker"))
    api_env = env_of(container(docs, "roottrail-api", "api"))
    assert "ROOTTRAIL__MODELS" in json.dumps(worker_env) or "ROOTTRAIL__MODELS" in json.dumps(data)
    assert "ROOTTRAIL__MODELS" not in json.dumps(api_env)
    rendered = json.dumps(docs)
    assert "mattermost.internal" in rendered
    assert "otel-collector.observability:4317" in rendered
    cluster = get(docs, "Cluster", "roottrail-db")
    assert cluster["spec"]["postgresql"]["parameters"]["jit"] == "off"


def test_phase10_jit_off_by_default() -> None:
    cluster = get(helm_template(), "Cluster", "roottrail-db")
    assert cluster["spec"]["postgresql"]["parameters"]["jit"] == "off"


TESTS: list[Callable[[], None]] = [
    obj for name, obj in sorted(globals().items()) if name.startswith("test_") and callable(obj)
]


def main() -> int:
    failed = 0
    for test in TESTS:
        try:
            test()
        except (AssertionError, RenderError) as err:
            failed += 1
            sys.stdout.write(f"FAIL {test.__name__}: {err}\n")
        else:
            sys.stdout.write(f"ok   {test.__name__}\n")
    sys.stdout.write(f"{len(TESTS) - failed} passed, {failed} failed\n")
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
