"""State shared by the phases of one investigation run."""

import uuid
from collections.abc import Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from roottrail_connectors.spi import TimeRange
from roottrail_domain.clock import Clock
from roottrail_domain.model import (
    AlertSummary,
    RootCauseCategory,
    ServiceSnapshot,
    TracePhase,
    TraceStepType,
)
from roottrail_investigation.pipeline.cancellation import CancelToken
from roottrail_investigation.pipeline.injection_detector import InjectionDetector
from roottrail_investigation.pipeline.ports import EvidenceSources, PipelineStore
from roottrail_investigation.pipeline.prompt_envelope import PromptEnvelope
from roottrail_investigation.pipeline.records import EvidenceRecord, Limitation, LimitationProblem
from roottrail_investigation.pipeline.settings import PipelineSettings
from roottrail_llm.gateway import ModelCallContext
from roottrail_safety.budget import BudgetLedger
from roottrail_safety.redaction import Redactor
from roottrail_safety.trace import TraceStepDraft, TraceWriter

__all__ = ["EvidenceBook", "Lead", "RunContext", "Windows"]


@dataclass(frozen=True, slots=True)
class Windows:
    """Look-back windows of the run (CONTEXT): alert window + telemetry, and recent changes."""

    now: datetime
    alert_start: datetime
    telemetry: TimeRange
    changes: TimeRange


@dataclass(frozen=True, slots=True)
class Lead:
    """A similar past incident offered as a lead (untrusted text; never evidence)."""

    lead_id: str
    memory_entry_id: uuid.UUID
    similarity: float
    rerank_score: float | None
    category: RootCauseCategory | None
    text: str
    postmortem_text: str | None = None
    """Redacted postmortem excerpt; offered only inside the data channel (R2, FR-043)."""
    provenance: str | None = None
    reference: str = ""
    title: str = ""
    occurred_at: datetime | None = None
    root_cause: str | None = None
    source_link: str | None = None
    postmortem_url: str | None = None
    matching_features: Mapping[str, Any] = field(default_factory=dict[str, Any])


class EvidenceBook:
    """The investigation's evidence items in label order (``E1``..``En``)."""

    def __init__(self) -> None:
        self._items: list[EvidenceRecord] = []

    def next_label(self) -> str:
        return f"E{len(self._items) + 1}"

    def add(self, item: EvidenceRecord) -> None:
        if item.label != self.next_label():
            msg = f"evidence label {item.label} out of order"
            raise ValueError(msg)
        self._items.append(item)

    def __iter__(self) -> Iterator[EvidenceRecord]:
        return iter(self._items)

    def __len__(self) -> int:
        return len(self._items)

    def get(self, label: str) -> EvidenceRecord | None:
        return next((i for i in self._items if i.label == label), None)

    @property
    def labels(self) -> frozenset[str]:
        return frozenset(i.label for i in self._items)

    @property
    def citable_labels(self) -> frozenset[str]:
        return frozenset(i.label for i in self._items if i.citable)

    def since(self, count: int) -> Sequence[EvidenceRecord]:
        return self._items[count:]


@dataclass
class RunContext:
    investigation_id: uuid.UUID
    service: ServiceSnapshot
    ledger: BudgetLedger
    envelope: PromptEnvelope
    sources: EvidenceSources
    clock: Clock
    writer: TraceWriter
    redactor: Redactor
    detector: InjectionDetector
    store: PipelineStore
    settings: PipelineSettings
    cancel: CancelToken
    windows: Windows
    alerts: Sequence[AlertSummary] = ()
    leads: Sequence[Lead] = ()
    evidence: EvidenceBook = field(default_factory=EvidenceBook)
    limitations: list[Limitation] = field(default_factory=list[Limitation])
    executed_queries: set[str] = field(default_factory=set[str])

    def model_ctx(self, phase: TracePhase) -> ModelCallContext:
        return ModelCallContext(
            investigation_id=self.investigation_id,
            ledger=self.ledger,
            service_id=self.service.id,
            service_key=self.service.key,
            phase=phase,
        )

    def redact(self, text: str) -> str:
        """Redact untrusted text for a prompt or a record (idempotent; escapes delimiters)."""
        return self.redactor.redact_text(text, str(self.investigation_id)).value

    def limit(self, source: str, problem: LimitationProblem, impact: str) -> None:
        """Add a limitation once per (source, problem)."""
        if any(x.source == source and x.problem is problem for x in self.limitations):
            return
        self.limitations.append(Limitation(source=source, problem=problem, impact=impact[:500]))

    async def note(
        self,
        phase: TracePhase,
        content: dict[str, object],
        *,
        actor: str = "system",
        step_type: TraceStepType = TraceStepType.NOTE,
    ) -> None:
        """Write a pipeline step (``NOTE`` by default; content holds metadata, no raw data)."""
        await self.writer.step(
            TraceStepDraft(
                investigation_id=self.investigation_id,
                phase=phase,
                type=step_type,
                actor=actor,
                content=content,
            )
        )

    def time_left(self, phase: TracePhase) -> timedelta:
        """Time ``phase`` may still spend (zero when exhausted; never raises)."""
        left = self.ledger.phase_deadline(phase) - self.clock.now()
        return max(left, timedelta(0))
