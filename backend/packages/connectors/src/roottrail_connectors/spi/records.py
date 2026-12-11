"""Typed result records (``ConnectorResult.records``), discriminated by ``kind``.

Every record carries ``truncated``: set when a per-record byte cap cut its content (C8).
"""

from typing import Annotated, Literal

from pydantic import Field

from roottrail_connectors.spi.models import FrozenModel, UtcDatetime

__all__ = [
    "Commit",
    "K8sEvent",
    "LogLine",
    "ResultRecord",
    "Rollout",
    "SamplePoint",
    "Series",
    "WorkloadCondition",
    "WorkloadState",
]


class SamplePoint(FrozenModel):
    timestamp: UtcDatetime
    value: Annotated[float, Field(allow_inf_nan=False)]
    """Finite only: evidence is hashed and persisted as strict JSON (connectors drop NaN/Inf)."""


class Series(FrozenModel):
    kind: Literal["series"] = "series"
    labels: dict[str, str]
    points: tuple[SamplePoint, ...]
    truncated: bool = False


class LogLine(FrozenModel):
    kind: Literal["log_line"] = "log_line"
    timestamp: UtcDatetime
    message: str
    index: str
    document_id: str | None = None
    fields: dict[str, str] = Field(default_factory=dict[str, str])
    truncated: bool = False


class K8sEvent(FrozenModel):
    kind: Literal["k8s_event"] = "k8s_event"
    namespace: str
    type: str
    reason: str
    message: str
    involved_object: str
    count: int = 1
    first_timestamp: UtcDatetime | None = None
    last_timestamp: UtcDatetime | None = None
    truncated: bool = False


class WorkloadCondition(FrozenModel):
    type: str
    status: str
    reason: str | None = None
    message: str | None = None


class WorkloadState(FrozenModel):
    kind: Literal["workload_state"] = "workload_state"
    workload_kind: str
    namespace: str
    name: str
    replicas_desired: int | None = None
    replicas_ready: int | None = None
    restarts: int = 0
    images: tuple[str, ...] = ()
    node: str | None = None
    conditions: tuple[WorkloadCondition, ...] = ()
    resources: dict[str, str] = Field(default_factory=dict[str, str])
    truncated: bool = False


class Rollout(FrozenModel):
    kind: Literal["rollout"] = "rollout"
    namespace: str
    deployment: str
    revision: int
    images: tuple[str, ...] = ()
    change_cause: str | None = None
    created_at: UtcDatetime
    truncated: bool = False


class Commit(FrozenModel):
    kind: Literal["commit"] = "commit"
    sha: Annotated[str, Field(pattern=r"^[0-9a-f]{7,64}$")]
    author: str
    committed_at: UtcDatetime
    title: str
    files_changed: int = 0
    insertions: int = 0
    deletions: int = 0
    link: str | None = None
    truncated: bool = False


ResultRecord = Annotated[
    Series | LogLine | K8sEvent | WorkloadState | Rollout | Commit,
    Field(discriminator="kind"),
]
