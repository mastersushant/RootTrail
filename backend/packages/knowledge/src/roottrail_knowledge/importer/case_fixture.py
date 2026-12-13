"""Benchmark-case fixtures of an imported incident (T171, R17; the shape the graded-case builder
writes, `roottrail.evidence-fixture.v1`).

Built from the *redacted* incident only, so every string in the fixtures is redacted.

`alert_fixture` = `{clock, alerts: [{name, severity, labels, annotations, startsAt}], symptoms?}`.

`evidence_fixture` = `{format, historicalIncidentId, items: [...]}`, one recorded tool response per
mappable part of the `evidenceSnapshot`, as `evidence_item` rows store them (`query` =
`{tool, connection, args}` with the tool's camelCase input, `resultBody` = the JSON array of
connector `ResultRecord`s):

- `metrics[]` -> `metrics.range_query` with `series` records;
- `logs[]` -> `logs.search` with `log_line` records (at most 500, the tool's `size` limit);
- `k8sEvents` -> one `k8s.events` item with `k8s_event` records;
- `changes[]` of kind `COMMIT` whose `ref` is a commit sha -> one `git.recent_changes` item with
  `commit` records. `DEPLOY` and `CONFIG` changes carry too little to rebuild a rollout or a
  workload state and are left out.

The case is `REPLAYABLE` only when at least one item has records; otherwise `LABEL_ONLY` with no
evidence fixture. Historical data has no connection of the service scope: `connection` is null
and the tool arguments name the data source `imported`.
"""

import json
import math
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any, Final, cast
from uuid import UUID

from roottrail_domain.model import Replayability
from roottrail_knowledge.benchmark.graded_case import EVIDENCE_FIXTURE_FORMAT
from roottrail_knowledge.importer.incident_redactor import RedactedIncident
from roottrail_knowledge.importer.records import parse_timestamp

__all__ = ["EVIDENCE_FIXTURE_FORMAT", "alert_fixture", "evidence_fixture"]

IMPORTED_SOURCE: Final = "imported"
MAX_LOG_LINES: Final = 500
LOOKBACK: Final = timedelta(hours=1)
_SHA: Final = re.compile(r"^[0-9a-f]{7,64}$")
_K8S_NAME: Final = re.compile(r"^[a-z0-9]([-a-z0-9.]{0,251}[a-z0-9])?$")

JsonObject = dict[str, Any]


def _iso(value: datetime) -> str:
    return value.astimezone(UTC).isoformat().replace("+00:00", "Z")


def _ts(value: object) -> datetime | None:
    if isinstance(value, str):
        try:
            return parse_timestamp(value)
        except ValueError:
            return None
    if isinstance(value, int | float) and not isinstance(value, bool) and math.isfinite(value):
        try:
            return datetime.fromtimestamp(float(value), UTC)
        except (OverflowError, OSError, ValueError):
            return None
    return None


def _str_map(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    items = cast("Mapping[object, object]", value)
    return {str(k): str(v) for k, v in items.items() if v is not None}


def _list(value: object) -> list[Any]:
    return list(cast("Sequence[Any]", value)) if isinstance(value, list) else []


def alert_fixture(incident: RedactedIncident) -> JsonObject:
    fixture: JsonObject = {
        "clock": _iso(incident.started_at),
        "alerts": [
            {
                "name": str(a.get("name", "")),
                "severity": _str_map(a.get("labels")).get("severity", incident.severity),
                "labels": _str_map(a.get("labels")),
                "annotations": {},
                "startsAt": (_iso(fired) if (fired := _ts(a.get("firedAt"))) is not None else None),
            }
            for a in incident.alerts
        ],
    }
    if incident.symptoms:
        fixture["symptoms"] = incident.symptoms
    return fixture


class _Window:
    def __init__(self, incident: RedactedIncident) -> None:
        self.start = incident.started_at - LOOKBACK
        self.end = max(incident.resolved_at, incident.started_at + timedelta(minutes=1))

    def widen(self, times: Sequence[datetime]) -> tuple[datetime, datetime]:
        return min([self.start, *times]), max([self.end, *times])


def _item(
    label: str,
    source_kind: str,
    tool: str,
    args: JsonObject,
    records: list[JsonObject],
    start: datetime,
    end: datetime,
    summary: str,
) -> JsonObject:
    return {
        "label": label,
        "sourceKind": source_kind,
        "query": {"tool": tool, "connection": None, "args": args},
        "status": "OK" if records else "EMPTY",
        "resultSummary": summary if records else "no data returned (EMPTY)",
        "resultBody": json.dumps(records, sort_keys=True, separators=(",", ":")),
        "timeFrom": _iso(start),
        "timeTo": _iso(end),
        "sourceLink": None,
        "injectionSuspected": False,
    }


def _metrics(snapshot: Mapping[str, Any], window: _Window) -> list[tuple[str, JsonObject]]:
    out: list[tuple[str, JsonObject]] = []
    for metric in _list(snapshot.get("metrics")):
        if not isinstance(metric, Mapping) or not isinstance(metric.get("query"), str):  # pyright: ignore[reportUnknownMemberType]
            continue
        m = cast("Mapping[str, Any]", metric)
        records: list[JsonObject] = []
        times: list[datetime] = []
        for series in _list(m.get("series")):
            if not isinstance(series, Mapping):
                continue
            s = cast("Mapping[str, Any]", series)
            points: list[JsonObject] = []
            for point in _list(s.get("points")):
                pair = _list(point)
                if len(pair) != 2:
                    continue
                at, value = _ts(pair[0]), pair[1]
                if at is None or isinstance(value, bool) or not isinstance(value, int | float):
                    continue
                if not math.isfinite(float(value)):
                    continue
                points.append({"timestamp": _iso(at), "value": float(value)})
                times.append(at)
            records.append(
                {
                    "kind": "series",
                    "labels": _str_map(s.get("labels")),
                    "points": points,
                    "truncated": False,
                }
            )
        if not m["query"].strip():
            continue
        start, end = window.widen(times)
        args = {
            "dataSource": IMPORTED_SOURCE,
            "promql": m["query"][:4000],
            "start": _iso(start),
            "end": _iso(end),
        }
        summary = f"imported: {len(records)} series, {len(times)} points"
        out.append(
            (
                "METRICS",
                _item("", "METRICS", "metrics.range_query", args, records, start, end, summary),
            )
        )
    return out


def _logs(snapshot: Mapping[str, Any], window: _Window) -> list[tuple[str, JsonObject]]:
    out: list[tuple[str, JsonObject]] = []
    for search in _list(snapshot.get("logs")):
        if not isinstance(search, Mapping):
            continue
        q = cast("Mapping[str, Any]", search)
        query = q.get("query")
        if not isinstance(query, str):
            continue
        records: list[JsonObject] = []
        times: list[datetime] = []
        for line in _list(q.get("lines"))[:MAX_LOG_LINES]:
            if not isinstance(line, Mapping):
                continue
            entry = cast("Mapping[str, Any]", line)
            at = _ts(entry.get("ts")) or window.end
            times.append(at)
            records.append(
                {
                    "kind": "log_line",
                    "timestamp": _iso(at),
                    "message": str(entry.get("message", "")),
                    "index": IMPORTED_SOURCE,
                    "document_id": None,
                    "fields": _str_map(entry.get("fields")),
                    "truncated": False,
                }
            )
        start, end = window.widen(times)
        args = {
            "dataSource": IMPORTED_SOURCE,
            "indexPattern": f"{IMPORTED_SOURCE}-*",
            "query": query[:4000],
            "start": _iso(start),
            "end": _iso(end),
            "size": max(1, min(MAX_LOG_LINES, len(records))),
        }
        out.append(
            (
                "LOGS",
                _item(
                    "",
                    "LOGS",
                    "logs.search",
                    args,
                    records,
                    start,
                    end,
                    f"imported: {len(records)} log lines",
                ),
            )
        )
    return out


def _namespace(incident: RedactedIncident) -> str:
    ns = _str_map(incident.alert_pattern.get("labels")).get("namespace", "")
    return ns if _K8S_NAME.match(ns) else "default"


def _events(
    snapshot: Mapping[str, Any], window: _Window, incident: RedactedIncident
) -> list[tuple[str, JsonObject]]:
    events = [
        cast("Mapping[str, Any]", e)
        for e in _list(snapshot.get("k8sEvents"))
        if isinstance(e, Mapping)
    ]
    if not events:
        return []
    namespace = _namespace(incident)
    records: list[JsonObject] = []
    times: list[datetime] = []
    for event in events:
        at = _ts(event.get("ts"))
        if at is not None:
            times.append(at)
        stamp = _iso(at) if at is not None else None
        records.append(
            {
                "kind": "k8s_event",
                "namespace": namespace,
                "type": str(event.get("type", "")),
                "reason": str(event.get("reason", "")),
                "message": str(event.get("message", "")),
                "involved_object": str(event.get("object", "")),
                "count": 1,
                "first_timestamp": stamp,
                "last_timestamp": stamp,
                "truncated": False,
            }
        )
    start, end = window.widen(times)
    args = {
        "cluster": IMPORTED_SOURCE,
        "namespace": namespace,
        "start": _iso(start),
        "end": _iso(end),
    }
    return [
        (
            "KUBERNETES",
            _item(
                "",
                "KUBERNETES",
                "k8s.events",
                args,
                records,
                start,
                end,
                f"imported: {len(records)} Kubernetes events",
            ),
        )
    ]


def _commits(snapshot: Mapping[str, Any], window: _Window) -> list[tuple[str, JsonObject]]:
    records: list[JsonObject] = []
    times: list[datetime] = []
    for change in _list(snapshot.get("changes")):
        if not isinstance(change, Mapping):
            continue
        c = cast("Mapping[str, Any]", change)
        ref, at = c.get("ref"), _ts(c.get("ts"))
        if c.get("kind") != "COMMIT" or not isinstance(ref, str) or not _SHA.match(ref):
            continue
        if at is None:
            continue
        times.append(at)
        records.append(
            {
                "kind": "commit",
                "sha": ref,
                "author": "unknown",
                "committed_at": _iso(at),
                "title": str(c.get("title", "")),
                "files_changed": 0,
                "insertions": 0,
                "deletions": 0,
                "link": None,
                "truncated": False,
            }
        )
    if not records:
        return []
    start, end = window.widen(times)
    args = {"repo": IMPORTED_SOURCE, "since": _iso(start), "until": _iso(end)}
    return [
        (
            "GIT",
            _item(
                "",
                "GIT",
                "git.recent_changes",
                args,
                records,
                start,
                end,
                f"imported: {len(records)} commits",
            ),
        )
    ]


def evidence_fixture(
    incident: RedactedIncident, incident_id: UUID
) -> tuple[Replayability, JsonObject | None]:
    """The replayability and evidence fixture of the incident's benchmark case."""
    snapshot = incident.evidence_snapshot
    if snapshot is None:
        return Replayability.LABEL_ONLY, None
    window = _Window(incident)
    parts = [
        *_metrics(snapshot, window),
        *_logs(snapshot, window),
        *_events(snapshot, window, incident),
        *_commits(snapshot, window),
    ]
    items: list[JsonObject] = []
    for number, (_, item) in enumerate(parts, start=1):
        items.append({**item, "label": f"E{number}"})
    if not any(item["status"] == "OK" for item in items):
        return Replayability.LABEL_ONLY, None
    return Replayability.REPLAYABLE, {
        "format": EVIDENCE_FIXTURE_FORMAT,
        "historicalIncidentId": str(incident_id),
        "items": items,
    }
