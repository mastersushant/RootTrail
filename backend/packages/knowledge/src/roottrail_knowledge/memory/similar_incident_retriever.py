"""Similar-incident retrieval (research R8, R22; FR-015, FR-042, FR-043, US6).

`SimilarIncidentRetriever` implements `roottrail_domain.ports.SimilarIncidentFinder` for the
CONTEXT phase. It runs in `roottrail-worker` (and in eval replay), never in `roottrail-api`: it
embeds the query (plan P15).

1. Guards: a service the kill switch blocks gets no leads and no embedding call; the query
   signature is redacted (scope = the investigation) before it leaves the process.
2. Hybrid retrieval: the canonical signature of the alert group (`canonical_signature`, the same
   format as the memory entries) is embedded. The top `candidates` (20) entries of the service
   are then read by pgvector cosine distance (`<=>`), with the same `embedding_model` only (mixed
   embedding spaces are never compared).
3. Deterministic re-score: cosine similarity plus alert-name overlap (Jaccard), category
   agreement among the candidates, shared key labels and recency (half-life 180 days); keep the
   best `limit` (the pipeline asks for 3). Each lead carries its matching features (FR-015).

What is retrievable (FR-042, Principle V): by default only `status = 'ACTIVE'` entries with a
known cause (provenance `GRADED_INVESTIGATION` or `IMPORTED`), read through the partial HNSW index
of revision 0009. `PENDING`, `REJECTED` and `SUPERSEDED` entries are never returned, even when they
are the closest match.

Benchmark replay (R22) passes a `ReplayMemoryView`:

- leave-one-out: entries derived from the replayed case (same `investigation_id` or
  `historical_incident_id`) are excluded, so an entry cannot score its own incident;
- candidate view (`include_batch_id`): the `ACTIVE` entries plus the embedded `PENDING` entries of
  that one promotion batch, without the `ACTIVE` entries a batch entry supersedes. This view is
  used only by the memory-promotion replay; the pipeline always uses the baseline view.

Retrieval is a source of leads, not of evidence: a failure (model unavailable, database error) is
logged and yields no leads, and the investigation goes on.
"""

import asyncio
import logging
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Final, Literal, Protocol, cast
from uuid import UUID

from pgvector.sqlalchemy import VECTOR
from sqlalchemy import TextClause, bindparam, text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_domain.clock import Clock
from roottrail_domain.model import RootCauseCategory, SimilarIncidentLead, SimilarIncidentQuery
from roottrail_knowledge.memory.entry_builder import KEY_LABELS
from roottrail_knowledge.memory.signature import SignatureParts, canonical_signature
from roottrail_llm.messages import EmbeddingReply
from roottrail_safety.redaction import Redactor

__all__ = [
    "DEFAULT_CANDIDATES",
    "MemoryCandidate",
    "ReplayMemoryView",
    "SimilarIncidentRetriever",
    "rescore",
]

DEFAULT_CANDIDATES: Final = 20
"""Top-k by cosine before the re-score (R8)."""
RECENCY_HALF_LIFE_DAYS: Final = 180.0
EF_SEARCH: Final = 200
"""`hnsw.ef_search` for the query: the service filter is applied after the index scan, so the
scan looks further than the default 40 to still find `candidates` rows of the service."""
SUMMARY_FIELD_MAX: Final = 800
POSTMORTEM_TEXT_MAX: Final = 3_000
"""Postmortem text offered with a lead (the data channel is shared with the evidence)."""

_W_COSINE: Final = 0.55
_W_ALERTS: Final = 0.25
_W_CATEGORY: Final = 0.10
_W_LABELS: Final = 0.05
_W_RECENCY: Final = 0.05

_log: Final = logging.getLogger(__name__)


class Embedder(Protocol):
    """The `EmbeddingGateway` surface the retriever uses."""

    async def embed(
        self, texts: Sequence[str], *, timeout_s: float | None = None
    ) -> EmbeddingReply: ...


class KillSwitchView(Protocol):
    def is_blocked(self, service_id: UUID | None = None) -> bool: ...


@dataclass(frozen=True, slots=True)
class ReplayMemoryView:
    """Which memory a retrieval may read (benchmark replay, R22). The default is production's."""

    include_batch_id: UUID | None = None
    """Candidate view: also the embedded `PENDING` entries of this promotion batch; `ACTIVE`
    entries superseded by one of them are left out."""
    exclude_investigation_ids: frozenset[UUID] = frozenset()
    exclude_historical_incident_ids: frozenset[UUID] = frozenset()


@dataclass(frozen=True, slots=True)
class MemoryCandidate:
    """One entry read by cosine (already redacted at write time)."""

    id: UUID
    provenance: Literal["GRADED_INVESTIGATION", "IMPORTED"]
    similarity: float
    occurred_at: datetime
    alert_names: frozenset[str] = frozenset()
    labels: Mapping[str, str] = field(default_factory=dict[str, str])
    category: RootCauseCategory | None = None
    investigation_id: UUID | None = None
    root_cause: str | None = None
    symptoms: str | None = None
    resolution: str | None = None
    source_ref: str | None = None
    postmortem_url: str | None = None
    postmortem_text: str | None = None
    title: str | None = None
    source_id: str | None = None
    links: Sequence[Mapping[str, Any]] = ()


@dataclass(frozen=True, slots=True)
class _Scored:
    candidate: MemoryCandidate
    score: float
    features: dict[str, Any]


def _jaccard(a: frozenset[str], b: frozenset[str]) -> float:
    union = a | b
    return len(a & b) / len(union) if union else 0.0


def rescore(
    candidates: Sequence[MemoryCandidate],
    alert_names: Sequence[str],
    labels: Mapping[str, str],
    now: datetime,
    limit: int,
) -> list[tuple[MemoryCandidate, float, dict[str, Any]]]:
    """The deterministic re-score of R8; best first, ties by cosine, then entry id.

    Category agreement is the cosine-weighted share of the candidates with the same root-cause
    category (the query's own category is not known before the analysis).
    """
    names = frozenset(alert_names)
    key_labels = {k: v for k, v in labels.items() if k in KEY_LABELS and v}
    weight = sum(max(c.similarity, 0.0) for c in candidates) or 1.0
    by_category: dict[RootCauseCategory, float] = {}
    for c in candidates:
        if c.category is not None:
            by_category[c.category] = by_category.get(c.category, 0.0) + max(c.similarity, 0.0)
    scored: list[_Scored] = []
    for c in candidates:
        shared_names = sorted(names & c.alert_names)
        shared_labels = {k: v for k, v in sorted(key_labels.items()) if c.labels.get(k) == v}
        label_share = len(shared_labels) / len(key_labels) if key_labels else 0.0
        category_share = by_category.get(c.category, 0.0) / weight if c.category else 0.0
        age_days = max((now - c.occurred_at).total_seconds() / 86_400, 0.0)
        recency = math.pow(0.5, age_days / RECENCY_HALF_LIFE_DAYS)
        score = (
            _W_COSINE * c.similarity
            + _W_ALERTS * _jaccard(names, c.alert_names)
            + _W_CATEGORY * category_share
            + _W_LABELS * label_share
            + _W_RECENCY * recency
        )
        features: dict[str, Any] = {
            "alertNames": shared_names,
            "category": c.category.value if c.category else None,
            "labels": shared_labels,
            "occurredAt": c.occurred_at.isoformat(),
        }
        scored.append(_Scored(c, round(score, 6), features))
    scored.sort(key=lambda s: (-s.score, -s.candidate.similarity, str(s.candidate.id)))
    return [(s.candidate, s.score, s.features) for s in scored[: max(limit, 0)]]


_COLUMNS: Final = (
    "e.id, e.provenance, e.investigation_id, e.occurred_at, e.alert_pattern, e.root_cause, "
    "e.root_cause_category, e.symptoms, e.resolution, e.source_ref, e.postmortem_url, "
    "e.postmortem_text, 1 - (e.embedding <=> :q) AS similarity, e.embedding <=> :q AS distance, "
    "e.historical_incident_id"
)
_COMMON: Final = (
    "e.service_id = :service_id AND e.provenance <> 'INVESTIGATION_OUTCOME' "
    "AND e.embedding IS NOT NULL AND e.embedding_model = :model "
    "AND (e.investigation_id IS NULL "
    "     OR e.investigation_id <> ALL (CAST(:ex_investigations AS uuid[]))) "
    "AND (e.historical_incident_id IS NULL "
    "     OR e.historical_incident_id <> ALL (CAST(:ex_historical AS uuid[])))"
)
# Baseline (production): ACTIVE only, matching the partial HNSW index predicate of 0009.
_ACTIVE: Final = "e.status = 'ACTIVE'"
# Candidate view of one promotion batch (benchmark replay only).
_ACTIVE_PLUS_BATCH: Final = (
    "((e.status = 'ACTIVE' AND NOT EXISTS ("
    "   SELECT 1 FROM roottrail.incident_memory_entry b "
    "   WHERE b.promotion_batch_id = :batch_id AND b.status = 'PENDING' "
    "   AND b.supersedes_entry_id = e.id)) "
    " OR (e.status = 'PENDING' AND e.promotion_batch_id = :batch_id))"
)


def _statement(status_clause: str) -> TextClause:
    """Built once at import from the module's constant clauses; values are bound parameters."""
    sql = (  # constant SQL fragments only; no input reaches the text
        "WITH nearest AS ("  # noqa: S608
        f" SELECT {_COLUMNS} FROM roottrail.incident_memory_entry e"
        f" WHERE {status_clause} AND {_COMMON}"
        " ORDER BY e.embedding <=> :q LIMIT :k) "
        "SELECT n.*, h.title, h.source_id, h.links FROM nearest n "
        "LEFT JOIN roottrail.historical_incident h ON h.id = n.historical_incident_id "
        "ORDER BY n.distance, n.id"
    )
    return text(sql).bindparams(bindparam("q", type_=VECTOR()))


_BASELINE_SQL: Final = _statement(_ACTIVE)
_BATCH_SQL: Final = _statement(_ACTIVE_PLUS_BATCH)
_EF_SEARCH_SQL: Final = text(f"SET LOCAL hnsw.ef_search = {EF_SEARCH}")


def _strs(value: object) -> frozenset[str]:
    if not isinstance(value, list):
        return frozenset()
    return frozenset(v for v in cast("list[object]", value) if isinstance(v, str) and v)


def _labels(value: object) -> dict[str, str]:
    if not isinstance(value, dict):
        return {}
    items = cast("dict[object, object]", value).items()
    return {k: v for k, v in items if isinstance(k, str) and isinstance(v, str)}


def _candidate(row: Mapping[Any, Any]) -> MemoryCandidate:
    raw_pattern: object = row["alert_pattern"]
    pattern = cast("dict[str, object]", raw_pattern) if isinstance(raw_pattern, dict) else {}
    names = _strs(pattern.get("alert_names", pattern.get("alertNames")))
    links_raw = row["links"]
    links = (
        [
            cast("Mapping[str, Any]", x)
            for x in cast("list[object]", links_raw)
            if isinstance(x, dict)
        ]
        if isinstance(links_raw, list)
        else []
    )
    category = row["root_cause_category"]
    return MemoryCandidate(
        id=row["id"],
        provenance=row["provenance"],
        similarity=max(-1.0, min(1.0, float(row["similarity"]))),
        occurred_at=row["occurred_at"],
        alert_names=names,
        labels=_labels(pattern.get("labels")),
        category=RootCauseCategory(category) if category else None,
        investigation_id=row["investigation_id"],
        root_cause=row["root_cause"],
        symptoms=row["symptoms"],
        resolution=row["resolution"],
        source_ref=row["source_ref"],
        postmortem_url=row["postmortem_url"],
        postmortem_text=row["postmortem_text"],
        title=row["title"],
        source_id=row["source_id"],
        links=links,
    )


def _http(url: object) -> str | None:
    if isinstance(url, str) and url.lower().startswith(("https://", "http://")):
        return url
    return None


def _source_link(c: MemoryCandidate) -> str | None:
    if c.provenance == "IMPORTED":
        for link in c.links:
            label = str(link.get("label") or "").lower()
            url = _http(link.get("url"))
            if url and "postmortem" not in label:
                return url
        return next((u for u in (_http(x.get("url")) for x in c.links) if u), None)
    return _http(c.source_ref)


def _postmortem_link(c: MemoryCandidate) -> str | None:
    if _http(c.postmortem_url):
        return c.postmortem_url
    for link in c.links:
        if "postmortem" in str(link.get("label") or "").lower() and _http(link.get("url")):
            return str(link["url"])
    return None


def _reference(c: MemoryCandidate) -> str:
    if c.provenance == "IMPORTED":
        if c.source_id:
            return c.source_id
        ref = c.source_ref or ""
        return ref.split(":", 1)[-1] or str(c.id)[:8]
    if c.investigation_id is not None:
        return f"investigation {str(c.investigation_id)[:8]}"
    return f"memory {str(c.id)[:8]}"


def _title(c: MemoryCandidate) -> str:
    if c.title:
        return c.title[:300]
    if c.alert_names:
        return ", ".join(sorted(c.alert_names))[:300]
    return "Past incident"


def _cut(value: str | None, limit: int = SUMMARY_FIELD_MAX) -> str:
    return " ".join((value or "").split())[:limit]


def _summary(c: MemoryCandidate) -> str:
    kind = "imported" if c.provenance == "IMPORTED" else "graded investigation"
    lines = [f"Past incident ({kind}, {_reference(c)}), occurred {c.occurred_at.date()}."]
    if c.title:
        lines.append(f"Title: {_cut(c.title, 300)}")
    if c.category:
        lines.append(f"Category: {c.category.value}")
    if c.root_cause:
        lines.append(f"Root cause: {_cut(c.root_cause)}")
    if c.symptoms:
        lines.append(f"Symptoms: {_cut(c.symptoms)}")
    if c.resolution:
        lines.append(f"Resolution: {_cut(c.resolution)}")
    return "\n".join(lines)


class SimilarIncidentRetriever:
    """`SimilarIncidentFinder` over `incident_memory_entry` (see the module docstring)."""

    def __init__(
        self,
        engine: AsyncEngine,
        embedder: Embedder,
        clock: Clock,
        *,
        redactor: Redactor,
        kill_switch: KillSwitchView | None = None,
        view: ReplayMemoryView | None = None,
        candidates: int = DEFAULT_CANDIDATES,
    ) -> None:
        if candidates < 1:
            msg = "candidates must be positive"
            raise ValueError(msg)
        self._engine = engine
        self._embedder = embedder
        self._clock = clock
        self._redactor = redactor
        self._kill_switch = kill_switch
        self._view = view or ReplayMemoryView()
        self._candidates = candidates

    @property
    def view(self) -> ReplayMemoryView:
        return self._view

    def with_view(self, view: ReplayMemoryView) -> "SimilarIncidentRetriever":
        """The same retriever reading `view` (benchmark replay)."""
        return SimilarIncidentRetriever(
            self._engine,
            self._embedder,
            self._clock,
            redactor=self._redactor,
            kill_switch=self._kill_switch,
            view=view,
            candidates=self._candidates,
        )

    async def find(self, query: SimilarIncidentQuery, limit: int) -> Sequence[SimilarIncidentLead]:
        if limit <= 0:
            return ()
        if self._kill_switch is not None and self._kill_switch.is_blocked(query.service_id):
            return ()
        try:
            candidates = await self._nearest(query)
        except asyncio.CancelledError:
            raise
        except Exception as exc:  # noqa: BLE001 - leads are optional (module docstring)
            _log.warning(
                "similar-incident retrieval failed",
                extra={
                    "error": type(exc).__name__,
                    "investigation_id": str(query.investigation_id),
                },
            )
            return ()
        ranked = rescore(candidates, query.alert_names, query.labels, self._clock.now(), limit)
        return tuple(self._lead(c, score, features) for c, score, features in ranked)

    def _signature(self, query: SimilarIncidentQuery) -> str:
        signature = canonical_signature(
            SignatureParts(
                service=query.service_key,
                alert_names=query.alert_names,
                labels={k: v for k, v in query.labels.items() if k in KEY_LABELS},
                symptoms=query.symptoms,
            )
        )
        return self._redactor.redact_text(signature, str(query.investigation_id)).value

    async def _nearest(self, query: SimilarIncidentQuery) -> list[MemoryCandidate]:
        signature = self._signature(query)
        if not signature:
            return []
        reply = await self._embedder.embed([signature])
        if len(reply.vectors) != 1:
            msg = f"{len(reply.vectors)} vectors for 1 text"
            raise ValueError(msg)
        view = self._view
        params: dict[str, Any] = {
            "q": [float(x) for x in reply.vectors[0]],
            "service_id": query.service_id,
            "model": reply.model_name,
            "k": self._candidates,
            "ex_investigations": sorted(view.exclude_investigation_ids, key=str),
            "ex_historical": sorted(view.exclude_historical_incident_ids, key=str),
        }
        statement = _BASELINE_SQL
        if view.include_batch_id is not None:
            statement = _BATCH_SQL
            params["batch_id"] = view.include_batch_id
        async with self._engine.begin() as db:
            await db.execute(_EF_SEARCH_SQL)
            rows = (await db.execute(statement, params)).mappings().all()
        return [_candidate(row) for row in rows]

    @staticmethod
    def _lead(c: MemoryCandidate, score: float, features: dict[str, Any]) -> SimilarIncidentLead:
        postmortem = _cut(c.postmortem_text, POSTMORTEM_TEXT_MAX) if c.postmortem_text else None
        return SimilarIncidentLead(
            memory_entry_id=c.id,
            similarity=c.similarity,
            rerank_score=score,
            root_cause_category=c.category,
            summary=_summary(c),
            provenance=c.provenance,
            reference=_reference(c),
            title=_title(c),
            occurred_at=c.occurred_at,
            root_cause=c.root_cause,
            source_link=_source_link(c),
            postmortem_url=_postmortem_link(c),
            postmortem_text=postmortem or None,
            matching_features=features,
        )
