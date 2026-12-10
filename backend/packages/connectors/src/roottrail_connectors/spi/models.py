"""Shared SPI value types: frozen Pydantic base, time range, connection reference, service scope."""

import re
from datetime import UTC, datetime, timedelta
from enum import StrEnum
from typing import Annotated, Self

from pydantic import AfterValidator, BaseModel, ConfigDict, Field, model_validator

__all__ = [
    "ConnectionRef",
    "FrozenModel",
    "GitScope",
    "HealthStatus",
    "KubernetesScope",
    "LabelMatcher",
    "LogsScope",
    "MatchOp",
    "MetricsScope",
    "ServiceScope",
    "TimeRange",
    "UtcDatetime",
]


class FrozenModel(BaseModel):
    """Immutable, closed Pydantic model used for every SPI value."""

    model_config = ConfigDict(frozen=True, extra="forbid")


def _require_aware_utc(value: datetime) -> datetime:
    if value.tzinfo is None or value.utcoffset() is None:
        msg = "naive datetimes are rejected; use timezone-aware UTC"
        raise ValueError(msg)
    return value.astimezone(UTC)


UtcDatetime = Annotated[datetime, AfterValidator(_require_aware_utc)]
"""Timezone-aware datetime normalised to UTC (naive datetimes are rejected, data-model.md)."""

_NAME = r"^[A-Za-z0-9][A-Za-z0-9._:-]{0,127}$"
_LABEL_NAME = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")


class TimeRange(FrozenModel):
    """Closed time window ``[start, end]`` in UTC."""

    start: UtcDatetime
    end: UtcDatetime

    @model_validator(mode="after")
    def _ordered(self) -> Self:
        if self.start > self.end:
            msg = "range start must not be after its end"
            raise ValueError(msg)
        return self

    @property
    def duration(self) -> timedelta:
        return self.end - self.start


class ConnectionRef(FrozenModel):
    """Name of a connection defined in Helm values/Secret; never carries credentials."""

    name: Annotated[str, Field(pattern=_NAME)]
    connector_type: Annotated[str, Field(pattern=r"^[a-z][a-z0-9-]{1,31}$")]


class HealthStatus(FrozenModel):
    """Result of ``Connector.health_check`` (onboarding and readiness)."""

    healthy: bool
    detail: Annotated[str, Field(max_length=300)]
    checked_at: UtcDatetime


class MatchOp(StrEnum):
    EQ = "="
    NE = "!="
    RE = "=~"
    NRE = "!~"


class LabelMatcher(FrozenModel):
    """One Prometheus-style label matcher, e.g. ``namespace="payments"``."""

    label: str
    op: MatchOp
    value: str

    @model_validator(mode="after")
    def _valid_label(self) -> Self:
        if not _LABEL_NAME.fullmatch(self.label):
            msg = "invalid label name"
            raise ValueError(msg)
        return self


class MetricsScope(FrozenModel):
    """A metrics data source and the label matchers every selector must carry."""

    data_source: Annotated[str, Field(pattern=_NAME)]
    required_matchers: Annotated[tuple[LabelMatcher, ...], Field(min_length=1)]


class LogsScope(FrozenModel):
    """A logs data source and its allowed index patterns."""

    data_source: Annotated[str, Field(pattern=_NAME)]
    index_patterns: Annotated[tuple[str, ...], Field(min_length=1)]


class KubernetesScope(FrozenModel):
    """A cluster connection and its allowed namespaces."""

    data_source: Annotated[str, Field(pattern=_NAME)]
    cluster: Annotated[str, Field(pattern=_NAME)]
    namespaces: Annotated[tuple[str, ...], Field(min_length=1)]
    label_selector: str | None = None


class GitScope(FrozenModel):
    """A repository, its branches and (optionally) the path prefixes queries may name."""

    data_source: Annotated[str, Field(pattern=_NAME)]
    repo: Annotated[str, Field(min_length=1, max_length=512)]
    branches: Annotated[tuple[str, ...], Field(min_length=1)]
    paths: tuple[str, ...] = ()


class ServiceScope(FrozenModel):
    """Everything a service's queries may reach (data-model.md ``ServiceDataSource.scope``) plus the
    look-back caps (``Service.lookback_telemetry_min``, ``Service.lookback_changes_h``)."""

    service_key: Annotated[str, Field(pattern=r"^[a-z0-9-]{2,63}$")]
    metrics: tuple[MetricsScope, ...] = ()
    logs: tuple[LogsScope, ...] = ()
    kubernetes: tuple[KubernetesScope, ...] = ()
    git: tuple[GitScope, ...] = ()
    lookback_telemetry: timedelta = timedelta(minutes=60)
    lookback_changes: timedelta = timedelta(hours=24)

    @model_validator(mode="after")
    def _positive_lookback(self) -> Self:
        if self.lookback_telemetry <= timedelta(0) or self.lookback_changes <= timedelta(0):
            msg = "look-back caps must be positive"
            raise ValueError(msg)
        return self
