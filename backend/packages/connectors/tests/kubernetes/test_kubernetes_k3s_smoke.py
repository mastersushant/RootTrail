"""``KubernetesConnector`` against a real API server: k3s Testcontainer (T061, needs Docker).

An admin client (test setup only) creates a deployment and rolls it out twice; the connector, with
the production ``KubernetesCallGuard`` and a kubeconfig file, then reads events, workload state and
rollout history, and a secret read is refused before it reaches the cluster.
"""

import asyncio
import time
import uuid
from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
import yaml
from kubernetes import client as k8s_client
from kubernetes import config as k8s_config
from kubernetes.aio.client import CoreV1Api
from testcontainers.community.k3s import K3SContainer
from testcontainers.core.wait_strategies import LogMessageWaitStrategy

from roottrail_app.testing.images import TestImages
from roottrail_connectors.kubernetes import KubernetesConnection, KubernetesConnector
from roottrail_connectors.spi import (
    ConnectionRef,
    ExecutionContext,
    K8sEventsQuery,
    K8sRolloutHistoryQuery,
    K8sWorkloadStateQuery,
    KubernetesScope,
    ReadOnlyViolation,
    ServiceScope,
    TimeRange,
    WorkloadKind,
)
from roottrail_safety.policy import KubernetesCallGuard

pytestmark = pytest.mark.integration

CONNECTION = "k8s-k3s"
CLUSTER = "k3s-smoke"
NS = "demo"


def _deployment(image: str, cause: str) -> dict[str, Any]:
    return {
        "apiVersion": "apps/v1",
        "kind": "Deployment",
        "metadata": {
            "name": "podinfo",
            "namespace": NS,
            "annotations": {"kubernetes.io/change-cause": cause},
        },
        "spec": {
            "replicas": 1,
            "selector": {"matchLabels": {"app": "podinfo"}},
            "template": {
                "metadata": {"labels": {"app": "podinfo"}},
                "spec": {
                    "containers": [
                        {
                            "name": "podinfod",
                            "image": image,
                            "env": [{"name": "DB_PASSWORD", "value": "never-leaves-the-cluster"}],
                        }
                    ]
                },
            },
        },
    }


class _K3s(K3SContainer):
    """K3SContainer with a structured wait strategy (the library's string form is deprecated)."""

    def _connect(self) -> None:
        LogMessageWaitStrategy("Node controller sync successful").with_startup_timeout(
            180
        ).wait_until_ready(self)


@pytest.fixture(scope="module")
def k3s_kubeconfig(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    with _K3s(TestImages.K3S) as k3s:
        text = k3s.config_yaml()
        path = tmp_path_factory.mktemp("k3s") / "kubeconfig.yaml"
        path.write_text(text, encoding="utf-8")
        admin = k8s_config.new_client_from_config_dict(yaml.safe_load(text))
        core = k8s_client.CoreV1Api(admin)
        apps = k8s_client.AppsV1Api(admin)
        core.create_namespace({"metadata": {"name": NS}})
        deadline = time.monotonic() + 60
        while True:  # the default ServiceAccount appears shortly after the namespace
            try:
                apps.create_namespaced_deployment(NS, _deployment("busybox:1.36", "deploy v1"))
                break
            except k8s_client.ApiException:
                if time.monotonic() > deadline:
                    raise
                time.sleep(1)
        _wait_for_revision(apps, 1)
        time.sleep(1.5)  # distinct creation timestamps for the two ReplicaSets
        apps.patch_namespaced_deployment(
            "podinfo", NS, _deployment("busybox:1.37", "deploy v2 (bad)")
        )
        _wait_for_revision(apps, 2)
        admin.close()
        yield path


def _wait_for_revision(apps: Any, revision: int) -> None:
    deadline = time.monotonic() + 60
    while time.monotonic() < deadline:
        sets = apps.list_namespaced_replica_set(NS).items
        revisions = {
            (rs.metadata.annotations or {}).get("deployment.kubernetes.io/revision") for rs in sets
        }
        if str(revision) in revisions:
            return
        time.sleep(1)
    pytest.fail(f"revision {revision} never appeared")


def _context() -> ExecutionContext:
    return ExecutionContext(
        investigation_id=uuid.uuid4(),
        scope=ServiceScope(
            service_key="podinfo",
            kubernetes=(
                KubernetesScope(data_source=CONNECTION, cluster=CLUSTER, namespaces=(NS,)),
            ),
        ),
        connection=ConnectionRef(name=CONNECTION, connector_type="kubernetes"),
        timeout=timedelta(seconds=30),
        max_results=100,
    )


async def test_reads_events_state_and_rollouts_from_k3s(k3s_kubeconfig: Path) -> None:
    connector = KubernetesConnector(
        KubernetesConnection(
            ref=ConnectionRef(name=CONNECTION, connector_type="kubernetes"),
            cluster=CLUSTER,
            kubeconfig=k3s_kubeconfig,
        ),
        KubernetesCallGuard(),
    )
    now = datetime.now(UTC)
    window = TimeRange(start=now - timedelta(minutes=30), end=now)
    try:
        health = await connector.health_check(
            ConnectionRef(name=CONNECTION, connector_type="kubernetes")
        )
        assert health.healthy, health.detail

        state = await connector.execute(
            K8sWorkloadStateQuery(
                cluster=CLUSTER,
                namespace=NS,
                kind=WorkloadKind.DEPLOYMENT,
                name="podinfo",
                range=window,
            ),
            _context(),
        )
        (deployment,) = state.records
        assert deployment.kind == "workload_state"
        assert deployment.images == ("busybox:1.37",)
        assert "never-leaves-the-cluster" not in state.model_dump_json()

        rollouts = await connector.execute(
            K8sRolloutHistoryQuery(
                cluster=CLUSTER, namespace=NS, deployment="podinfo", range=window
            ),
            _context(),
        )
        revisions = [(r.revision, r.change_cause) for r in rollouts.records if r.kind == "rollout"]
        assert revisions == [(2, "deploy v2 (bad)"), (1, "deploy v1")]

        events_query = K8sEventsQuery(
            cluster=CLUSTER, namespace=NS, involved_object="Deployment/podinfo", range=window
        )
        deadline = time.monotonic() + 30
        events = await connector.execute(events_query, _context())
        while not events.records and time.monotonic() < deadline:
            await asyncio.sleep(1)
            events = await connector.execute(events_query, _context())
        reasons = {r.reason for r in events.records if r.kind == "k8s_event"}
        assert "ScalingReplicaSet" in reasons

        api = await connector.api_client()
        with pytest.raises(ReadOnlyViolation):
            await CoreV1Api(api).list_namespaced_secret(NS)
    finally:
        await connector.aclose()
