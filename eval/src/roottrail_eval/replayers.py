"""Lead retrieval and the retrieval replayer of the pilot suites (R17, R22).

`MemoryLeadRetriever` asks incident memory (`SimilarIncidentRetriever`, T169) for the leads of a
case's alert fixture under a `MemoryView` (baseline `ACTIVE`, or candidate `ACTIVE` plus a batch;
leave-one-out exclusions). It scores `LABEL_ONLY` cases.

`RetrievalReplayer` (`--replayer retrieval`) scores a `REPLAYABLE` case on its leads alone, the
way `LABEL_ONLY` cases are scored, without a chat model: the memory promotion gate measures what a
batch changes in retrieval, which is what memory contributes to an RCA (leads offered to the
hypothesis phase, FR-015). The pipeline replay of the recorded evidence through the guarded chat
models plugs in through the same `PilotCaseReplayer` protocol.
"""

import uuid
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Final, cast

from roottrail_domain.model import (
    Outcome,
    SimilarIncidentLead,
    SimilarIncidentQuery,
    VerificationStatus,
)
from roottrail_domain.ports.memory import SimilarIncidentFinder
from roottrail_eval.models import CaseOutcome, HypothesisOutcome
from roottrail_eval.pilot_cases import MemoryView, PilotCase
from roottrail_eval.pilot_suite_runner import LeadRetriever

__all__ = ["MemoryLeadRetriever", "RetrievalReplayer", "ServiceIds", "case_query"]

_REPLAY_NAMESPACE: Final = uuid.UUID("01938a00-0000-7000-8000-00000000b1b1")

ServiceIds = Callable[[str], Any]
"""`service key -> awaitable UUID | None` (`PilotStore.service_id`)."""


def _str_map(value: object) -> dict[str, str]:
    if not isinstance(value, Mapping):
        return {}
    items = cast("Mapping[object, object]", value).items()
    return {str(k): str(v) for k, v in items}


def case_query(case: PilotCase, service_id: uuid.UUID) -> SimilarIncidentQuery:
    """The CONTEXT-phase memory query of a replayed case (its alert fixture, redacted)."""
    alerts = case.alerts
    names = tuple(dict.fromkeys(str(a.get("name")) for a in alerts if a.get("name")))
    labels: dict[str, str] = {}
    for alert in alerts:
        for key, value in _str_map(alert.get("labels")).items():
            labels.setdefault(key, value)
    symptoms = case.alert_fixture.get("symptoms")
    if not isinstance(symptoms, str) or not symptoms:
        symptoms = " ".join(
            _str_map(a.get("annotations")).get("summary", "") for a in alerts
        ).strip()
    return SimilarIncidentQuery(
        investigation_id=uuid.uuid5(_REPLAY_NAMESPACE, str(case.id)),
        service_id=service_id,
        alert_names=names,
        labels=labels,
        symptoms=symptoms,
    )


class MemoryLeadRetriever:
    """`LeadRetriever` over incident memory, one finder per `MemoryView`."""

    def __init__(
        self, finder_for: Callable[[MemoryView], SimilarIncidentFinder], service_ids: ServiceIds
    ) -> None:
        self._finder_for = finder_for
        self._service_ids = service_ids

    async def leads(
        self, case: PilotCase, view: MemoryView, limit: int
    ) -> Sequence[SimilarIncidentLead]:
        service_id = await self._service_ids(case.service_key)
        if not isinstance(service_id, uuid.UUID):
            msg = f"unknown service {case.service_key!r}"
            raise ValueError(msg)
        return await self._finder_for(view).find(case_query(case, service_id), limit)


class RetrievalReplayer:
    """`PilotCaseReplayer` that ranks the leads as hypotheses (no chat model)."""

    name = "retrieval"

    def __init__(self, retriever: LeadRetriever, limit: int = 3) -> None:
        self._retriever = retriever
        self._limit = limit

    async def replay(self, case: PilotCase, view: MemoryView) -> CaseOutcome:
        leads = [
            lead
            for lead in await self._retriever.leads(case, view, self._limit)
            if lead.root_cause_category is not None
        ]
        hypotheses = tuple(
            HypothesisOutcome(
                rank=rank,
                claim=lead.summary or "similar incident",
                category=lead.root_cause_category,  # pyright: ignore[reportArgumentType]
            )
            for rank, lead in enumerate(leads[:5], start=1)
        )
        return CaseOutcome(
            outcome=Outcome.RCA if hypotheses else Outcome.INSUFFICIENT_EVIDENCE,
            verification=VerificationStatus.NOT_APPLICABLE,
            hypotheses=hypotheses,
        )
