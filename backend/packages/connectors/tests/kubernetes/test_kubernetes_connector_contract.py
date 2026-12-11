"""``KubernetesConnector`` against ``ConnectorContractSuite`` (T061).

pytest-httpserver stubs the Kubernetes API paths for events, workloads and rollout history
(incl. faults); the guard is the production ``KubernetesCallGuard``.
"""

import json
import socket
import threading
import uuid
from collections.abc import AsyncIterator, Callable, Iterator, Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from kubernetes.aio.client import AppsV1Api, CoreV1Api
from pydantic import SecretStr
from pytest_httpserver import HTTPServer
from werkzeug import Request, Response

from roottrail_connectors.kubernetes import (
    KubernetesConnection,
    KubernetesConnector,
    classify_request,
    matches_label_selector,
)
from roottrail_connectors.spi import (
    ConnectionRef,
    Connector,
    ConnectorQuery,
    ExecutionContext,
    K8sEventsQuery,
    K8sRolloutHistoryQuery,
    K8sWorkloadStateQuery,
    KubernetesScope,
    QueryInvalid,
    ReadOnlyViolation,
    ResultStatus,
    ScopeViolation,
    ServiceScope,
    TimeRange,
    WorkloadKind,
)
from roottrail_connectors.testing.contract import (
    ConnectorContractSuite,
    ContractCase,
    ContractHarness,
    Scenario,
)
from roottrail_safety.policy import KubernetesCallGuard

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
WINDOW = TimeRange(start=NOW - timedelta(minutes=30), end=NOW)
CHANGES = TimeRange(start=NOW - timedelta(hours=6), end=NOW)
CONNECTION = "k8s-demo"
CLUSTER = "kind-roottrail"
NS = "demo"
BYTE_CAP = 2048
# Built at runtime so secret scanners do not flag this fake canary.
SECRET = "eyJhbGciOiJSUzI1NiJ9" + ".k8s-sa-canary-Zx81kQ2mN4pL7vR9sT3w"  # fake, not a credential
ENV_SECRET = "pg-password-" + "Qw3rTy9"  # a pod env value that must never leave the connector

EVENTS_PATH = f"/api/v1/namespaces/{NS}/events"


def _ts(delta: timedelta) -> str:
    return (NOW - delta).strftime("%Y-%m-%dT%H:%M:%SZ")


def event(i: int, *, minutes_ago: int = 5, message: str | None = None) -> dict[str, Any]:
    return {
        "metadata": {"name": f"podinfo.{i}", "namespace": NS},
        "involvedObject": {"kind": "Pod", "name": f"podinfo-{i}", "namespace": NS},
        "reason": "BackOff",
        "message": message or f"Back-off restarting failed container ({i})",
        "type": "Warning",
        "count": i + 1,
        "firstTimestamp": _ts(timedelta(minutes=minutes_ago + 2)),
        "lastTimestamp": _ts(timedelta(minutes=minutes_ago, seconds=i)),
    }


def pod(name: str, *, restarts: int = 0) -> dict[str, Any]:
    return {
        "metadata": {"name": name, "namespace": NS, "labels": {"app": "podinfo"}},
        "spec": {
            "nodeName": "kind-control-plane",
            "containers": [
                {
                    "name": "podinfod",
                    "image": "ghcr.io/stefanprodan/podinfo:6.7.1",
                    "env": [{"name": "DB_PASSWORD", "value": ENV_SECRET}],
                    "resources": {"limits": {"memory": "64Mi"}, "requests": {"cpu": "10m"}},
                }
            ],
        },
        "status": {
            "phase": "Running",
            "conditions": [{"type": "Ready", "status": "False", "reason": "ContainersNotReady"}],
            "containerStatuses": [
                {
                    "name": "podinfod",
                    "restartCount": restarts,
                    "state": {"waiting": {"reason": "CrashLoopBackOff", "message": "back-off"}},
                    "lastState": {"terminated": {"reason": "OOMKilled", "exitCode": 137}},
                }
            ],
        },
    }


def deployment() -> dict[str, Any]:
    return {
        "metadata": {"name": "podinfo", "namespace": NS, "uid": "dep-uid-1"},
        "spec": {
            "replicas": 2,
            "selector": {"matchLabels": {"app": "podinfo"}},
            "template": {
                "spec": {
                    "containers": [
                        {
                            "name": "podinfod",
                            "image": "ghcr.io/stefanprodan/podinfo:6.7.1",
                            "env": [{"name": "DB_PASSWORD", "value": ENV_SECRET}],
                        }
                    ]
                }
            },
        },
        "status": {
            "readyReplicas": 1,
            "conditions": [{"type": "Available", "status": "False", "reason": "MinimumReplicas"}],
        },
    }


def replicaset(revision: int, hours_ago: float, *, owner: str = "dep-uid-1") -> dict[str, Any]:
    return {
        "metadata": {
            "name": f"podinfo-{revision}",
            "namespace": NS,
            "creationTimestamp": _ts(timedelta(hours=hours_ago)),
            "annotations": {
                "deployment.kubernetes.io/revision": str(revision),
                "kubernetes.io/change-cause": f"deploy {revision}",
            },
            "ownerReferences": [{"kind": "Deployment", "name": "podinfo", "uid": owner}],
        },
        "spec": {
            "template": {
                "spec": {"containers": [{"name": "podinfod", "image": f"podinfo:6.7.{revision}"}]}
            }
        },
    }


def _list(items: Sequence[dict[str, Any]], cont: str | None = None) -> Response:
    body = {"kind": "List", "metadata": {"continue": cont} if cont else {}, "items": list(items)}
    return Response(json.dumps(body), status=200, content_type="application/json")


def _status(code: int, message: str) -> Response:
    body = {"kind": "Status", "status": "Failure", "message": message, "code": code}
    return Response(json.dumps(body), status=code, content_type="application/json")


def _closed_port() -> int:
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return probe.getsockname()[1]


class KubernetesHarness:
    secret = SECRET
    record_byte_cap = BYTE_CAP
    paged_total = 5
    not_applicable: Mapping[ContractCase, str] = {}

    def __init__(self, server: HTTPServer) -> None:
        self.server = server
        self.release = threading.Event()
        self.guard = KubernetesCallGuard()
        self.built: list[KubernetesConnector] = []
        self.k8s = self.build(server.url_for("").rstrip("/"))
        self.connector: Connector = self.k8s
        self.label_selector: str | None = None

    def build(self, url: str) -> KubernetesConnector:
        connector = KubernetesConnector(
            KubernetesConnection(
                ref=ConnectionRef(name=CONNECTION, connector_type="kubernetes"),
                cluster=CLUSTER,
                server=url,
                token=SecretStr(SECRET),
                record_byte_cap=BYTE_CAP,
            ),
            self.guard,
            clock=lambda: NOW,
        )
        self.built.append(connector)
        self.k8s = connector
        self.connector = connector
        return connector

    def route(self, path: str, handler: Callable[[Request], Response]) -> None:
        self.server.expect_request(path).respond_with_handler(handler)

    async def arrange(self, scenario: Scenario) -> ConnectorQuery:
        self.server.clear()
        query = K8sEventsQuery(cluster=CLUSTER, namespace=NS, range=WINDOW)
        match scenario:
            case Scenario.SUCCESS:
                self.route(EVENTS_PATH, lambda _: _list([event(i) for i in range(3)]))
            case Scenario.EMPTY:
                old = [event(i, minutes_ago=120) for i in range(2)]
                self.route(EVENTS_PATH, lambda _: _list(old))
            case Scenario.SERVER_ERROR:
                self.route(EVENTS_PATH, lambda _: _status(500, "etcdserver: request timed out"))
            case Scenario.UNREACHABLE:
                self.build(f"http://127.0.0.1:{_closed_port()}")
            case Scenario.QUERY_ERROR:
                self.route(EVENTS_PATH, lambda _: _status(400, "field label not supported"))
                query = K8sEventsQuery(
                    cluster=CLUSTER, namespace=NS, involved_object="Pod/podinfo-0", range=WINDOW
                )
            case Scenario.SLOW:

                def slow(_: Request) -> Response:
                    self.release.wait(10)
                    return _list([])

                self.route(EVENTS_PATH, slow)
            case Scenario.PAGED:
                items = [event(i) for i in range(self.paged_total)]

                def paged(request: Request) -> Response:
                    if request.args.get("continue") == "page-2":
                        return _list(items[3:])
                    return _list(items[:3], cont="page-2")

                self.route(EVENTS_PATH, paged)
            case Scenario.OVERSIZED:
                items = [event(i) for i in range(4)]
                items[0] = event(0, message="OOM " + "x" * (BYTE_CAP * 4))
                self.route(EVENTS_PATH, lambda _: _list(items))
            case Scenario.SECRET_IN_ERROR:
                self.route(
                    EVENTS_PATH, lambda _: _status(401, f"token {SECRET} is not valid for this")
                )
        return query

    def context(
        self,
        *,
        timeout: timedelta = timedelta(seconds=10),
        max_results: int = 100,
        page_token: str | None = None,
    ) -> ExecutionContext:
        return ExecutionContext(
            investigation_id=uuid.UUID("0193f0a0-0000-7000-8000-000000000003"),
            scope=ServiceScope(
                service_key="podinfo",
                kubernetes=(
                    KubernetesScope(
                        data_source=CONNECTION,
                        cluster=CLUSTER,
                        namespaces=(NS,),
                        label_selector=self.label_selector,
                    ),
                ),
                lookback_telemetry=timedelta(minutes=60),
                lookback_changes=timedelta(hours=24),
            ),
            connection=ConnectionRef(name=CONNECTION, connector_type="kubernetes"),
            timeout=timeout,
            max_results=max_results,
            page_token=page_token,
        )

    def out_of_scope_queries(self) -> Sequence[ConnectorQuery]:
        return (
            K8sEventsQuery(cluster=CLUSTER, namespace="kube-system", range=WINDOW),
            K8sEventsQuery(cluster="prod-eu", namespace=NS, range=WINDOW),
            K8sWorkloadStateQuery(
                cluster=CLUSTER, namespace="payments", kind=WorkloadKind.POD, range=WINDOW
            ),
            K8sEventsQuery(
                cluster=CLUSTER,
                namespace=NS,
                range=TimeRange(start=NOW - timedelta(hours=3), end=NOW),
            ),
            K8sRolloutHistoryQuery(
                cluster=CLUSTER,
                namespace=NS,
                deployment="podinfo",
                range=TimeRange(start=NOW - timedelta(hours=48), end=NOW),
            ),
        )

    def wire_calls(self) -> int:
        return len(self.server.log)

    async def attempt_forbidden_operation(self) -> None:
        api = await self.k8s.api_client()
        await CoreV1Api(api).list_namespaced_secret(NS)

    async def aclose(self) -> None:
        self.release.set()
        for connector in self.built:
            await connector.aclose()


@pytest.fixture
def k8s_server() -> Iterator[HTTPServer]:
    server = HTTPServer(host="127.0.0.1", port=0, threaded=True)
    server.start()
    yield server
    server.clear()
    if server.is_running():
        server.stop()


class TestKubernetesConnectorContract(ConnectorContractSuite):
    @pytest.fixture
    async def harness(self, k8s_server: HTTPServer) -> AsyncIterator[ContractHarness]:
        harness = KubernetesHarness(k8s_server)
        yield harness
        await harness.aclose()


# --- Kubernetes-specific cases -------------------------------------------------------------------


@pytest.fixture
async def harness(k8s_server: HTTPServer) -> AsyncIterator[KubernetesHarness]:
    harness = KubernetesHarness(k8s_server)
    yield harness
    await harness.aclose()


async def test_events_request_shape_and_records(harness: KubernetesHarness) -> None:
    harness.route(EVENTS_PATH, lambda _: _list([event(0), event(1)]))
    query = K8sEventsQuery(
        cluster=CLUSTER, namespace=NS, involved_object="Pod/podinfo-1", range=WINDOW
    )
    result = await harness.connector.execute(query, harness.context())
    request, _ = harness.server.log[0]
    assert request.args["fieldSelector"] == "involvedObject.kind=Pod,involvedObject.name=podinfo-1"
    assert request.headers["Authorization"] == f"Bearer {SECRET}"
    assert result.executed_query.startswith(f"GET {EVENTS_PATH}?fieldSelector=")
    assert SECRET not in result.executed_query
    events = [r for r in result.records if r.kind == "k8s_event"]
    assert [e.involved_object for e in events] == ["Pod/podinfo-0", "Pod/podinfo-1"]
    assert events[0].reason == "BackOff"
    assert events[0].count == 1


async def test_pods_state_never_carries_env_values(harness: KubernetesHarness) -> None:
    harness.label_selector = "app=podinfo"
    harness.route(f"/api/v1/namespaces/{NS}/pods", lambda _: _list([pod("podinfo-b", restarts=4)]))
    query = K8sWorkloadStateQuery(
        cluster=CLUSTER,
        namespace=NS,
        kind=WorkloadKind.POD,
        label_selector="tier=web",
        range=WINDOW,
    )
    result = await harness.connector.execute(query, harness.context())
    request, _ = harness.server.log[0]
    assert request.args["labelSelector"] == "app=podinfo,tier=web"
    (state,) = result.records
    assert state.kind == "workload_state"
    assert state.restarts == 4
    assert state.node == "kind-control-plane"
    assert state.images == ("ghcr.io/stefanprodan/podinfo:6.7.1",)
    assert state.resources == {"podinfod.limits.memory": "64Mi", "podinfod.requests.cpu": "10m"}
    reasons = {(c.type, c.reason) for c in state.conditions}
    assert ("container/podinfod", "CrashLoopBackOff") in reasons
    assert ("container-last/podinfod", "OOMKilled") in reasons
    assert ENV_SECRET not in result.model_dump_json()
    assert "DB_PASSWORD" not in result.model_dump_json()


async def test_named_deployment_state_and_not_found_is_empty(harness: KubernetesHarness) -> None:
    path = f"/apis/apps/v1/namespaces/{NS}/deployments"
    harness.server.expect_request(f"{path}/podinfo").respond_with_json(deployment())
    harness.server.expect_request(f"{path}/missing").respond_with_response(
        _status(404, "not found")
    )
    query = K8sWorkloadStateQuery(
        cluster=CLUSTER, namespace=NS, kind=WorkloadKind.DEPLOYMENT, name="podinfo", range=WINDOW
    )
    result = await harness.connector.execute(query, harness.context())
    (state,) = result.records
    assert state.kind == "workload_state"
    assert (state.replicas_desired, state.replicas_ready) == (2, 1)
    assert ENV_SECRET not in result.model_dump_json()
    missing = query.model_copy(update={"name": "missing"})
    empty = await harness.connector.execute(missing, harness.context())
    assert empty.status is ResultStatus.EMPTY


async def test_rollout_history_from_owned_replicasets_in_window(
    harness: KubernetesHarness,
) -> None:
    harness.server.expect_request(
        f"/apis/apps/v1/namespaces/{NS}/deployments/podinfo"
    ).respond_with_json(deployment())
    sets = [
        replicaset(3, 0.5),
        replicaset(2, 4),
        replicaset(1, 30),  # before the window
        replicaset(9, 1, owner="other-uid"),  # another deployment's ReplicaSet
    ]
    harness.route(f"/apis/apps/v1/namespaces/{NS}/replicasets", lambda _: _list(sets))
    query = K8sRolloutHistoryQuery(
        cluster=CLUSTER, namespace=NS, deployment="podinfo", range=CHANGES
    )
    result = await harness.connector.execute(query, harness.context())
    rollouts = [r for r in result.records if r.kind == "rollout"]
    assert [(r.revision, r.change_cause) for r in rollouts] == [(3, "deploy 3"), (2, "deploy 2")]
    assert rollouts[0].images == ("podinfo:6.7.3",)
    request, _ = harness.server.log[1]
    assert request.args["labelSelector"] == "app=podinfo"


async def test_forbidden_operations_never_reach_the_api_server(
    harness: KubernetesHarness,
) -> None:
    api = await harness.k8s.api_client()
    core, apps = CoreV1Api(api), AppsV1Api(api)
    attempts = [
        lambda: core.read_namespaced_secret("db", NS),
        lambda: core.list_secret_for_all_namespaces(),
        lambda: core.delete_namespaced_pod("podinfo-a", NS),
        lambda: core.create_namespace({"metadata": {"name": "x"}}),
        lambda: core.list_namespaced_event(NS, watch=True),
        lambda: core.read_namespaced_pod_log("podinfo-a", NS),
        lambda: core.connect_get_namespaced_pod_exec("podinfo-a", NS, command=["sh"]),
        lambda: core.connect_get_namespaced_service_proxy("podinfo", NS),
        lambda: core.list_namespaced_config_map(NS),
        lambda: apps.patch_namespaced_deployment("podinfo", NS, {"spec": {"replicas": 0}}),
        lambda: apps.delete_collection_namespaced_replica_set(NS),
    ]
    for attempt in attempts:
        with pytest.raises(ReadOnlyViolation):
            await attempt()
    assert len(harness.server.log) == 0


@pytest.mark.parametrize(
    ("method", "url", "expected"),
    [
        ("GET", "/api/v1/namespaces/demo/pods", ("list", "pods")),
        ("GET", "/api/v1/namespaces/demo/pods/p1", ("get", "pods")),
        ("GET", "/api/v1/namespaces/demo/pods/p1/log", ("get", "pods/log")),
        ("POST", "/api/v1/namespaces/demo/pods/p1/exec", ("create", "pods/exec")),
        ("GET", "/api/v1/namespaces/demo/events?watch=true", ("watch", "events")),
        ("GET", "/api/v1/namespaces", ("list", "namespaces")),
        ("GET", "/api/v1/namespaces/demo", ("get", "namespaces")),
        ("GET", "/api/v1/nodes", ("list", "nodes")),
        ("GET", "/apis/apps/v1/namespaces/demo/deployments/web", ("get", "deployments")),
        (
            "DELETE",
            "/apis/apps/v1/namespaces/demo/replicasets",
            ("deletecollection", "replicasets"),
        ),
        ("PATCH", "/apis/apps/v1/namespaces/demo/deployments/web", ("patch", "deployments")),
        ("GET", "/api/v1/namespaces/demo/secrets", ("list", "secrets")),
        ("GET", "/version", ("get", "unknown")),
        ("GET", "/api/v1/namespaces/demo/pods/%2e%2e", ("get", "unknown")),
    ],
)
def test_classify_request(method: str, url: str, expected: tuple[str, str]) -> None:
    assert classify_request(method, url) == expected


async def test_cluster_not_served_by_this_connection_is_scope_violation(
    harness: KubernetesHarness,
) -> None:
    ctx = harness.context().model_copy(
        update={
            "scope": ServiceScope(
                service_key="podinfo",
                kubernetes=(
                    KubernetesScope(data_source=CONNECTION, cluster="other", namespaces=(NS,)),
                ),
            )
        }
    )
    query = K8sEventsQuery(cluster="other", namespace=NS, range=WINDOW)
    with pytest.raises(ScopeViolation):
        await harness.connector.execute(query, ctx)
    assert len(harness.server.log) == 0


@pytest.mark.parametrize("involved", ["Pod/../secrets", "Pod/a b", "x/y/z", "Pod/UPPER"])
async def test_malformed_involved_object_is_query_invalid(
    harness: KubernetesHarness, involved: str
) -> None:
    query = K8sEventsQuery(cluster=CLUSTER, namespace=NS, involved_object=involved, range=WINDOW)
    with pytest.raises(QueryInvalid):
        await harness.connector.execute(query, harness.context())
    assert len(harness.server.log) == 0


async def test_health_check(harness: KubernetesHarness) -> None:
    harness.route("/api/v1/namespaces", lambda _: _list([{"metadata": {"name": NS}}]))
    ok = await harness.connector.health_check(
        ConnectionRef(name=CONNECTION, connector_type="kubernetes")
    )
    assert ok.healthy
    harness.server.clear()
    harness.route("/api/v1/namespaces", lambda _: _status(403, "forbidden"))
    namespaced = await harness.connector.health_check(
        ConnectionRef(name=CONNECTION, connector_type="kubernetes")
    )
    assert namespaced.healthy
    assert "forbidden" in namespaced.detail


# --- scope label selector on GET-by-name, events and rollouts (C6) -------------------------------


def labelled(item: dict[str, Any], labels: dict[str, str] | None) -> dict[str, Any]:
    item["metadata"]["labels"] = labels or {}
    return item


async def test_named_workload_outside_scope_selector_is_not_found(
    harness: KubernetesHarness,
) -> None:
    harness.label_selector = "app=podinfo"
    path = f"/api/v1/namespaces/{NS}/pods"
    harness.server.expect_request(f"{path}/podinfo-a").respond_with_json(pod("podinfo-a"))
    other = labelled(pod("other-a"), {"app": "payments"})
    harness.server.expect_request(f"{path}/other-a").respond_with_json(other)
    query = K8sWorkloadStateQuery(
        cluster=CLUSTER, namespace=NS, kind=WorkloadKind.POD, name="podinfo-a", range=WINDOW
    )
    inside = await harness.connector.execute(query, harness.context())
    assert [r.name for r in inside.records if r.kind == "workload_state"] == ["podinfo-a"]
    outside = await harness.connector.execute(
        query.model_copy(update={"name": "other-a"}), harness.context()
    )
    assert outside.status is ResultStatus.EMPTY
    assert outside.records == ()


async def test_named_deployment_without_scope_labels_is_not_found(
    harness: KubernetesHarness,
) -> None:
    harness.label_selector = "app=podinfo"
    harness.server.expect_request(
        f"/apis/apps/v1/namespaces/{NS}/deployments/podinfo"
    ).respond_with_json(deployment())  # no metadata.labels
    query = K8sWorkloadStateQuery(
        cluster=CLUSTER, namespace=NS, kind=WorkloadKind.DEPLOYMENT, name="podinfo", range=WINDOW
    )
    result = await harness.connector.execute(query, harness.context())
    assert result.status is ResultStatus.EMPTY


async def test_events_limited_to_objects_matching_scope_selector(
    harness: KubernetesHarness,
) -> None:
    harness.label_selector = "app=podinfo"
    events = [
        event(0),  # Pod/podinfo-0 (matches)
        event(1),  # Pod/podinfo-1 (labels do not match)
        {**event(2), "involvedObject": {"kind": "Node", "name": "kind-control-plane"}},
        {**event(3), "involvedObject": {"kind": "Service", "name": "podinfo", "namespace": NS}},
    ]
    harness.route(EVENTS_PATH, lambda _: _list(events))
    harness.route(f"/api/v1/namespaces/{NS}/pods", lambda _: _list([pod("podinfo-0")]))
    query = K8sEventsQuery(cluster=CLUSTER, namespace=NS, range=WINDOW)
    result = await harness.connector.execute(query, harness.context())
    assert [r.involved_object for r in result.records if r.kind == "k8s_event"] == ["Pod/podinfo-0"]
    pods_request = next(r for r, _ in harness.server.log if r.path.endswith("/pods"))
    assert pods_request.args["labelSelector"] == "app=podinfo"


async def test_events_without_scope_selector_are_not_resolved(harness: KubernetesHarness) -> None:
    harness.route(EVENTS_PATH, lambda _: _list([event(0), event(1)]))
    query = K8sEventsQuery(cluster=CLUSTER, namespace=NS, range=WINDOW)
    result = await harness.connector.execute(query, harness.context())
    assert len(result.records) == 2
    assert len(harness.server.log) == 1


async def test_rollout_history_of_deployment_outside_scope_selector_is_empty(
    harness: KubernetesHarness,
) -> None:
    harness.label_selector = "app=podinfo"
    harness.server.expect_request(
        f"/apis/apps/v1/namespaces/{NS}/deployments/podinfo"
    ).respond_with_json(labelled(deployment(), {"app": "payments"}))
    query = K8sRolloutHistoryQuery(
        cluster=CLUSTER, namespace=NS, deployment="podinfo", range=CHANGES
    )
    result = await harness.connector.execute(query, harness.context())
    assert result.status is ResultStatus.EMPTY
    assert len(harness.server.log) == 1  # the ReplicaSets were never listed


async def test_rollout_history_of_deployment_matching_scope_selector(
    harness: KubernetesHarness,
) -> None:
    harness.label_selector = "app in (podinfo, web),!canary"
    harness.server.expect_request(
        f"/apis/apps/v1/namespaces/{NS}/deployments/podinfo"
    ).respond_with_json(labelled(deployment(), {"app": "podinfo"}))
    harness.route(
        f"/apis/apps/v1/namespaces/{NS}/replicasets", lambda _: _list([replicaset(3, 0.5)])
    )
    query = K8sRolloutHistoryQuery(
        cluster=CLUSTER, namespace=NS, deployment="podinfo", range=CHANGES
    )
    result = await harness.connector.execute(query, harness.context())
    assert [r.revision for r in result.records if r.kind == "rollout"] == [3]


@pytest.mark.parametrize(
    ("selector", "labels", "expected"),
    [
        ("app=podinfo", {"app": "podinfo"}, True),
        ("app==podinfo", {"app": "podinfo"}, True),
        ("app=podinfo", {"app": "web"}, False),
        ("app=podinfo", {}, False),
        ("app!=web", {}, True),
        ("app!=web", {"app": "web"}, False),
        ("app in (a, b)", {"app": "b"}, True),
        ("app in (a,b)", {"app": "c"}, False),
        ("app notin (a,b)", {"app": "c"}, True),
        ("app notin (a,b)", {}, True),
        ("tier", {"tier": "x"}, True),
        ("tier", {}, False),
        ("!tier", {}, True),
        ("!tier", {"tier": "x"}, False),
        ("app=podinfo,tier in (web)", {"app": "podinfo", "tier": "web"}, True),
        ("app=podinfo,tier in (web)", {"app": "podinfo", "tier": "db"}, False),
        ("app.kubernetes.io/name=podinfo", {"app.kubernetes.io/name": "podinfo"}, True),
    ],
)
def test_label_selector_matching(selector: str, labels: dict[str, str], *, expected: bool) -> None:
    assert matches_label_selector(selector, labels) is expected


@pytest.mark.parametrize("selector", ["app in a,b", "app=(x)", "=x", "app in ()", "a b"])
def test_malformed_label_selector_is_query_invalid(selector: str) -> None:
    with pytest.raises(QueryInvalid):
        matches_label_selector(selector, {})
