"""Scope and look-back checks shared by every connector and by ``roottrail_safety.policy`` (C6).

``check_query_scope`` rejects, before any network call, a query whose data source, label matchers,
index pattern, cluster, namespace, repository, branch, paths or time range lies outside the
service scope and look-back caps. It fails closed: anything it cannot parse is out of scope.
Implementations call it first thing in ``execute``; ``ScopeValidator`` calls it again around them.
"""

import posixpath
import re
from dataclasses import dataclass
from datetime import datetime, timedelta
from fnmatch import fnmatchcase

from roottrail_connectors.spi.connector import ExecutionContext
from roottrail_connectors.spi.errors import ScopeViolation
from roottrail_connectors.spi.models import LabelMatcher, MatchOp, ServiceScope, TimeRange
from roottrail_connectors.spi.queries import (
    ConnectorQuery,
    GitRecentChangesQuery,
    K8sEventsQuery,
    K8sRolloutHistoryQuery,
    K8sWorkloadStateQuery,
    LogsSearch,
    MetricsInstantQuery,
    MetricsRangeQuery,
)

__all__ = [
    "MAX_CLOCK_SKEW",
    "PromqlSelector",
    "check_query_scope",
    "parse_promql_selectors",
]

MAX_CLOCK_SKEW = timedelta(minutes=5)
"""How far a range may reach into the future (clock skew between RootTrail and the source)."""


@dataclass(frozen=True, slots=True)
class PromqlSelector:
    """One vector selector: optional metric name plus its label matchers."""

    metric: str | None
    matchers: tuple[LabelMatcher, ...]


def check_query_scope(query: ConnectorQuery, ctx: ExecutionContext, now: datetime) -> None:
    """Raise ``ScopeViolation`` unless ``query`` is fully inside ``ctx.scope`` at time ``now``."""
    scope = ctx.scope
    connection = ctx.connection.name
    match query:
        case MetricsRangeQuery() | MetricsInstantQuery():
            _check_range(query.range, scope.lookback_telemetry, now)
            _check_metrics(query.data_source, query.promql, scope, connection)
        case LogsSearch():
            _check_range(query.range, scope.lookback_telemetry, now)
            _check_logs(query, scope, connection)
        case K8sEventsQuery() | K8sWorkloadStateQuery():
            _check_range(query.range, scope.lookback_telemetry, now)
            _check_kubernetes(query.cluster, query.namespace, scope, connection)
        case K8sRolloutHistoryQuery():
            _check_range(query.range, scope.lookback_changes, now)
            _check_kubernetes(query.cluster, query.namespace, scope, connection)
        case GitRecentChangesQuery():
            _check_range(query.range, scope.lookback_changes, now)
            _check_git(query, scope, connection)


def _violation(reason: str) -> ScopeViolation:
    return ScopeViolation(f"query outside the service scope: {reason}")


def _check_range(time_range: TimeRange, lookback: timedelta, now: datetime) -> None:
    if time_range.start < now - lookback:
        raise _violation("range starts before the look-back cap")
    if time_range.end > now + MAX_CLOCK_SKEW:
        raise _violation("range ends in the future")


def _check_metrics(data_source: str, promql: str, scope: ServiceScope, connection: str) -> None:
    entry = next(
        (m for m in scope.metrics if m.data_source == data_source == connection),
        None,
    )
    if entry is None:
        raise _violation("metrics data source not in scope")
    selectors = parse_promql_selectors(promql)
    for selector in selectors:
        for required in entry.required_matchers:
            if required not in selector.matchers:
                raise _violation("a selector lacks a required label matcher")


_INDEX_PATTERN = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._*-]{0,254}$")


def _check_logs(query: LogsSearch, scope: ServiceScope, connection: str) -> None:
    entry = next(
        (e for e in scope.logs if e.data_source == query.data_source == connection),
        None,
    )
    if entry is None:
        raise _violation("logs data source not in scope")
    requested = query.index_pattern
    # Only [A-Za-z0-9._*-], starting with [A-Za-z0-9]: no multi-target, exclusion, cross-cluster,
    # date-math, path or "all" expressions, no hidden/system (".") or API ("_") names, and no
    # all-wildcard pattern -- even when a configured entry equals the request.
    if not _INDEX_PATTERN.fullmatch(requested):
        raise _violation("index pattern not allowed")
    for allowed in entry.index_patterns:
        if requested == allowed:
            return
        if not any(ch in requested for ch in "*?[") and fnmatchcase(requested, allowed):
            return
    raise _violation("index pattern not in scope")


def _check_kubernetes(cluster: str, namespace: str, scope: ServiceScope, connection: str) -> None:
    entry = next(
        (k for k in scope.kubernetes if k.cluster == cluster and k.data_source == connection),
        None,
    )
    if entry is None:
        raise _violation("cluster not in scope")
    if namespace not in entry.namespaces:
        raise _violation("namespace not in scope")


def _normalise_repo(repo: str) -> str:
    return repo.strip().rstrip("/").removesuffix(".git")


_SAFE_REF = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._/-]{0,254}$")


def _check_git(query: GitRecentChangesQuery, scope: ServiceScope, connection: str) -> None:
    repo = _normalise_repo(query.repo)
    entry = next(
        (g for g in scope.git if _normalise_repo(g.repo) == repo and g.data_source == connection),
        None,
    )
    if entry is None:
        raise _violation("repository not in scope")
    if query.branch is not None:
        if not _SAFE_REF.fullmatch(query.branch) or ".." in query.branch:
            raise _violation("branch name not allowed")
        if query.branch not in entry.branches:
            raise _violation("branch not in scope")
    for path in query.paths:
        _check_git_path(path, entry.paths)


def _check_git_path(path: str, allowed_prefixes: tuple[str, ...]) -> None:
    if (
        not path
        or path.startswith(("-", "/", ":"))
        or any(ord(ch) < 0x20 for ch in path)
        or "\\" in path
    ):
        raise _violation("path not allowed")
    normalised = posixpath.normpath(path)
    if normalised == ".." or normalised.startswith("../") or "/../" in f"/{path}/":
        raise _violation("path not allowed")
    if not allowed_prefixes:
        return
    for prefix in allowed_prefixes:
        clean = posixpath.normpath(prefix).strip("/")
        if clean in ("", "."):
            return
        if normalised == clean or normalised.startswith(clean + "/"):
            return
    raise _violation("path not in scope")


# ---------------------------------------------------------------------------------------------
# PromQL selector scanner. Not a full parser: it finds every vector selector and fails closed on
# anything it does not understand.
# ---------------------------------------------------------------------------------------------

_TOKEN = re.compile(
    r"""
    (?P<ws>\s+|\#[^\n]*)
  | (?P<string>"(?:[^"\\]|\\.)*"|'(?:[^'\\]|\\.)*'|`[^`]*`)
  | (?P<number>0[xX][0-9a-fA-F]+|(?:[0-9]+(?:ms|[smhdwy]))+|[0-9]*\.?[0-9]+(?:[eE][+-]?[0-9]+)?)
  | (?P<ident>[A-Za-z_:][A-Za-z0-9_:]*)
  | (?P<op>=~|!~|!=|==|<=|>=|[{}()\[\],=+\-*/%^<>@])
    """,
    re.VERBOSE,
)

_GROUPING_KEYWORDS = frozenset({"by", "without", "on", "ignoring", "group_left", "group_right"})
_PLAIN_KEYWORDS = frozenset({"bool", "and", "or", "unless", "offset", "inf", "nan", "atan2"})
_AGGREGATIONS = frozenset(
    {
        "sum",
        "min",
        "max",
        "avg",
        "group",
        "stddev",
        "stdvar",
        "count",
        "count_values",
        "bottomk",
        "topk",
        "quantile",
        "limitk",
        "limit_ratio",
    }
)
_MATCH_OPS = {"=": MatchOp.EQ, "!=": MatchOp.NE, "=~": MatchOp.RE, "!~": MatchOp.NRE}


@dataclass(frozen=True, slots=True)
class _Tok:
    kind: str
    text: str


def _tokenise(promql: str) -> list[_Tok]:
    tokens: list[_Tok] = []
    pos = 0
    while pos < len(promql):
        match = _TOKEN.match(promql, pos)
        if match is None:
            raise _violation("query could not be checked")
        kind = match.lastgroup or ""
        if kind != "ws":
            tokens.append(_Tok(kind, match.group()))
        pos = match.end()
    return tokens


def _decode_string(literal: str) -> str:
    body = literal[1:-1]
    if literal[0] == "`":
        return body
    out: list[str] = []
    i = 0
    while i < len(body):
        ch = body[i]
        if ch == "\\" and i + 1 < len(body):
            nxt = body[i + 1]
            out.append({"n": "\n", "t": "\t", "\\": "\\", '"': '"', "'": "'"}.get(nxt, "\\" + nxt))
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _skip_balanced(tokens: list[_Tok], start: int, open_: str, close: str) -> int:
    """Return the index after the token closing the bracket opened at ``start``."""
    depth = 0
    for i in range(start, len(tokens)):
        if tokens[i].text == open_:
            depth += 1
        elif tokens[i].text == close:
            depth -= 1
            if depth == 0:
                return i + 1
    raise _violation("query could not be checked")


def _parse_braces(tokens: list[_Tok], start: int) -> tuple[tuple[LabelMatcher, ...], int]:
    """Parse ``{label op "value", ...}`` starting at the ``{`` token."""
    matchers: list[LabelMatcher] = []
    i = start + 1
    while True:
        if i >= len(tokens):
            raise _violation("query could not be checked")
        if tokens[i].text == "}":
            return tuple(matchers), i + 1
        if i + 2 >= len(tokens):
            raise _violation("query could not be checked")
        label, op, value = tokens[i], tokens[i + 1], tokens[i + 2]
        if label.kind != "ident" or op.text not in _MATCH_OPS or value.kind != "string":
            raise _violation("query could not be checked")
        try:
            matchers.append(
                LabelMatcher(
                    label=label.text, op=_MATCH_OPS[op.text], value=_decode_string(value.text)
                )
            )
        except ValueError:
            raise _violation("query could not be checked") from None
        i += 3
        if i < len(tokens) and tokens[i].text == ",":
            i += 1
        elif i < len(tokens) and tokens[i].text != "}":
            raise _violation("query could not be checked")


def parse_promql_selectors(promql: str) -> tuple[PromqlSelector, ...]:
    """Return every vector selector in ``promql``; raise ``ScopeViolation`` if it cannot tell."""
    tokens = _tokenise(promql)
    selectors: list[PromqlSelector] = []
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        nxt = tokens[i + 1] if i + 1 < len(tokens) else None
        if tok.text == "[":
            i = _skip_balanced(tokens, i, "[", "]")
            continue
        if tok.text == "{":
            matchers, i = _parse_braces(tokens, i)
            selectors.append(PromqlSelector(metric=None, matchers=matchers))
            continue
        if tok.text == "}":
            raise _violation("query could not be checked")
        if tok.kind == "ident":
            lowered = tok.text.lower()
            if lowered in _GROUPING_KEYWORDS:
                if nxt is not None and nxt.text == "(":
                    end = _skip_balanced(tokens, i + 1, "(", ")")
                    if any(
                        t.kind != "ident" and t.text not in "()," for t in tokens[i + 2 : end - 1]
                    ):
                        raise _violation("query could not be checked")
                    i = end
                elif lowered in {"group_left", "group_right"}:
                    i += 1
                else:
                    raise _violation("query could not be checked")
                continue
            if lowered in _PLAIN_KEYWORDS:
                i += 1
                continue
            if nxt is not None and nxt.text == "(":
                i += 1  # function or aggregation; its arguments are scanned in turn
                continue
            if (
                lowered in _AGGREGATIONS
                and nxt is not None
                and nxt.text.lower() in {"by", "without"}
            ):
                i += 1  # `sum by (x) (...)`: the grouping clause is skipped next
                continue
            if nxt is not None and nxt.text == "{":
                matchers, i = _parse_braces(tokens, i + 1)
            else:
                matchers, i = (), i + 1
            selectors.append(PromqlSelector(metric=tok.text, matchers=matchers))
            continue
        i += 1
    return tuple(selectors)
