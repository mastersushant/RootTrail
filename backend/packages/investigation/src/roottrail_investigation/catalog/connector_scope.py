"""`ServiceDataSource.scope` ↔ the connector SPI's `ServiceScope` (R2, contract C6).

A data source's `scope` JSON holds the fields of the SPI scope type of its kind, without
`data_source` (that is the source's `connection_ref`):

- `METRICS` → `MetricsScope`: `{"required_matchers": [{"label", "op", "value"}, ...]}`
- `LOGS` → `LogsScope`: `{"index_patterns": ["podinfo-logs-*"]}`
- `KUBERNETES` → `KubernetesScope`: `{"cluster", "namespaces": [...], "label_selector"?}`
- `GIT` → `GitScope`: `{"repo", "branches": [...], "paths"?: [...]}`

Onboarding validates every scope by building it here, and the investigation builds the
`ServiceScope` it hands to `roottrail_safety.policy` from the same function, so the two agree.
"""

from collections.abc import Mapping, Sequence
from datetime import timedelta
from typing import Any

from pydantic import ValidationError

from roottrail_connectors.spi.models import (
    GitScope,
    KubernetesScope,
    LogsScope,
    MetricsScope,
    ServiceScope,
)
from roottrail_domain.model import DataSourceKind
from roottrail_investigation.catalog.models import DataSourceSpec, ServiceRecord

type ScopeEntry = MetricsScope | LogsScope | KubernetesScope | GitScope


class ScopeError(ValueError):
    """A data source scope is malformed; the message names fields and error types only."""


def scope_entry(source: DataSourceSpec) -> ScopeEntry:
    """The SPI scope entry of one data source; raises `ScopeError`."""
    if "data_source" in source.scope:
        msg = "scope must not set data_source (it is the connection_ref)"
        raise ScopeError(msg)
    data: Mapping[str, Any] = {**source.scope, "data_source": source.connection_ref}
    try:
        match source.kind:
            case DataSourceKind.METRICS:
                return MetricsScope.model_validate(data)
            case DataSourceKind.LOGS:
                return LogsScope.model_validate(data)
            case DataSourceKind.KUBERNETES:
                return KubernetesScope.model_validate(data)
            case DataSourceKind.GIT:
                return GitScope.model_validate(data)
    except ValidationError as exc:
        problems = "; ".join(
            f"{'.'.join(str(p) for p in error['loc'][:3]) or 'scope'}: {error['type']}"
            for error in exc.errors()[:5]
        )
        raise ScopeError(f"invalid {source.kind.value} scope ({problems})") from None


def service_scope(record: ServiceRecord) -> ServiceScope:
    """The connector `ServiceScope` of a service: its data sources plus its look-back caps."""
    return build_service_scope(
        record.definition.key,
        record.definition.data_sources,
        lookback_telemetry=timedelta(minutes=record.definition.lookback_telemetry_min),
        lookback_changes=timedelta(hours=record.definition.lookback_changes_h),
    )


def build_service_scope(
    service_key: str,
    sources: Sequence[DataSourceSpec],
    *,
    lookback_telemetry: timedelta,
    lookback_changes: timedelta,
) -> ServiceScope:
    entries = [scope_entry(source) for source in sources]
    return ServiceScope(
        service_key=service_key,
        metrics=tuple(e for e in entries if isinstance(e, MetricsScope)),
        logs=tuple(e for e in entries if isinstance(e, LogsScope)),
        kubernetes=tuple(e for e in entries if isinstance(e, KubernetesScope)),
        git=tuple(e for e in entries if isinstance(e, GitScope)),
        lookback_telemetry=lookback_telemetry,
        lookback_changes=lookback_changes,
    )
