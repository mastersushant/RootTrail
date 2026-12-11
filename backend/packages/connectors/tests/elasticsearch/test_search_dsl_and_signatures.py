"""Unit tests (no Docker): the shared ``_search`` body, the DSL subset, signature clustering."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from roottrail_connectors.elasticsearch import cluster_signatures, signature
from roottrail_connectors.elasticsearch.dsl import build_search_body, parse_dsl_subset
from roottrail_connectors.spi import LogLine, LogsSearch, QueryInvalid, TimeRange

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
WINDOW = TimeRange(start=NOW - timedelta(minutes=30), end=NOW)


def _search(text: str, fields: tuple[str, ...] = ()) -> LogsSearch:
    return LogsSearch(
        data_source="logs", index_pattern="app-*", query=text, range=WINDOW, fields=fields
    )


def test_lucene_query_body() -> None:
    body = build_search_body(
        _search("level:error AND svc:api", fields=("level",)),
        timestamp_field="@timestamp",
        message_fields=("message",),
        size=11,
        search_after=[1765368000000, 42],
    )
    must = body["query"]["bool"]["must"][0]  # type: ignore[index]
    assert must["query_string"]["query"] == "level:error AND svc:api"
    assert must["query_string"]["allow_leading_wildcard"] is False
    window = body["query"]["bool"]["filter"][0]["range"]["@timestamp"]  # type: ignore[index]
    assert window["gte"] == WINDOW.start.isoformat()
    assert body["size"] == 11
    assert body["search_after"] == [1765368000000, 42]
    assert body["sort"][0] == {"@timestamp": {"order": "desc", "unmapped_type": "date"}}  # type: ignore[index]
    assert body["_source"] == {"includes": ["level", "@timestamp", "message"]}


def test_empty_query_matches_all() -> None:
    body = build_search_body(
        _search("  "), timestamp_field="ts", message_fields=(), size=1, search_after=None
    )
    assert body["query"]["bool"]["must"] == [{"match_all": {}}]  # type: ignore[index]
    assert "search_after" not in body
    assert "_source" not in body


@pytest.mark.parametrize(
    "dsl",
    [
        {"match": {"message": "timeout"}},
        {"bool": {"must": [{"term": {"level": "error"}}], "must_not": {"exists": {"field": "x"}}}},
        {"bool": {"should": [{"wildcard": {"pod": "api-*"}}], "minimum_should_match": 1}},
        {"range": {"status": {"gte": 500}}},
        {"terms": {"level": ["error", "fatal"]}},
    ],
)
def test_dsl_subset_accepted(dsl: dict[str, object]) -> None:
    assert parse_dsl_subset(json.dumps(dsl)) == dsl


@pytest.mark.parametrize(
    "text",
    [
        '{"script": {"script": {"source": "1"}}}',
        '{"bool": {"filter": [{"script": {"script": "1"}}]}}',
        '{"terms": {"user": {"index": "users", "id": "1", "path": "x"}}}',
        '{"match": {"a": 1}, "term": {"b": 2}}',
        '{"more_like_this": {"like": "x"}}',
        '{"bool": {"must": [], "boost": {"x": 1}}}',
        '{"has_child": {"type": "x", "query": {"match_all": {}}}}',
        "{not json",
        "[]",
    ],
)
def test_dsl_outside_subset_rejected(text: str) -> None:
    with pytest.raises(QueryInvalid):
        parse_dsl_subset(text)


def test_dsl_depth_limit() -> None:
    node: dict[str, object] = {"match_all": {}}
    for _ in range(12):
        node = {"bool": {"must": [node]}}
    with pytest.raises(QueryInvalid):
        parse_dsl_subset(json.dumps(node))


def test_signature_masks_variable_parts() -> None:
    a = signature("upstream timeout after 3021ms calling 10.0.4.7:8080 req=7f3a9c2e1b")
    b = signature("upstream timeout after 15ms calling 10.0.4.9:8080 req=00ab12cd34ef")
    assert a == b
    assert "<ip>" in a
    assert signature('user "alice" not found') == signature('user "bob" not found')
    assert len(signature("x" * 5000)) <= 200


def test_cluster_signatures_ranked_and_capped() -> None:
    lines = [
        LogLine(timestamp=NOW, message=f"request {i} failed with status 503", index="i")
        for i in range(5)
    ] + [LogLine(timestamp=NOW, message=f"cache miss for key {i}", index="i") for i in range(2)]
    clusters = json.loads(cluster_signatures(lines))
    assert [c["count"] for c in clusters] == [5, 2]
    many = [
        LogLine(timestamp=NOW, message=f"kind-{chr(97 + i)} broke", index="i") for i in range(20)
    ]
    assert len(json.loads(cluster_signatures(many, limit=10))) == 10


# --- expensive-query guards: regexp syntax, leading wildcards (L5) -------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "message:/time.*out/",
        "/[a-z]+/",
        "level:error AND msg:/.*/",
        "*timeout",
        "message:*out",
        "message:?imeout",
        "level:error AND (*out OR x)",
    ],
)
def test_lucene_regexp_and_leading_wildcard_rejected(text: str) -> None:
    with pytest.raises(QueryInvalid):
        build_search_body(
            _search(text), timestamp_field="ts", message_fields=(), size=1, search_after=None
        )


@pytest.mark.parametrize(
    "text",
    [
        "time*",
        'message:"a/b *c"',
        r"path:\/var\/log",
        "*",
        "*:*",
        "level:*",
        "api-?x",
    ],
)
def test_lucene_without_regexp_or_leading_wildcard_accepted(text: str) -> None:
    body = build_search_body(
        _search(text), timestamp_field="ts", message_fields=(), size=1, search_after=None
    )
    assert body["query"]["bool"]["must"][0]["query_string"]["query"] == text  # type: ignore[index]


@pytest.mark.parametrize(
    "text",
    [
        '{"regexp": {"message": "time.*"}}',
        '{"query_string": {"query": "message:/time.*/"}}',
        '{"query_string": {"query": "*out"}}',
        '{"query_string": {"query": "x", "allow_leading_wildcard": true}}',
        '{"wildcard": {"pod": "*-api"}}',
        '{"wildcard": {"pod": {"value": "?api"}}}',
        '{"wildcard": {"pod": {"wildcard": "*api"}}}',
        '{"bool": {"filter": [{"wildcard": {"pod": "*x"}}]}}',
        '{"simple_query_string": {"query": "*out"}}',
    ],
)
def test_dsl_regexp_and_leading_wildcard_rejected(text: str) -> None:
    with pytest.raises(QueryInvalid):
        parse_dsl_subset(text)


def test_dsl_query_string_forces_allow_leading_wildcard_off() -> None:
    parsed = parse_dsl_subset('{"bool": {"must": [{"query_string": {"query": "level:error"}}]}}')
    clause = parsed["bool"]["must"][0]["query_string"]  # type: ignore[index]
    assert clause["allow_leading_wildcard"] is False
    explicit = parse_dsl_subset('{"query_string": {"query": "x", "allow_leading_wildcard": false}}')
    assert explicit["query_string"]["allow_leading_wildcard"] is False  # type: ignore[index]
