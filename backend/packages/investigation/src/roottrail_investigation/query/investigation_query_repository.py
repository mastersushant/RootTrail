"""`InvestigationQueryRepository`: the investigation list, detail, trace and evidence (US2, T124).

Read-only SQL as `roottrail_app`. The views are plain JSON objects in the shapes of
contracts/openapi.yaml (`InvestigationSummary`, `InvestigationDetail` without `alerts`, `TraceStep`,
`EvidenceItem`); the HTTP layer adds access checks and errors.

- **List** (FR-024): newest first by `startedAt`, which is `started_at`, or `group_opened_at` for an
  investigation that never started (queued, `NOT_INVESTIGATED`); keyset pagination on
  (`startedAt`, `id`) with an opaque cursor (index `investigation_listed_idx`, revision 0008).
  Filters: service keys, statuses, outcomes, grades, `from` (inclusive) / `to` (exclusive) on
  `startedAt`. Callers see only the services of their `ServiceScope` (`ServiceAccessPolicy` port).
  `grade` is the verdict of the latest grade row that has one (FR-030; usefulness-only rows are
  skipped), `UNGRADED` without one; the `grade` filter matches it. A purged investigation shows no
  grade and matches no grade filter.
- **Tombstones** (data-model `Investigation.purged_at`): a purged investigation keeps only ids,
  service, timestamps, outcome and the KPI fields (acknowledgement, time to RCA). Its views carry no
  alert, hypothesis, RCA, delivery, budget or limitation content even if such rows still exist, and
  the trace and evidence are not served (`InvestigationLocation.purged`).
- **Trace** (FR-025): one page of steps in `seq` order with `chainVerified` from
  `ChainVerifier.verify_page`: the page must continue the hash chain from the stored step just
  before `afterSeq` (research R10), so a later page cannot verify on its own across a broken
  boundary.
"""

import base64
import binascii
import json
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, cast
from uuid import UUID

from pydantic import ValidationError
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_domain.model import ServiceScope, Usage
from roottrail_safety.trace import ChainVerifier, TraceStep, TraceStepStore

__all__ = [
    "InvalidCursorError",
    "InvestigationFilters",
    "InvestigationLocation",
    "InvestigationPage",
    "InvestigationQueryRepository",
    "InvestigationView",
    "QueueView",
    "TracePage",
]

UNGRADED: Final = "UNGRADED"
_LISTED_AT: Final = "coalesce(i.started_at, i.group_opened_at)"

_SELECT: Final = f"""
SELECT i.id, i.service_id, s.key AS service, s.posting_mode, i.status, i.not_investigated_reason,
       i.outcome, i.verification_status, {_LISTED_AT} AS listed_at, i.first_alert_at,
       i.completed_at, i.purged_at, i.acknowledged_at, i.ack_source, i.budget_snapshot, i.usage,
       i.exhausted_limit, i.limitations, i.auto_resolved, i.otel_trace_id, s.owning_groups,
       gr.verdict AS grade_verdict,
       pa.name AS primary_alert, pa.severity, pa.alert_count,
       h.claim AS top_claim, h.score_adjusted, h.confidence_band,
       d.status AS delivery_status, d.posting_mode_at_delivery, dd.first_delivered_at,
       CASE WHEN i.status = 'QUEUED' THEN (
           SELECT count(*) + 1 FROM roottrail.investigation q
            WHERE q.status = 'QUEUED'
              AND (q.severity_rank, q.first_alert_at, q.id)
                  < (i.severity_rank, i.first_alert_at, i.id)
       ) END AS queue_position
  FROM roottrail.investigation i
  JOIN roottrail.service s ON s.id = i.service_id
  LEFT JOIN LATERAL (
      SELECT a.name, a.severity, count(*) OVER () AS alert_count
        FROM roottrail.alert a WHERE a.investigation_id = i.id
       ORDER BY (a.membership = 'PRIMARY') DESC NULLS LAST, a.severity_rank, a.first_received_at
       LIMIT 1
  ) pa ON true
  LEFT JOIN LATERAL (
      SELECT x.claim, x.score_adjusted, x.confidence_band
        FROM roottrail.hypothesis x
       WHERE x.investigation_id = i.id AND x.verifier_verdict <> 'REFUTED'
         AND x.rca_version = (
             SELECT max(y.rca_version) FROM roottrail.hypothesis y WHERE y.investigation_id = i.id
         )
       ORDER BY x.rank LIMIT 1
  ) h ON true
  LEFT JOIN LATERAL (
      SELECT da.status, da.posting_mode_at_delivery FROM roottrail.delivery_attempt da
       WHERE da.investigation_id = i.id ORDER BY da.created_at DESC, da.attempt_no DESC LIMIT 1
  ) d ON true
  LEFT JOIN LATERAL (
      SELECT min(dl.delivered_at) AS first_delivered_at FROM roottrail.delivery_attempt dl
       WHERE dl.investigation_id = i.id AND dl.status = 'DELIVERED'
  ) dd ON true
  LEFT JOIN LATERAL (
      SELECT g.verdict FROM roottrail.grade g
       WHERE g.investigation_id = i.id AND g.verdict IS NOT NULL
       ORDER BY g.created_at DESC, g.id DESC LIMIT 1
  ) gr ON true
"""  # noqa: S608 - constant SQL

_LOCATE: Final = text("SELECT service_id, purged_at FROM roottrail.investigation WHERE id = :id")
_LATEST_RCA: Final = text(
    "SELECT version, outcome, rendered_json FROM roottrail.rca_report "
    "WHERE investigation_id = :id ORDER BY version DESC LIMIT 1"
)
_DELIVERIES: Final = text(
    "SELECT attempt_no, status, channel_type, created_at, delivered_at, error "
    "FROM roottrail.delivery_attempt WHERE investigation_id = :id "
    "ORDER BY created_at, attempt_no"
)
_EVIDENCE: Final = text(
    "SELECT e.label, e.source_kind, ds.connection_ref, e.query, e.time_from, e.time_to, e.status, "
    "e.result_summary, e.result_body, e.source_link, e.redaction_counts, e.injection_suspected "
    "FROM roottrail.evidence_item e "
    "LEFT JOIN roottrail.service_data_source ds ON ds.id = e.data_source_id "
    "WHERE e.investigation_id = :id AND e.label = :label LIMIT 1"
)
_EVIDENCE_LABELS: Final = text(
    "SELECT id, label FROM roottrail.evidence_item WHERE investigation_id = :id AND id = ANY(:ids)"
)


class InvalidCursorError(ValueError):
    """The list cursor is not one this repository issued."""


@dataclass(frozen=True, slots=True)
class InvestigationFilters:
    """FR-024 filters; empty collections and `None` mean "no filter"."""

    service_keys: Sequence[str] = ()
    statuses: Sequence[str] = ()
    outcomes: Sequence[str] = ()
    grades: Sequence[str] = ()
    started_from: datetime | None = None
    started_to: datetime | None = None


@dataclass(frozen=True, slots=True)
class InvestigationPage:
    items: list[dict[str, Any]]
    next_cursor: str | None


@dataclass(frozen=True, slots=True)
class QueueView:
    """`GET /api/v1/queue` (T161): `RUNNING`/`REPORTING` and `QUEUED` summaries, each in claim
    order (severity, then age; the queue's own order, R12)."""

    running: list[dict[str, Any]]
    queued: list[dict[str, Any]]


@dataclass(frozen=True, slots=True)
class InvestigationLocation:
    service_id: UUID
    purged: bool


@dataclass(frozen=True, slots=True)
class InvestigationView:
    """`InvestigationDetail` without `alerts` (added by the caller unless `purged`)."""

    service_id: UUID
    purged: bool
    body: dict[str, Any] = field(default_factory=dict[str, Any])
    status: str = ""
    owning_groups: frozenset[str] = frozenset()
    """The service's owning groups, for the caller's `gradable` flag (not part of `body`)."""


@dataclass(frozen=True, slots=True)
class TracePage:
    steps: list[dict[str, Any]]
    chain_verified: bool
    next_after_seq: int | None


def encode_cursor(listed_at: datetime, investigation_id: UUID) -> str:
    raw = f"{listed_at.isoformat()}|{investigation_id}".encode()
    return base64.urlsafe_b64encode(raw).decode().rstrip("=")


def decode_cursor(cursor: str) -> tuple[datetime, UUID]:
    try:
        raw = base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)).decode()
        at, _, investigation_id = raw.partition("|")
        listed_at = datetime.fromisoformat(at)
        if listed_at.tzinfo is None:
            raise ValueError
        return listed_at, UUID(investigation_id)
    except (ValueError, UnicodeDecodeError, binascii.Error):
        raise InvalidCursorError from None


class InvestigationQueryRepository:
    """Reads investigations and their trace and evidence (never writes)."""

    def __init__(self, engine: AsyncEngine) -> None:
        self._engine = engine
        self._sessions = async_sessionmaker[AsyncSession](engine, expire_on_commit=False)

    async def page(
        self,
        scope: ServiceScope,
        filters: InvestigationFilters,
        *,
        cursor: str | None = None,
        limit: int = 50,
    ) -> InvestigationPage:
        if not scope.all_services and not scope.service_ids:
            return InvestigationPage(items=[], next_cursor=None)
        where, params = _where(scope, filters)
        if cursor is not None:
            at, investigation_id = decode_cursor(cursor)
            where.append(f"({_LISTED_AT}, i.id) < (:cursor_at, :cursor_id)")
            params["cursor_at"], params["cursor_id"] = at, investigation_id
        statement = _SELECT
        if where:
            statement += " WHERE " + " AND ".join(where)
        statement += f" ORDER BY {_LISTED_AT} DESC, i.id DESC LIMIT :limit"
        params["limit"] = limit + 1
        async with self._engine.connect() as conn:
            rows = (await conn.execute(text(statement), params)).mappings().all()
        page = rows[:limit]
        next_cursor = None
        if len(rows) > limit:
            next_cursor = encode_cursor(page[-1]["listed_at"], page[-1]["id"])
        return InvestigationPage(items=[_summary(row) for row in page], next_cursor=next_cursor)

    async def queue(self, scope: ServiceScope, *, limit: int = 500) -> QueueView:
        """Running and queued investigations of the caller's services in claim order (at most
        `limit` of each). `queuePosition` counts the whole queue, as in the list."""
        if not scope.all_services and not scope.service_ids:
            return QueueView(running=[], queued=[])
        where, params = _where(scope, InvestigationFilters())
        params["limit"] = limit
        lists: dict[str, list[dict[str, Any]]] = {}
        async with self._engine.connect() as conn:
            for name, statuses in (("running", ["RUNNING", "REPORTING"]), ("queued", ["QUEUED"])):
                statement = (
                    _SELECT
                    + " WHERE "
                    + " AND ".join([*where, "i.status = ANY(:statuses)"])
                    + " ORDER BY i.severity_rank, i.first_alert_at, i.id LIMIT :limit"
                )
                rows = (
                    (await conn.execute(text(statement), {**params, "statuses": statuses}))
                    .mappings()
                    .all()
                )
                lists[name] = [_summary(row) for row in rows]
        return QueueView(running=lists["running"], queued=lists["queued"])

    async def locate(self, investigation_id: UUID) -> InvestigationLocation | None:
        async with self._engine.connect() as conn:
            row = (await conn.execute(_LOCATE, {"id": investigation_id})).mappings().first()
        if row is None:
            return None
        return InvestigationLocation(row["service_id"], row["purged_at"] is not None)

    async def detail(self, investigation_id: UUID) -> InvestigationView | None:
        async with self._engine.connect() as conn:
            row = (
                (await conn.execute(text(_SELECT + " WHERE i.id = :id"), {"id": investigation_id}))
                .mappings()
                .first()
            )
            if row is None:
                return None
            body = _summary(row)
            purged = row["purged_at"] is not None
            if not purged:
                rca = (await conn.execute(_LATEST_RCA, {"id": investigation_id})).mappings().first()
                deliveries = (
                    (await conn.execute(_DELIVERIES, {"id": investigation_id})).mappings().all()
                )
                body.update(_detail(row, rca, deliveries))
        return InvestigationView(
            row["service_id"],
            purged,
            body,
            status=str(row["status"]),
            owning_groups=frozenset(row["owning_groups"] or ()),
        )

    async def trace_page(self, investigation_id: UUID, *, after_seq: int, limit: int) -> TracePage:
        async with self._sessions() as session:
            steps = await TraceStepStore.load_page(
                session, investigation_id, after_seq=after_seq, limit=limit + 1
            )
            anchor = (
                await TraceStepStore.load_step(session, investigation_id, after_seq)
                if after_seq > 0
                else None
            )
            page = steps[:limit]
            evidence_ids = [s.evidence_id for s in page if s.evidence_id is not None]
            labels: dict[UUID, str] = {}
            if evidence_ids:
                result = await session.execute(
                    _EVIDENCE_LABELS, {"id": investigation_id, "ids": evidence_ids}
                )
                labels = {row[0]: str(row[1]) for row in result}
        report = ChainVerifier.verify_page(page, after_seq=after_seq, anchor=anchor)
        return TracePage(
            steps=[_step(s, labels) for s in page],
            chain_verified=report.ok,
            next_after_seq=page[-1].seq if len(steps) > limit else None,
        )

    async def evidence(self, investigation_id: UUID, label: str) -> dict[str, Any] | None:
        async with self._engine.connect() as conn:
            result = await conn.execute(_EVIDENCE, {"id": investigation_id, "label": label})
            row = result.mappings().first()
        return None if row is None else _evidence(row)


def _where(scope: ServiceScope, filters: InvestigationFilters) -> tuple[list[str], dict[str, Any]]:
    where: list[str] = []
    params: dict[str, Any] = {}
    if not scope.all_services:
        where.append("i.service_id = ANY(:ids)")
        params["ids"] = list(scope.service_ids)
    if filters.service_keys:
        where.append("s.key = ANY(:keys)")
        params["keys"] = list(filters.service_keys)
    if filters.statuses:
        where.append("i.status = ANY(:statuses)")
        params["statuses"] = list(filters.statuses)
    if filters.outcomes:
        where.append("i.outcome = ANY(:outcomes)")
        params["outcomes"] = list(filters.outcomes)
    if filters.grades:
        verdicts = [g for g in filters.grades if g != UNGRADED]
        matches: list[str] = []
        if verdicts:
            matches.append("gr.verdict = ANY(:grade_verdicts)")
            params["grade_verdicts"] = verdicts
        if UNGRADED in filters.grades:
            matches.append("gr.verdict IS NULL")
        where.append(f"(i.purged_at IS NULL AND ({' OR '.join(matches)}))")
    if filters.started_from is not None:
        where.append(f"{_LISTED_AT} >= :started_from")
        params["started_from"] = filters.started_from
    if filters.started_to is not None:
        where.append(f"{_LISTED_AT} < :started_to")
        params["started_to"] = filters.started_to
    return where, params


def _iso(value: object) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else None


def _float(value: object) -> float | None:
    return float(cast("Any", value)) if value is not None else None


def _summary(row: Mapping[Any, Any]) -> dict[str, Any]:
    """`InvestigationSummary`; a purged investigation keeps only its tombstone fields."""
    first_delivered: datetime | None = row["first_delivered_at"]
    out: dict[str, Any] = {
        "id": str(row["id"]),
        "service": row["service"],
        "status": row["status"],
        "notInvestigatedReason": row["not_investigated_reason"],
        "outcome": row["outcome"],
        "verificationStatus": row["verification_status"],
        "startedAt": _iso(row["listed_at"]),
        "completedAt": _iso(row["completed_at"]),
        "purgedAt": _iso(row["purged_at"]),
        "timeToRcaSeconds": (
            max(0, int((first_delivered - row["first_alert_at"]).total_seconds()))
            if first_delivered is not None
            else None
        ),
        "acknowledgedAt": _iso(row["acknowledged_at"]),
        "ackSource": row["ack_source"],
        "topHypothesis": None,
        "confidence": None,
        "confidenceBand": None,
        "queuePosition": None,
    }
    if row["purged_at"] is not None:
        return out
    out.update(
        {
            "alertCount": int(row["alert_count"] or 0),
            "topHypothesis": row["top_claim"],
            "confidence": _float(row["score_adjusted"]),
            "confidenceBand": row["confidence_band"],
            "grade": row["grade_verdict"] or UNGRADED,
            "deliveryStatus": row["delivery_status"] or "NOT_STARTED",
            "queuePosition": (
                int(row["queue_position"]) if row["queue_position"] is not None else None
            ),
        }
    )
    if row["primary_alert"] is not None:
        out["primaryAlert"] = row["primary_alert"]
    if row["severity"] is not None:
        out["severity"] = row["severity"]
    return out


def _mapping(value: object) -> Mapping[str, Any]:
    return cast("Mapping[str, Any]", value) if isinstance(value, Mapping) else {}


def _items(value: object) -> list[Mapping[str, Any]]:
    if not isinstance(value, list):
        return []
    return [
        cast("Mapping[str, Any]", v) for v in cast("list[object]", value) if isinstance(v, Mapping)
    ]


def _strings(value: object) -> list[str]:
    if not isinstance(value, list):
        return []
    return [str(v) for v in cast("list[object]", value) if v is not None]


def _pick_str(source: Mapping[str, Any], keys: Sequence[str]) -> dict[str, Any]:
    return {k: source[k] for k in keys if isinstance(source.get(k), str)}


def _detail(
    row: Mapping[Any, Any],
    rca: Mapping[Any, Any] | None,
    deliveries: Sequence[Mapping[Any, Any]],
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "budget": _budget(row),
        "limitations": [
            _pick_str(lim, ("source", "problem", "impact")) for lim in _items(row["limitations"])
        ],
        "autoResolved": bool(row["auto_resolved"]),
        "postingMode": row["posting_mode_at_delivery"] or row["posting_mode"],
        "deliveries": [
            {
                "attempt": int(d["attempt_no"]),
                "status": d["status"],
                "channel": d["channel_type"],
                "at": _iso(d["delivered_at"] or d["created_at"]),
                "error": d["error"],
            }
            for d in deliveries
        ],
        "otelTraceId": row["otel_trace_id"],
    }
    if rca is not None:
        out["rca"] = _rca(rca)
    return out


def _budget(row: Mapping[Any, Any]) -> dict[str, Any]:
    snapshot = _mapping(row["budget_snapshot"])
    limits: dict[str, Any] = {}
    for key, name, factor in (
        ("wallClockS", "wallClockMs", 1000),
        ("maxTokens", "tokens", 1),
        ("maxToolCalls", "toolCalls", 1),
        ("maxRounds", "rounds", 1),
    ):
        value = snapshot.get(key)
        if isinstance(value, int) and not isinstance(value, bool):
            limits[name] = value * factor
    try:
        usage = Usage.model_validate(_mapping(row["usage"]))
    except ValidationError:
        usage = Usage()
    return {
        "limits": limits,
        "used": {
            "wallClockMs": usage.wall_clock_ms,
            "tokens": usage.tokens_in + usage.tokens_out,
            "toolCalls": usage.tool_calls,
            "rounds": usage.rounds,
            "costUnits": float(usage.cost_units),
        },
        "exhaustedLimit": row["exhausted_limit"],
    }


def _rca(rca: Mapping[Any, Any]) -> dict[str, Any]:
    report = _mapping(rca["rendered_json"])
    return {
        "version": int(rca["version"]),
        "outcome": rca["outcome"],
        "summary": str(report.get("summary") or ""),
        "hypotheses": [_hypothesis(h) for h in _items(report.get("hypotheses"))],
        "similarIncidents": [_similar(s) for s in _items(report.get("similarIncidents"))],
        "sourcesChecked": _strings(report.get("sourcesChecked")),
        "manualNextSteps": _strings(report.get("manualNextSteps")),
    }


def _hypothesis(h: Mapping[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "rank": int(h.get("rank") or 0),
        "claim": str(h.get("claim") or ""),
        "confidence": float(h.get("confidence") or 0.0),
        "confidenceBand": str(h.get("confidenceBand") or "LOW"),
        "citations": [
            {
                **_pick_str(c, ("evidenceLabel", "role")),
                **_pick_str(c, ("sourceLink",)),
            }
            for c in _items(h.get("citations"))
        ],
        "nextSteps": _strings(h.get("nextSteps")),
    }
    out.update(_pick_str(h, ("mechanism", "category", "verifierVerdict", "verifierNotes")))
    return out


def _similar(s: Mapping[str, Any]) -> dict[str, Any]:
    out = _pick_str(
        s,
        (
            "memoryEntryId",
            "provenance",
            "reference",
            "title",
            "occurredAt",
            "rootCause",
            "link",
            "disposition",
            "postmortemLink",
        ),
    )
    similarity = s.get("similarity")
    valid = isinstance(similarity, int | float) and not isinstance(similarity, bool)
    out["similarity"] = float(cast("float", similarity)) if valid else 0.0
    out.setdefault("memoryEntryId", "")
    out.setdefault("disposition", "NOT_ASSESSED")
    features = s.get("matchingFeatures")
    if isinstance(features, Mapping):
        pairs = cast("Mapping[object, object]", features).items()
        out["matchingFeatures"] = [f"{k}: {v}" for k, v in pairs]
    else:
        out["matchingFeatures"] = _strings(features)
    rerank = s.get("rerankScore")
    if isinstance(rerank, int | float) and not isinstance(rerank, bool):
        out["rerankScore"] = float(rerank)
    out.setdefault("postmortemLink", None)
    out["hasPostmortemText"] = s.get("hasPostmortemText") is True
    return out


def _step(step: TraceStep, labels: Mapping[UUID, str]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "seq": step.seq,
        "at": step.created_at.isoformat(),
        "phase": step.phase.value,
        "type": step.type.value,
        "actor": step.actor,
        "model": step.model_name,
        "promptTemplateId": step.prompt_template_id,
        "content": dict(step.content),
        "tokensIn": step.tokens_in,
        "tokensOut": step.tokens_out,
        "toolCalls": step.tool_calls,
        "evidenceLabel": labels.get(step.evidence_id) if step.evidence_id else None,
        "hash": step.hash,
    }
    if step.duration_ms is not None:
        out["durationMs"] = step.duration_ms
    return out


def _body(value: object) -> object:
    if not isinstance(value, str):
        return value
    try:
        return json.loads(value)
    except ValueError:
        return value


def _evidence(row: Mapping[Any, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "label": row["label"],
        "sourceKind": row["source_kind"],
        "query": dict(_mapping(row["query"])),
        "status": row["status"],
        "summary": row["result_summary"] or "",
        "redactionCounts": {str(k): int(v) for k, v in _mapping(row["redaction_counts"]).items()},
        "injectionSuspected": bool(row["injection_suspected"]),
    }
    if row["connection_ref"] is not None:
        out["dataSource"] = row["connection_ref"]
    if row["time_from"] is not None:
        out["timeFrom"] = _iso(row["time_from"])
    if row["time_to"] is not None:
        out["timeTo"] = _iso(row["time_to"])
    if row["result_body"] is not None:
        out["body"] = _body(row["result_body"])
    if row["source_link"]:
        out["sourceLink"] = row["source_link"]
    return out
