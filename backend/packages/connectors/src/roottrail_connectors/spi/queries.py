"""The closed ``ConnectorQuery`` union: one frozen model per capability (connector-spi.md)."""

from datetime import datetime, timedelta
from enum import StrEnum
from typing import Annotated, Literal, Self

from pydantic import Field, TypeAdapter, model_validator

from roottrail_connectors.spi.models import FrozenModel, TimeRange

__all__ = [
    "CONNECTOR_QUERY_ADAPTER",
    "Capability",
    "ConnectorQuery",
    "GitRecentChangesQuery",
    "K8sEventsQuery",
    "K8sRolloutHistoryQuery",
    "K8sWorkloadStateQuery",
    "LogsSearch",
    "MetricsInstantQuery",
    "MetricsRangeQuery",
    "WorkloadKind",
]

_NAME = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
_K8S_NAME = r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$"


class Capability(StrEnum):
    METRICS_RANGE_QUERY = "METRICS_RANGE_QUERY"
    METRICS_INSTANT_QUERY = "METRICS_INSTANT_QUERY"
    LOGS_SEARCH = "LOGS_SEARCH"
    K8S_EVENTS = "K8S_EVENTS"
    K8S_WORKLOAD_STATE = "K8S_WORKLOAD_STATE"
    K8S_ROLLOUT_HISTORY = "K8S_ROLLOUT_HISTORY"
    GIT_RECENT_CHANGES = "GIT_RECENT_CHANGES"


class WorkloadKind(StrEnum):
    POD = "Pod"
    DEPLOYMENT = "Deployment"
    REPLICASET = "ReplicaSet"
    STATEFULSET = "StatefulSet"
    DAEMONSET = "DaemonSet"
    NODE = "Node"


class MetricsRangeQuery(FrozenModel):
    capability: Literal[Capability.METRICS_RANGE_QUERY] = Capability.METRICS_RANGE_QUERY
    data_source: Annotated[str, Field(pattern=_NAME)]
    promql: Annotated[str, Field(min_length=1, max_length=4000)]
    range: TimeRange
    step: timedelta | None = None

    @model_validator(mode="after")
    def _positive_step(self) -> Self:
        if self.step is not None and self.step <= timedelta(0):
            msg = "step must be positive"
            raise ValueError(msg)
        return self


class MetricsInstantQuery(FrozenModel):
    """Instant query evaluated at ``range.end`` (``range.start`` bounds the look-back check)."""

    capability: Literal[Capability.METRICS_INSTANT_QUERY] = Capability.METRICS_INSTANT_QUERY
    data_source: Annotated[str, Field(pattern=_NAME)]
    promql: Annotated[str, Field(min_length=1, max_length=4000)]
    range: TimeRange

    @property
    def time(self) -> datetime:
        return self.range.end


class LogsSearch(FrozenModel):
    capability: Literal[Capability.LOGS_SEARCH] = Capability.LOGS_SEARCH
    data_source: Annotated[str, Field(pattern=_NAME)]
    index_pattern: Annotated[str, Field(min_length=1, max_length=255)]
    query: Annotated[str, Field(max_length=4000)]
    range: TimeRange
    size: Annotated[int, Field(ge=1, le=500)] = 100
    fields: tuple[Annotated[str, Field(min_length=1, max_length=255)], ...] = ()


class K8sEventsQuery(FrozenModel):
    capability: Literal[Capability.K8S_EVENTS] = Capability.K8S_EVENTS
    cluster: Annotated[str, Field(pattern=_NAME)]
    namespace: Annotated[str, Field(pattern=_K8S_NAME)]
    involved_object: Annotated[str, Field(max_length=253)] | None = None
    range: TimeRange


class K8sWorkloadStateQuery(FrozenModel):
    capability: Literal[Capability.K8S_WORKLOAD_STATE] = Capability.K8S_WORKLOAD_STATE
    cluster: Annotated[str, Field(pattern=_NAME)]
    namespace: Annotated[str, Field(pattern=_K8S_NAME)]
    kind: WorkloadKind
    name: Annotated[str, Field(pattern=_K8S_NAME)] | None = None
    label_selector: Annotated[str, Field(max_length=1000)] | None = None
    range: TimeRange


class K8sRolloutHistoryQuery(FrozenModel):
    capability: Literal[Capability.K8S_ROLLOUT_HISTORY] = Capability.K8S_ROLLOUT_HISTORY
    cluster: Annotated[str, Field(pattern=_NAME)]
    namespace: Annotated[str, Field(pattern=_K8S_NAME)]
    deployment: Annotated[str, Field(pattern=_K8S_NAME)]
    range: TimeRange

    @property
    def since(self) -> datetime:
        return self.range.start


class GitRecentChangesQuery(FrozenModel):
    capability: Literal[Capability.GIT_RECENT_CHANGES] = Capability.GIT_RECENT_CHANGES
    repo: Annotated[str, Field(min_length=1, max_length=512)]
    branch: Annotated[str, Field(min_length=1, max_length=255)] | None = None
    paths: tuple[Annotated[str, Field(min_length=1, max_length=1024)], ...] = ()
    range: TimeRange


ConnectorQuery = Annotated[
    MetricsRangeQuery
    | MetricsInstantQuery
    | LogsSearch
    | K8sEventsQuery
    | K8sWorkloadStateQuery
    | K8sRolloutHistoryQuery
    | GitRecentChangesQuery,
    Field(discriminator="capability"),
]
"""Closed union discriminated by ``capability``; each member has ``capability`` and ``range``."""

CONNECTOR_QUERY_ADAPTER: TypeAdapter[ConnectorQuery] = TypeAdapter(ConnectorQuery)
"""Validates/serialises a ``ConnectorQuery`` from JSON (plans, MCP arguments, fixtures)."""
