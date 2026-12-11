"""Deterministic, bounded summaries of connector results (research R1 GATHER).

The model never sees raw results: each evidence item is summarised by fixed rules (row/line caps,
top series with min/max/last and the largest step change, error-signature clusters of log lines,
the latest events/rollouts/commits) into at most ``max_chars`` characters. The records are already
redacted by the ``RedactingConnector``; the summary is stored as ``EvidenceItem.result_summary``
and the capped records as ``result_body``.
"""

import hashlib
import json
from collections.abc import Sequence
from datetime import datetime

from roottrail_connectors.spi import (
    Commit,
    ConnectorResult,
    K8sEvent,
    LogLine,
    ResultRecord,
    Rollout,
    Series,
    WorkloadState,
)
from roottrail_investigation.pipeline.log_signatures import cluster_log_lines

__all__ = ["result_body", "summarise_result"]

_MAX_SERIES = 8
_MAX_EVENTS = 12
_MAX_ROLLOUTS = 6
_MAX_COMMITS = 10
_MAX_WORKLOADS = 6
_MAX_SIGNATURES = 8
_MAX_LABELS = 6


def _t(value: datetime | None) -> str:
    return "-" if value is None else value.strftime("%Y-%m-%dT%H:%M:%SZ")


def _num(value: float) -> str:
    return f"{value:.4g}"


def _labels(labels: dict[str, str]) -> str:
    items = sorted(labels.items())[:_MAX_LABELS]
    more = "" if len(labels) <= _MAX_LABELS else ",…"
    return "{" + ",".join(f"{k}={v[:60]}" for k, v in items) + more + "}"


def _series_lines(series: Sequence[Series]) -> list[str]:
    def spread(s: Series) -> float:
        values = [p.value for p in s.points]
        return (max(values) - min(values)) if values else 0.0

    ranked = sorted(series, key=spread, reverse=True)
    lines = [f"{len(series)} series (top {min(len(series), _MAX_SERIES)} by change):"]
    for s in ranked[:_MAX_SERIES]:
        if not s.points:
            lines.append(f"- {_labels(s.labels)}: no points")
            continue
        values = [p.value for p in s.points]
        jump_at, jump = s.points[0].timestamp, 0.0
        for prev, cur in zip(s.points, s.points[1:], strict=False):
            if abs(cur.value - prev.value) > abs(jump):
                jump_at, jump = cur.timestamp, cur.value - prev.value
        lines.append(
            f"- {_labels(s.labels)}: n={len(values)} min={_num(min(values))}"
            f" max={_num(max(values))} first={_num(values[0])} last={_num(values[-1])}"
            f" largest_step={_num(jump)} at {_t(jump_at)}"
        )
    return lines


def _log_lines(lines: Sequence[LogLine]) -> list[str]:
    clusters = cluster_log_lines(lines, limit=_MAX_SIGNATURES)
    out = [f"{len(lines)} log lines, {len(clusters)} top signatures:"]
    out.extend(
        f"- x{c.count} [{_t(c.first_seen)} .. {_t(c.last_seen)}] {c.signature[:200]}"
        for c in clusters
    )
    return out


def _event_time(event: K8sEvent) -> float:
    at = event.last_timestamp or event.first_timestamp
    return at.timestamp() if at is not None else 0.0


def _event_lines(events: Sequence[K8sEvent]) -> list[str]:
    ordered = sorted(events, key=_event_time)
    out = [f"{len(events)} events (latest {min(len(events), _MAX_EVENTS)}):"]
    out.extend(
        f"- {_t(e.last_timestamp or e.first_timestamp)} {e.type} {e.reason}"
        f" {e.involved_object[:80]} x{e.count}: {e.message[:200]}"
        for e in ordered[-_MAX_EVENTS:]
    )
    return out


def _workload_lines(workloads: Sequence[WorkloadState]) -> list[str]:
    out = [f"{len(workloads)} workloads:"]
    out.extend(
        f"- {w.workload_kind}/{w.name} ns={w.namespace} ready={w.replicas_ready}/"
        f"{w.replicas_desired} restarts={w.restarts} images={','.join(w.images)[:200]}"
        f" node={w.node or '-'} conditions=[{_conditions(w)[:200]}]"
        for w in workloads[:_MAX_WORKLOADS]
    )
    return out


def _conditions(workload: WorkloadState) -> str:
    return ", ".join(
        f"{c.type}={c.status}{'(' + c.reason + ')' if c.reason else ''}"
        for c in workload.conditions
    )


def _rollout_lines(rollouts: Sequence[Rollout]) -> list[str]:
    ordered = sorted(rollouts, key=lambda r: r.created_at)
    out = [f"{len(rollouts)} rollout revisions (latest {min(len(rollouts), _MAX_ROLLOUTS)}):"]
    out.extend(
        f"- {_t(r.created_at)} {r.deployment} rev {r.revision} images="
        f"{','.join(r.images)[:200]} cause={(r.change_cause or '-')[:200]}"
        for r in ordered[-_MAX_ROLLOUTS:]
    )
    return out


def _commit_lines(commits: Sequence[Commit]) -> list[str]:
    ordered = sorted(commits, key=lambda c: c.committed_at)
    out = [f"{len(commits)} commits (latest {min(len(commits), _MAX_COMMITS)}):"]
    out.extend(
        f"- {_t(c.committed_at)} {c.sha[:12]} by {c.author[:40]} files={c.files_changed}"
        f" +{c.insertions}/-{c.deletions}: {c.title[:200]}"
        for c in ordered[-_MAX_COMMITS:]
    )
    return out


def _of[R](records: Sequence[ResultRecord], kind: type[R]) -> list[R]:
    return [r for r in records if isinstance(r, kind)]


def summarise_result(result: ConnectorResult, max_chars: int) -> str:
    """A bounded, deterministic text summary of a (redacted) connector result."""
    records = result.records
    lines: list[str] = []
    if not records:
        lines.append("no data returned (EMPTY)")
    for kind, render in (
        (Series, _series_lines),
        (LogLine, _log_lines),
        (K8sEvent, _event_lines),
        (WorkloadState, _workload_lines),
        (Rollout, _rollout_lines),
        (Commit, _commit_lines),
    ):
        found = _of(records, kind)
        if found:
            lines.extend(render(found))  # pyright: ignore[reportArgumentType]
    if result.next_page_token is not None or any(r.truncated for r in records):
        lines.append("(result truncated by the record caps)")
    text = "\n".join(lines)
    return text if len(text) <= max_chars else text[: max_chars - 12] + "\n…[capped]"


def result_body(result: ConnectorResult, max_bytes: int) -> tuple[str, str, bool]:
    """(capped JSON body, sha256 of the full body, truncated?) for ``EvidenceItem.result_body``."""
    full = json.dumps(
        [r.model_dump(mode="json") for r in result.records], sort_keys=True, separators=(",", ":")
    )
    digest = hashlib.sha256(full.encode()).hexdigest()
    encoded = full.encode()
    if len(encoded) <= max_bytes:
        return full, digest, False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), digest, True
