"""Kubernetes connector (events, workload state, rollout history), read-only.

The ``kubernetes`` client library is imported only in this sub-package (import-linter contract
``r21-2-vendor-kubernetes``). ``roottrail_app.wiring`` builds ``KubernetesConnector`` with
``roottrail_safety.policy.KubernetesCallGuard``.
"""

from roottrail_connectors.kubernetes.guarded_client import GuardedApiClient, classify_request
from roottrail_connectors.kubernetes.kubernetes_connector import (
    K8S_RECORD_BYTE_CAP,
    MAX_LIST_ITEMS,
    KubernetesConnection,
    KubernetesConnector,
    matches_label_selector,
)

__all__ = [
    "K8S_RECORD_BYTE_CAP",
    "MAX_LIST_ITEMS",
    "GuardedApiClient",
    "KubernetesConnection",
    "KubernetesConnector",
    "classify_request",
    "matches_label_selector",
]
