"""Builds `NewMemoryEntry` rows from an investigation's context (FR-032, FR-042, FR-043).

Pure: no I/O and no model call. Every text that comes from the investigation (alert labels and
annotations, hypothesis claims, evidence summaries) goes through the redaction pipeline (R3) with
the investigation as pseudonymisation scope, even where it was redacted before; grade texts arrive
redacted by the grading service.

Supersede rule: a graded entry supersedes the newest `ACTIVE` entry of the same investigation (the
entry it replaces, data-model.md `supersedes_entry_id`); with none, the newest `PENDING` one, which
is the `INVESTIGATION_OUTCOME` entry on a first grade. The superseded entry is never edited; the
promotion decision (T175b) marks it `SUPERSEDED` once the new one is promoted.
"""

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final
from uuid import UUID, uuid4

from roottrail_domain.model import GradeVerdict, MemoryEntryStatus, RootCauseCategory
from roottrail_knowledge.memory.memory_entry import (
    AlertRow,
    GradedMemoryInput,
    InvestigationContext,
    MemoryProvenance,
    NewMemoryEntry,
    PreviousEntry,
)
from roottrail_knowledge.memory.signature import (
    SIGNATURE_MAX_CHARS,
    SignatureParts,
    canonical_signature,
)
from roottrail_safety.redaction import Redactor

KEY_LABELS: Final = frozenset(
    {"alertname", "cluster", "container", "deployment", "job", "namespace", "service", "severity"}
)
"""Alert labels kept in `alert_pattern` and the signature (R8 "key labels")."""

SYMPTOM_ANNOTATIONS: Final = ("summary", "description")
SYMPTOMS_MAX_CHARS: Final = 2_000
EVIDENCE_LINE_MAX_CHARS: Final = 400
EVIDENCE_SUMMARY_MAX_CHARS: Final = 4_000


def superseded_entry_id(live: Sequence[PreviousEntry]) -> UUID | None:
    """The entry a new graded entry supersedes; `live` is newest first (`PENDING`/`ACTIVE`)."""
    active = next((e for e in live if e.status is MemoryEntryStatus.ACTIVE), None)
    if active is not None:
        return active.id
    return live[0].id if live else None


class MemoryEntryBuilder:
    """Turns an investigation context (and a grade) into a redacted `PENDING` entry."""

    def __init__(
        self,
        redactor: Redactor,
        investigation_url: Callable[[UUID], str],
        *,
        max_signature_chars: int = SIGNATURE_MAX_CHARS,
        new_id: Callable[[], UUID] = uuid4,
    ) -> None:
        self._redactor = redactor
        self._url = investigation_url
        self._max_chars = max_signature_chars
        self._new_id = new_id

    def outcome_entry(
        self, ctx: InvestigationContext, *, batch_id: UUID, created_at: datetime
    ) -> NewMemoryEntry:
        """The `INVESTIGATION_OUTCOME` entry of an ended investigation (never retrievable)."""
        common = self._common(ctx)
        return NewMemoryEntry(
            id=self._new_id(),
            provenance=MemoryProvenance.INVESTIGATION_OUTCOME,
            signature_text=self._signature(ctx, common, category=None),
            promotion_batch_id=batch_id,
            created_at=created_at,
            **common,
        )

    def graded_entry(
        self,
        ctx: InvestigationContext,
        grade: GradedMemoryInput,
        live: Sequence[PreviousEntry],
        *,
        batch_id: UUID,
        created_at: datetime,
    ) -> NewMemoryEntry:
        """A `GRADED_INVESTIGATION` entry for a verdict grade; `live` is newest first."""
        common = self._common(ctx)
        top = min(ctx.hypotheses, key=lambda h: h.rank, default=None)
        root_cause = (grade.actual_root_cause or "").strip() or None
        category = grade.actual_category
        if grade.verdict is GradeVerdict.CORRECT and top is not None:
            # A CORRECT grade confirms the top-ranked hypothesis.
            root_cause = root_cause or self._text(top.claim, ctx)
            category = category or top.category
        # The latest grade with a postmortem: this one, else the newest live entry carrying one.
        url, text = grade.postmortem_url, grade.postmortem_text
        if url is None and text is None:
            carrier = next(
                (e for e in live if e.postmortem_url is not None or e.postmortem_text is not None),
                None,
            )
            if carrier is not None:
                url, text = carrier.postmortem_url, carrier.postmortem_text
        return NewMemoryEntry(
            id=self._new_id(),
            provenance=MemoryProvenance.GRADED_INVESTIGATION,
            signature_text=self._signature(
                ctx, common, category=category, root_cause=root_cause, postmortem=text
            ),
            promotion_batch_id=batch_id,
            created_at=created_at,
            root_cause=root_cause,
            root_cause_category=category,
            grade_verdict=grade.verdict,
            postmortem_url=url,
            postmortem_text=text,
            supersedes_entry_id=superseded_entry_id(live),
            **common,
        )

    # -- parts ---------------------------------------------------------------------------------

    def _common(self, ctx: InvestigationContext) -> dict[str, Any]:
        return {
            "investigation_id": ctx.investigation_id,
            "service_id": ctx.service_id,
            "occurred_at": ctx.occurred_at,
            "investigation_status": ctx.status,
            "outcome": ctx.outcome,
            "verification_status": ctx.verification_status,
            "alert_pattern": self._alert_pattern(ctx),
            "symptoms": self._symptoms(ctx),
            "evidence_summary": self._evidence_summary(ctx),
            "hypotheses": self._hypotheses(ctx),
            "source_ref": self._url(ctx.investigation_id),
        }

    def _signature(
        self,
        ctx: InvestigationContext,
        common: Mapping[str, Any],
        *,
        category: RootCauseCategory | None,
        root_cause: str | None = None,
        postmortem: str | None = None,
    ) -> str:
        pattern: Mapping[str, Any] = common["alert_pattern"]
        return canonical_signature(
            SignatureParts(
                service=ctx.service_key,
                alert_names=pattern["alert_names"],
                labels=pattern["labels"],
                category=category.value if category is not None else None,
                symptoms=common["symptoms"],
                root_cause=root_cause,
                postmortem=postmortem,
            ),
            self._max_chars,
        )

    def _text(self, value: str, ctx: InvestigationContext) -> str:
        return self._redactor.redact_text(value, str(ctx.investigation_id)).value

    def _alert_pattern(self, ctx: InvestigationContext) -> dict[str, Any]:
        names = sorted({a.name for a in ctx.alerts if a.name})
        labels = _shared_key_labels(ctx.alerts)
        raw: dict[str, Any] = {"alert_names": names, "labels": labels}
        redacted = self._redactor.redact_json(raw, str(ctx.investigation_id)).value
        if not isinstance(redacted, dict):  # pragma: no cover - redact_json keeps the shape
            msg = "redaction changed the alert pattern's shape"
            raise TypeError(msg)
        return dict(redacted)

    def _symptoms(self, ctx: InvestigationContext) -> str | None:
        seen: list[str] = []
        ordered = sorted(ctx.alerts, key=lambda a: not a.primary)
        for alert in ordered:
            for key in SYMPTOM_ANNOTATIONS:
                value = " ".join((alert.annotations.get(key) or "").split())
                if value and value not in seen:
                    seen.append(value)
        if not seen:
            return None
        return self._text("\n".join(seen)[:SYMPTOMS_MAX_CHARS], ctx)

    def _evidence_summary(self, ctx: InvestigationContext) -> str | None:
        lines = [
            f"{e.label} [{e.source_kind}]: {' '.join(e.summary.split())[:EVIDENCE_LINE_MAX_CHARS]}"
            for e in sorted(ctx.evidence, key=lambda e: _label_order(e.label))
            if e.summary.strip()
        ]
        if not lines:
            return None
        return self._text("\n".join(lines)[:EVIDENCE_SUMMARY_MAX_CHARS], ctx)

    def _hypotheses(self, ctx: InvestigationContext) -> Sequence[Any]:
        raw: list[Any] = [
            {
                "rank": h.rank,
                "claim": h.claim,
                "category": h.category.value,
                "score": str(h.score),
                "verifierVerdict": h.verifier_verdict,
                "citedLabels": sorted(h.cited_labels, key=_label_order),
            }
            for h in sorted(ctx.hypotheses, key=lambda h: h.rank)
        ]
        redacted = self._redactor.redact_json(raw, str(ctx.investigation_id)).value
        if not isinstance(redacted, list):  # pragma: no cover - redact_json keeps the shape
            msg = "redaction changed the hypotheses' shape"
            raise TypeError(msg)
        return list(redacted)


def _label_order(label: str) -> int:
    digits = label[1:]
    return int(digits) if digits.isdigit() else 0


def _shared_key_labels(alerts: Sequence[AlertRow]) -> dict[str, str]:
    """Key labels with the same value on every alert (primary alerts if there are any)."""
    chosen = [a for a in alerts if a.primary] or list(alerts)
    if not chosen:
        return {}
    first = {k: v for k, v in chosen[0].labels.items() if k in KEY_LABELS and v}
    return {k: v for k, v in sorted(first.items()) if all(a.labels.get(k) == v for a in chosen)}
