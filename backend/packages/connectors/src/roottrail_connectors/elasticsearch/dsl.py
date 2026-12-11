"""The ``_search`` request body built for a ``LogsSearch`` (shared by Elasticsearch and OpenSearch).

``LogsSearch.query`` is either a Lucene ``query_string`` (the default; ``""`` matches everything)
or, when it starts with ``{``, a JSON query in a read-only DSL subset: ``bool`` (``must``,
``filter``, ``should``, ``must_not``, ``minimum_should_match``), ``match``, ``match_phrase``,
``match_phrase_prefix``, ``multi_match``, ``term``, ``terms``, ``range``, ``exists``, ``prefix``,
``wildcard``, ``query_string``, ``simple_query_string``, ``match_all`` and ``match_none``.
Anything else (scripts, joins, percolation, ``more_like_this``, nested ``terms`` lookups, ...) is
``QueryInvalid``. The time window is always an extra ``range`` filter on the timestamp field.

Expensive queries are refused before the request is sent (``QueryInvalid``): regular expressions
(an unescaped ``/`` outside a quoted phrase in a Lucene / ``query_string`` text; the ``regexp``
query type is not in the subset) and leading wildcards (a term starting with ``*`` or ``?``, other
than a bare ``*``; a ``wildcard`` pattern starting with one). ``allow_leading_wildcard`` is always
``false`` on every ``query_string`` (an explicit ``true`` is refused). Clusters should also set
``search.allow_expensive_queries: false`` (deploy/local/README.md).
"""

import json
from collections.abc import Sequence
from typing import Final, cast

from roottrail_connectors.spi import LogsSearch, QueryInvalid

__all__ = ["SORT_TIEBREAKER", "build_search_body", "check_lucene_text", "parse_dsl_subset"]

SORT_TIEBREAKER: Final = "_doc"
"""Secondary sort for ``search_after``: no point-in-time API is allow-listed (C7)."""

_COMPOUND: Final = frozenset({"bool"})
_LEAF: Final = frozenset(
    {
        "match",
        "match_phrase",
        "match_phrase_prefix",
        "multi_match",
        "term",
        "terms",
        "range",
        "exists",
        "prefix",
        "wildcard",
        "query_string",
        "simple_query_string",
        "match_all",
        "match_none",
    }
)
_BOOL_CLAUSES: Final = frozenset({"must", "filter", "should", "must_not"})
_BOOL_OPTIONS: Final = frozenset({"minimum_should_match", "boost"})
_FORBIDDEN_KEYS: Final = frozenset({"script", "script_score", "index", "path", "routing", "id"})
_MAX_DEPTH: Final = 8
_MAX_NODES: Final = 200

_JSON = dict[str, object]


def _invalid(reason: str) -> QueryInvalid:
    return QueryInvalid(f"logs query not allowed: {reason}")


def _at_term_start(text: str, i: int) -> bool:
    """True when ``text[i]`` starts a term (after optional ``+``/``-``/``!`` operators)."""
    j = i - 1
    while j >= 0 and text[j] in "+-!":
        j -= 1
    return j < 0 or text[j].isspace() or text[j] in "(:"


def check_lucene_text(text: str, *, regexp: bool = True) -> None:
    """Refuse regular expressions (``/.../``, when ``regexp``) and leading-wildcard terms."""
    in_phrase = False
    escaped = False
    for i, char in enumerate(text):
        if escaped:
            escaped = False
            continue
        if char == "\\":
            escaped = True
        elif char == '"':
            in_phrase = not in_phrase
        elif in_phrase:
            continue
        elif char == "/" and regexp:
            raise _invalid("regular expressions are not allowed")
        elif char in "*?" and _at_term_start(text, i):
            end = i
            while end < len(text) and not text[end].isspace() and text[end] not in ":)]}":
                end += 1
            if text[i:end] != "*":
                raise _invalid("leading wildcards are not allowed")


def _check_expensive(kind: str, body: object) -> None:
    """Regexp / leading-wildcard checks per leaf type; forces ``allow_leading_wildcard`` off."""
    if not isinstance(body, dict):
        return
    params = cast("_JSON", body)
    if kind == "query_string":
        if params.get("allow_leading_wildcard", False) is not False:
            raise _invalid("allow_leading_wildcard must be false")
        params["allow_leading_wildcard"] = False
        text = params.get("query")
        if isinstance(text, str):
            check_lucene_text(text)
    elif kind == "simple_query_string":
        text = params.get("query")
        if isinstance(text, str):
            check_lucene_text(text, regexp=False)
    elif kind == "wildcard":
        for spec in params.values():
            patterns = (
                [spec]
                if isinstance(spec, str)
                else [cast("_JSON", spec).get(k) for k in ("value", "wildcard")]
                if isinstance(spec, dict)
                else []
            )
            if any(isinstance(p, str) and p.startswith(("*", "?")) for p in patterns):
                raise _invalid("leading wildcards are not allowed")


def parse_dsl_subset(text: str) -> _JSON:
    """Parse and validate a JSON query in the DSL subset; raise ``QueryInvalid`` otherwise."""
    try:
        parsed: object = json.loads(text)
    except ValueError:
        raise _invalid("malformed JSON") from None
    budget = [_MAX_NODES]
    _check_query(parsed, 0, budget)
    return cast("_JSON", parsed)


def _check_query(node: object, depth: int, budget: list[int]) -> None:
    budget[0] -= 1
    if depth > _MAX_DEPTH or budget[0] < 0:
        raise _invalid("query too deep or too large")
    if not isinstance(node, dict) or len(cast("_JSON", node)) != 1:
        raise _invalid("each query clause is an object with exactly one query type")
    ((kind, body),) = cast("_JSON", node).items()
    if kind in _COMPOUND:
        if not isinstance(body, dict):
            raise _invalid("bool takes an object")
        for key, value in cast("_JSON", body).items():
            if key in _BOOL_OPTIONS:
                if not isinstance(value, str | int | float):
                    raise _invalid("bool option must be a scalar")
            elif key in _BOOL_CLAUSES:
                clauses = cast("list[object]", value) if isinstance(value, list) else [value]
                for clause in clauses:
                    _check_query(clause, depth + 1, budget)
            else:
                raise _invalid(f"bool key {key[:40]!r}")
        return
    if kind not in _LEAF:
        raise _invalid(f"query type {kind[:40]!r}")
    _check_leaf(body, depth + 1, budget)
    _check_expensive(kind, body)


def _check_leaf(value: object, depth: int, budget: list[int]) -> None:
    """Leaf parameters: scalars, lists of scalars and nested objects without forbidden keys."""
    budget[0] -= 1
    if depth > _MAX_DEPTH + 4 or budget[0] < 0:
        raise _invalid("query too deep or too large")
    if isinstance(value, dict):
        for key, item in cast("_JSON", value).items():
            if key in _FORBIDDEN_KEYS:
                raise _invalid(f"parameter {key!r}")
            _check_leaf(item, depth + 1, budget)
    elif isinstance(value, list):
        for item in cast("list[object]", value):
            if isinstance(item, dict | list):
                raise _invalid("nested values in a list")
    elif value is not None and not isinstance(value, str | int | float | bool):
        raise _invalid("unsupported value")


def build_search_body(
    query: LogsSearch,
    *,
    timestamp_field: str,
    message_fields: Sequence[str],
    size: int,
    search_after: Sequence[object] | None,
) -> _JSON:
    """The ``_search`` body: query + time filter, newest first, ``search_after`` paging."""
    text = query.query.strip()
    main: _JSON
    if not text:
        main = {"match_all": {}}
    elif text.startswith("{"):
        main = parse_dsl_subset(text)
    else:
        check_lucene_text(text)
        main = {
            "query_string": {
                "query": text,
                "default_operator": "AND",
                "allow_leading_wildcard": False,
            }
        }
    window = {
        "range": {
            timestamp_field: {
                "gte": query.range.start.isoformat(),
                "lte": query.range.end.isoformat(),
                "format": "strict_date_optional_time",
            }
        }
    }
    body: _JSON = {
        "query": {"bool": {"must": [main], "filter": [window]}},
        "size": size,
        "sort": [
            {timestamp_field: {"order": "desc", "unmapped_type": "date"}},
            {SORT_TIEBREAKER: {"order": "asc"}},
        ],
        "track_total_hits": 10_000,
    }
    if query.fields:
        includes = list(dict.fromkeys((*query.fields, timestamp_field, *message_fields)))
        body["_source"] = {"includes": includes}
    if search_after is not None:
        body["search_after"] = list(search_after)
    return body
