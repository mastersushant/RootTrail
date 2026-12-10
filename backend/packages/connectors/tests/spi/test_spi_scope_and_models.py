"""SPI models and the shared scope check (C6)."""

import uuid
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import ValidationError

from roottrail_connectors.spi import (
    CONNECTOR_QUERY_ADAPTER,
    Capability,
    ConnectionRef,
    ExecutionContext,
    GitRecentChangesQuery,
    GitScope,
    K8sEventsQuery,
    K8sRolloutHistoryQuery,
    KubernetesScope,
    LabelMatcher,
    LogsScope,
    LogsSearch,
    MatchOp,
    MetricsInstantQuery,
    MetricsRangeQuery,
    MetricsScope,
    ScopeViolation,
    ServiceScope,
    TimeRange,
    check_query_scope,
    parse_promql_selectors,
)

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
WINDOW = TimeRange(start=NOW - timedelta(minutes=30), end=NOW)
NS = LabelMatcher(label="namespace", op=MatchOp.EQ, value="checkout")

SCOPE = ServiceScope(
    service_key="checkout",
    metrics=(MetricsScope(data_source="prom", required_matchers=(NS,)),),
    logs=(LogsScope(data_source="es", index_patterns=("logs-checkout-*",)),),
    kubernetes=(KubernetesScope(data_source="k8s", cluster="prod-1", namespaces=("checkout",)),),
    git=(
        GitScope(
            data_source="git",
            repo="https://git.example/checkout.git",
            branches=("main",),
            paths=("services/checkout",),
        ),
    ),
)


def ctx(connection: str) -> ExecutionContext:
    return ExecutionContext(
        investigation_id=uuid.uuid4(),
        scope=SCOPE,
        connection=ConnectionRef(name=connection, connector_type="prometheus"),
        timeout=timedelta(seconds=5),
        max_results=10,
    )


def test_naive_datetime_rejected() -> None:
    with pytest.raises(ValidationError):
        TimeRange(start=datetime(2026, 1, 1), end=datetime(2026, 1, 2))  # noqa: DTZ001


def test_discriminated_union_round_trip() -> None:
    query = MetricsRangeQuery(data_source="prom", promql='up{namespace="checkout"}', range=WINDOW)
    parsed = CONNECTOR_QUERY_ADAPTER.validate_json(query.model_dump_json())
    assert parsed == query
    assert parsed.capability is Capability.METRICS_RANGE_QUERY


@pytest.mark.parametrize(
    "promql",
    [
        'up{namespace="checkout"}',
        'sum by (pod) (rate(http_requests_total{namespace="checkout", code=~"5.."}[5m]))',
        'histogram_quantile(0.99, sum(rate(lat_bucket{namespace="checkout"}[5m])) by (le))',
        'a{namespace="checkout"} / on (pod) group_left b{namespace="checkout"} offset 5m',
        'topk(5, x{namespace="checkout"}[1h:5m])',
        'label_replace(up{namespace="checkout"}, "d", "$1", "s", "(.*)")',
        "vector(1)",
    ],
)
def test_in_scope_promql_passes(promql: str) -> None:
    check_query_scope(
        MetricsRangeQuery(data_source="prom", promql=promql, range=WINDOW), ctx("prom"), NOW
    )


@pytest.mark.parametrize(
    "promql",
    [
        "up",
        'up{namespace="payments"}',
        'up{namespace!="checkout"}',
        'sum(rate(x{namespace="checkout"}[5m])) or y',
        '{__name__="up"}',
        "sum by pod (x)",
        'up{namespace="checkout"',
        "up{namespace=checkout}",
        "up ; drop",
    ],
)
def test_out_of_scope_promql_rejected(promql: str) -> None:
    with pytest.raises(ScopeViolation):
        check_query_scope(
            MetricsInstantQuery(data_source="prom", promql=promql, range=WINDOW), ctx("prom"), NOW
        )


def test_selector_parser_decodes_strings() -> None:
    (selector,) = parse_promql_selectors(r'up{job="a\"b"}')
    assert selector.metric == "up"
    assert selector.matchers[0].value == 'a"b'


def test_metrics_data_source_must_match_connection() -> None:
    query = MetricsRangeQuery(data_source="prom", promql='up{namespace="checkout"}', range=WINDOW)
    with pytest.raises(ScopeViolation):
        check_query_scope(query, ctx("other"), NOW)


@pytest.mark.parametrize(
    ("pattern", "ok"),
    [
        ("logs-checkout-*", True),
        ("logs-checkout-2026.12.10", True),
        ("logs-*", False),
        ("logs-checkout-*,secrets", False),
        ("remote:logs-checkout-*", False),
        ("_all", False),
        ("-logs-checkout-x", False),
        # Only [A-Za-z0-9._*-]: no path separators, encodings, ES date math or "?" / "[" globs.
        ("logs-checkout-a/../_security", False),
        ("logs-checkout-a/_doc", False),
        ("logs-checkout-%2F", False),
        ("logs-checkout-<now>", False),
        ("logs-checkout-#", False),
        ("logs-checkout-x?", False),
    ],
)
def test_index_patterns(pattern: str, *, ok: bool) -> None:
    query = LogsSearch(data_source="es", index_pattern=pattern, query="", range=WINDOW)
    if ok:
        check_query_scope(query, ctx("es"), NOW)
    else:
        with pytest.raises(ScopeViolation):
            check_query_scope(query, ctx("es"), NOW)


@pytest.mark.parametrize("pattern", ["*", "**", ".security-7", ".kibana*", "_all", "*-checkout"])
def test_index_pattern_leading_char_rule_applies_even_when_configured(pattern: str) -> None:
    """A configured entry equal to the request never bypasses the leading-character rule."""
    scope = SCOPE.model_copy(
        update={"logs": (LogsScope(data_source="es", index_patterns=(pattern,)),)}
    )
    query = LogsSearch(data_source="es", index_pattern=pattern, query="", range=WINDOW)
    context = ctx("es").model_copy(update={"scope": scope})
    with pytest.raises(ScopeViolation):
        check_query_scope(query, context, NOW)


def test_lookback_and_future_rejected() -> None:
    old = TimeRange(start=NOW - timedelta(minutes=61), end=NOW)
    future = TimeRange(start=NOW, end=NOW + timedelta(hours=1))
    for window in (old, future):
        with pytest.raises(ScopeViolation):
            check_query_scope(
                K8sEventsQuery(cluster="prod-1", namespace="checkout", range=window),
                ctx("k8s"),
                NOW,
            )


def test_kubernetes_namespace_and_cluster() -> None:
    check_query_scope(
        K8sEventsQuery(cluster="prod-1", namespace="checkout", range=WINDOW), ctx("k8s"), NOW
    )
    for cluster, namespace in (("prod-1", "kube-system"), ("prod-2", "checkout")):
        with pytest.raises(ScopeViolation):
            check_query_scope(
                K8sEventsQuery(cluster=cluster, namespace=namespace, range=WINDOW), ctx("k8s"), NOW
            )


def test_rollout_history_uses_changes_lookback() -> None:
    day = TimeRange(start=NOW - timedelta(hours=23), end=NOW)
    check_query_scope(
        K8sRolloutHistoryQuery(
            cluster="prod-1", namespace="checkout", deployment="checkout", range=day
        ),
        ctx("k8s"),
        NOW,
    )


@pytest.mark.parametrize(
    ("repo", "branch", "paths", "ok"),
    [
        ("https://git.example/checkout", "main", ("services/checkout/api",), True),
        ("https://git.example/checkout.git/", None, (), True),
        ("https://git.example/other", "main", (), False),
        ("https://git.example/checkout", "release", (), False),
        ("https://git.example/checkout", "--upload-pack=x", (), False),
        ("https://git.example/checkout", "main", ("services/checkout/../../etc",), False),
        ("https://git.example/checkout", "main", ("--output=x",), False),
        ("https://git.example/checkout", "main", ("services/payments",), False),
    ],
)
def test_git_scope(repo: str, branch: str | None, paths: tuple[str, ...], *, ok: bool) -> None:
    query = GitRecentChangesQuery(
        repo=repo,
        branch=branch,
        paths=paths,
        range=TimeRange(start=NOW - timedelta(hours=2), end=NOW),
    )
    if ok:
        check_query_scope(query, ctx("git"), NOW)
    else:
        with pytest.raises(ScopeViolation):
            check_query_scope(query, ctx("git"), NOW)
