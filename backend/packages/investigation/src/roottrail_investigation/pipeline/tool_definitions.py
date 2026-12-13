"""The seven read-only investigation tools (contracts/mcp-tools.md): the single source of truth.

The same ``ToolDefinition``s are (a) the allowed ``tool`` values of a ``QueryPlan`` executed by the
pipeline's ``QueryPlanExecutor`` and (b) the tools ``roottrail_app.mcp`` publishes (each tool's MCP
input schema is ``input_model.model_json_schema(by_alias=True)``). A definition knows how to turn
validated arguments into the connector SPI's ``ConnectorQuery``, which configured connection of
the service scope serves them, and how to shape a ``ConnectorResult`` as the tool's output.

There are no write tools.
"""

import re
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import Annotated, Any, Final, Literal

from pydantic import AwareDatetime, BaseModel, BeforeValidator, ConfigDict, Field, ValidationError
from pydantic.alias_generators import to_camel

from roottrail_connectors.spi import (
    Capability,
    Commit,
    ConnectorQuery,
    ConnectorResult,
    GitRecentChangesQuery,
    K8sEvent,
    K8sEventsQuery,
    K8sRolloutHistoryQuery,
    K8sWorkloadStateQuery,
    LogLine,
    LogsSearch,
    MetricsInstantQuery,
    MetricsRangeQuery,
    Rollout,
    Series,
    ServiceScope,
    TimeRange,
    WorkloadKind,
    WorkloadState,
)
from roottrail_domain.model import SourceKind
from roottrail_investigation.pipeline.log_signatures import cluster_log_lines

__all__ = [
    "TOOLS",
    "GitRecentChangesInput",
    "K8sEventsInput",
    "K8sOutput",
    "K8sRolloutHistoryInput",
    "K8sWorkloadStateInput",
    "LogSignatureOut",
    "LogsOutput",
    "LogsSearchInput",
    "MetricsInstantInput",
    "MetricsOutput",
    "MetricsRangeInput",
    "ToolArgumentsInvalid",
    "ToolDefinition",
    "ToolInput",
    "ToolOutput",
    "ToolWindow",
    "tool_definition",
]

_NAME = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
_K8S_NAME = r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$"


class ToolArgumentsInvalid(ValueError):  # noqa: N818 - maps to the MCP error INVALID_ARGUMENTS
    """The arguments do not validate against the tool's input model (``INVALID_ARGUMENTS``)."""

    def __init__(self, tool: str, errors: str) -> None:
        super().__init__(f"{tool}: invalid arguments: {errors}")
        self.tool = tool
        self.errors = errors


def _one_or_many(value: object) -> object:
    """A lone string where a list of strings is expected becomes a one-element list, and ``null``
    the empty list (the field's default).

    Models often send ``"paths": "src/app.py"`` (T098); the meaning is unambiguous, and the
    coercion lives in the input model, so the plan executor and the MCP tools (one definition)
    accept the same. Anything else is validated as the declared list.
    """
    if value is None:
        return []
    return [value] if isinstance(value, str) else value


_PROM_DURATION = re.compile(r"(?:\d+(?:ms|[smhdw]))+")
_PROM_UNIT = re.compile(r"(\d+)(ms|[smhdw])")
_UNIT_KW = {
    "ms": "milliseconds",
    "s": "seconds",
    "m": "minutes",
    "h": "hours",
    "d": "days",
    "w": "weeks",
}


def _prometheus_duration(value: object) -> object:
    """A PromQL duration string (``"300s"``, ``"5m"``, ``"1h30m"``) becomes a ``timedelta``.

    Models write the range-query step as PromQL does (T163: qwen3:8b sent ``"300s"``, and every
    metrics range query of the run was refused). The meaning is unambiguous; anything else
    (seconds as a number, ISO-8601) is validated as the declared ``timedelta``.
    """
    if isinstance(value, str) and _PROM_DURATION.fullmatch(value):
        total = timedelta(0)
        for amount, unit in _PROM_UNIT.findall(value):
            total += timedelta(**{_UNIT_KW[unit]: int(amount)})
        return total
    return value


_TIMESTAMP = "ISO-8601 timestamp with a time zone, e.g. 2026-12-10T12:00:00Z."
_Timestamp = Annotated[AwareDatetime, Field(description=_TIMESTAMP)]
_DataSource = Annotated[
    str, Field(pattern=_NAME, description="A data source name listed in the service scope.")
]


class ToolInput(BaseModel):
    """Closed, frozen, camelCase input (contracts/mcp-tools.md)."""

    model_config = ConfigDict(
        extra="forbid", frozen=True, alias_generator=to_camel, populate_by_name=True
    )


class MetricsRangeInput(ToolInput):
    data_source: _DataSource
    promql: Annotated[str, Field(min_length=1, max_length=4000)]
    start: _Timestamp
    end: _Timestamp
    step: (
        Annotated[
            timedelta,
            BeforeValidator(_prometheus_duration),
            Field(
                gt=timedelta(0),
                description=(
                    "Optional resolution: seconds (number), a PromQL duration (30s, 5m) or an"
                    " ISO-8601 duration (PT30S)."
                ),
            ),
        ]
        | None
    ) = None


class MetricsInstantInput(ToolInput):
    data_source: _DataSource
    promql: Annotated[str, Field(min_length=1, max_length=4000)]
    time: _Timestamp


class LogsSearchInput(ToolInput):
    data_source: _DataSource
    index_pattern: Annotated[str, Field(min_length=1, max_length=255)]
    query: Annotated[str, Field(max_length=4000, description="Lucene query string; '' for all.")]
    start: _Timestamp
    end: _Timestamp
    size: Annotated[int, Field(ge=1, le=500, description="Number of lines, 1..500.")] = 100
    fields: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=255)]],
        BeforeValidator(_one_or_many),
        Field(
            max_length=50,
            description='Optional JSON array of field names to return, e.g. ["level", "msg"].',
        ),
    ] = Field(default_factory=list[str])


class K8sEventsInput(ToolInput):
    cluster: Annotated[str, Field(pattern=_NAME)]
    namespace: Annotated[str, Field(pattern=_K8S_NAME)]
    involved_object: (
        Annotated[str, Field(max_length=253, description="Optional object name, e.g. a pod.")]
        | None
    ) = None
    start: _Timestamp
    end: _Timestamp


class K8sWorkloadStateInput(ToolInput):
    cluster: Annotated[str, Field(pattern=_NAME)]
    namespace: Annotated[str, Field(pattern=_K8S_NAME)]
    kind: WorkloadKind
    name: Annotated[str, Field(pattern=_K8S_NAME)] | None = None
    label_selector: Annotated[str, Field(max_length=1000)] | None = None


class K8sRolloutHistoryInput(ToolInput):
    cluster: Annotated[str, Field(pattern=_NAME)]
    namespace: Annotated[str, Field(pattern=_K8S_NAME)]
    deployment: Annotated[str, Field(pattern=_K8S_NAME)]
    since: _Timestamp


class GitRecentChangesInput(ToolInput):
    repo: Annotated[
        str, Field(min_length=1, max_length=512, description="A repository listed in the scope.")
    ]
    branch: Annotated[str, Field(min_length=1, max_length=255)] | None = None
    paths: Annotated[
        list[Annotated[str, Field(min_length=1, max_length=1024)]],
        BeforeValidator(_one_or_many),
        Field(
            max_length=20,
            description='Optional JSON array of path prefixes, e.g. ["deploy/"]; omit for all.',
        ),
    ] = Field(default_factory=list[str])
    since: _Timestamp
    until: _Timestamp


# -- outputs ---------------------------------------------------------------------------------


class ToolOutput(ToolInput):
    """What a tool call returns (redacted and capped by the decorated connector)."""

    status: Literal["OK", "EMPTY", "PARTIAL"]
    executed_query: str
    source_link: str
    truncated: bool
    more_pages: bool


class MetricsOutput(ToolOutput):
    series: list[Series]


class LogSignatureOut(ToolInput):
    signature: str
    count: int
    first_seen: datetime
    last_seen: datetime
    example: str


class LogsOutput(ToolOutput):
    lines: list[LogLine]
    signatures: list[LogSignatureOut]


class K8sOutput(ToolOutput):
    events: list[K8sEvent] = Field(default_factory=list[K8sEvent])
    workloads: list[WorkloadState] = Field(default_factory=list[WorkloadState])
    rollouts: list[Rollout] = Field(default_factory=list[Rollout])


class GitOutput(ToolOutput):
    commits: list[Commit]


def _base(result: ConnectorResult) -> dict[str, Any]:
    return {
        "status": result.status.value,
        "executed_query": result.executed_query,
        "source_link": str(result.source_link),
        "truncated": any(r.truncated for r in result.records),
        "more_pages": result.next_page_token is not None,
    }


def _metrics_output(result: ConnectorResult) -> ToolOutput:
    return MetricsOutput(
        **_base(result), series=[r for r in result.records if isinstance(r, Series)]
    )


def _logs_output(result: ConnectorResult) -> ToolOutput:
    lines = [r for r in result.records if isinstance(r, LogLine)]
    signatures = [
        LogSignatureOut(
            signature=s.signature,
            count=s.count,
            first_seen=s.first_seen,
            last_seen=s.last_seen,
            example=s.example,
        )
        for s in cluster_log_lines(lines)
    ]
    return LogsOutput(**_base(result), lines=lines, signatures=signatures)


def _k8s_output(result: ConnectorResult) -> ToolOutput:
    return K8sOutput(
        **_base(result),
        events=[r for r in result.records if isinstance(r, K8sEvent)],
        workloads=[r for r in result.records if isinstance(r, WorkloadState)],
        rollouts=[r for r in result.records if isinstance(r, Rollout)],
    )


def _git_output(result: ConnectorResult) -> ToolOutput:
    return GitOutput(**_base(result), commits=[r for r in result.records if isinstance(r, Commit)])


# -- definitions -----------------------------------------------------------------------------


@dataclass(frozen=True, slots=True)
class ToolWindow:
    """Time context for building a query: ``now`` and the telemetry window used when a tool has
    no time arguments (``k8s.workload_state``) or as the end of open ranges."""

    now: datetime
    telemetry: TimeRange


def _normalise_repo(repo: str) -> str:
    return repo.strip().removesuffix("/").removesuffix(".git").lower()


def _metrics_connection(args: ToolInput, scope: ServiceScope) -> str | None:
    assert isinstance(args, MetricsRangeInput | MetricsInstantInput)  # noqa: S101
    return next((m.data_source for m in scope.metrics if m.data_source == args.data_source), None)


def _logs_connection(args: ToolInput, scope: ServiceScope) -> str | None:
    assert isinstance(args, LogsSearchInput)  # noqa: S101
    return next((e.data_source for e in scope.logs if e.data_source == args.data_source), None)


def _k8s_connection(args: ToolInput, scope: ServiceScope) -> str | None:
    assert isinstance(args, K8sEventsInput | K8sWorkloadStateInput | K8sRolloutHistoryInput)  # noqa: S101
    return next((k.data_source for k in scope.kubernetes if k.cluster == args.cluster), None)


def _git_connection(args: ToolInput, scope: ServiceScope) -> str | None:
    assert isinstance(args, GitRecentChangesInput)  # noqa: S101
    wanted = _normalise_repo(args.repo)
    return next((g.data_source for g in scope.git if _normalise_repo(g.repo) == wanted), None)


def _range(start: datetime, end: datetime) -> TimeRange:
    return TimeRange(start=start, end=end)


def _metrics_range_query(args: ToolInput, window: ToolWindow) -> ConnectorQuery:
    assert isinstance(args, MetricsRangeInput)  # noqa: S101
    return MetricsRangeQuery(
        data_source=args.data_source,
        promql=args.promql,
        range=_range(args.start, args.end),
        step=args.step,
    )


def _metrics_instant_query(args: ToolInput, window: ToolWindow) -> ConnectorQuery:
    assert isinstance(args, MetricsInstantInput)  # noqa: S101
    # The SPI evaluates an instant query at range.end; range.start bounds the look-back check.
    return MetricsInstantQuery(
        data_source=args.data_source, promql=args.promql, range=_range(args.time, args.time)
    )


def _logs_query(args: ToolInput, window: ToolWindow) -> ConnectorQuery:
    assert isinstance(args, LogsSearchInput)  # noqa: S101
    return LogsSearch(
        data_source=args.data_source,
        index_pattern=args.index_pattern,
        query=args.query,
        range=_range(args.start, args.end),
        size=args.size,
        fields=tuple(args.fields),
    )


def _k8s_events_query(args: ToolInput, window: ToolWindow) -> ConnectorQuery:
    assert isinstance(args, K8sEventsInput)  # noqa: S101
    return K8sEventsQuery(
        cluster=args.cluster,
        namespace=args.namespace,
        involved_object=args.involved_object,
        range=_range(args.start, args.end),
    )


def _k8s_workload_query(args: ToolInput, window: ToolWindow) -> ConnectorQuery:
    assert isinstance(args, K8sWorkloadStateInput)  # noqa: S101
    return K8sWorkloadStateQuery(
        cluster=args.cluster,
        namespace=args.namespace,
        kind=args.kind,
        name=args.name,
        label_selector=args.label_selector,
        range=window.telemetry,
    )


def _k8s_rollout_query(args: ToolInput, window: ToolWindow) -> ConnectorQuery:
    assert isinstance(args, K8sRolloutHistoryInput)  # noqa: S101
    return K8sRolloutHistoryQuery(
        cluster=args.cluster,
        namespace=args.namespace,
        deployment=args.deployment,
        range=_range(args.since, max(args.since, window.now)),
    )


def _git_query(args: ToolInput, window: ToolWindow) -> ConnectorQuery:
    assert isinstance(args, GitRecentChangesInput)  # noqa: S101
    return GitRecentChangesQuery(
        repo=args.repo,
        branch=args.branch,
        paths=tuple(args.paths),
        range=_range(args.since, args.until),
    )


@dataclass(frozen=True, slots=True)
class ToolDefinition:
    """One read-only tool: name, Pydantic input and output models, SPI mapping."""

    name: str
    description: str
    capability: Capability
    source_kind: SourceKind
    input_model: type[ToolInput]
    output_model: type[ToolOutput]
    _to_query: Callable[[ToolInput, ToolWindow], ConnectorQuery]
    _connection: Callable[[ToolInput, ServiceScope], str | None]
    _output: Callable[[ConnectorResult], ToolOutput]

    def parse_args(self, args: Mapping[str, object]) -> ToolInput:
        """Validate raw arguments (model plan or MCP call); ``ToolArgumentsInvalid`` otherwise."""
        try:
            return self.input_model.model_validate(dict(args))
        except ValidationError as exc:
            errors = "; ".join(
                f"{'.'.join(str(p) for p in e['loc']) or '<root>'}: {e['msg']}"
                for e in exc.errors(include_url=False, include_input=False)
            )
            raise ToolArgumentsInvalid(self.name, errors[:600]) from None

    def to_query(self, args: ToolInput, window: ToolWindow) -> ConnectorQuery:
        """The SPI query (raises ``ToolArgumentsInvalid`` for e.g. an inverted range)."""
        try:
            return self._to_query(args, window)
        except ValidationError as exc:
            raise ToolArgumentsInvalid(self.name, str(exc.error_count()) + " errors") from None

    def connection_for(self, args: ToolInput, scope: ServiceScope) -> str | None:
        """The connection (``ServiceDataSource.connection_ref``) of the service scope that serves
        these arguments, or ``None`` if none does (out of scope)."""
        return self._connection(args, scope)

    def output(self, result: ConnectorResult) -> ToolOutput:
        return self._output(result)

    def input_schema(self) -> dict[str, Any]:
        """The MCP tool input JSON Schema."""
        return self.input_model.model_json_schema(by_alias=True)


TOOLS: Final[Mapping[str, ToolDefinition]] = {
    d.name: d
    for d in (
        ToolDefinition(
            "metrics.range_query",
            "PromQL range query over the service's metrics data source.",
            Capability.METRICS_RANGE_QUERY,
            SourceKind.METRICS,
            MetricsRangeInput,
            MetricsOutput,
            _metrics_range_query,
            _metrics_connection,
            _metrics_output,
        ),
        ToolDefinition(
            "metrics.instant_query",
            "PromQL instant query at one point in time.",
            Capability.METRICS_INSTANT_QUERY,
            SourceKind.METRICS,
            MetricsInstantInput,
            MetricsOutput,
            _metrics_instant_query,
            _metrics_connection,
            _metrics_output,
        ),
        ToolDefinition(
            "logs.search",
            "Search the service's log indices (redacted lines and error-signature clusters).",
            Capability.LOGS_SEARCH,
            SourceKind.LOGS,
            LogsSearchInput,
            LogsOutput,
            _logs_query,
            _logs_connection,
            _logs_output,
        ),
        ToolDefinition(
            "k8s.events",
            "Kubernetes events of a namespace in the service scope.",
            Capability.K8S_EVENTS,
            SourceKind.KUBERNETES,
            K8sEventsInput,
            K8sOutput,
            _k8s_events_query,
            _k8s_connection,
            _k8s_output,
        ),
        ToolDefinition(
            "k8s.workload_state",
            "Replicas, conditions, restarts, images and resources of workloads.",
            Capability.K8S_WORKLOAD_STATE,
            SourceKind.KUBERNETES,
            K8sWorkloadStateInput,
            K8sOutput,
            _k8s_workload_query,
            _k8s_connection,
            _k8s_output,
        ),
        ToolDefinition(
            "k8s.rollout_history",
            "Deployment revisions with image changes and timestamps (deploy events).",
            Capability.K8S_ROLLOUT_HISTORY,
            SourceKind.DEPLOY,
            K8sRolloutHistoryInput,
            K8sOutput,
            _k8s_rollout_query,
            _k8s_connection,
            _k8s_output,
        ),
        ToolDefinition(
            "git.recent_changes",
            "Recent commits of a repository in the service scope.",
            Capability.GIT_RECENT_CHANGES,
            SourceKind.GIT,
            GitRecentChangesInput,
            GitOutput,
            _git_query,
            _git_connection,
            _git_output,
        ),
    )
}


def tool_definition(name: str) -> ToolDefinition | None:
    return TOOLS.get(name)
