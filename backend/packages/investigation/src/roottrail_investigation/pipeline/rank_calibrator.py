"""RANK/CALIBRATE (deterministic; research R1 step 7, R19; FR-011, FR-013, FR-014, FR-037).

1. Citations: labels that do not resolve to an evidence item of this investigation with
   ``status=OK|EMPTY`` are removed; a hypothesis left without citations is dropped (FR-011).
2. Scores: ``score_raw`` = the analyst's confidence; the verifier verdict adjusts it (R19:
   ``SUPPORTED`` +0.05 capped at 0.95, ``WEAKENED`` -0.15, ``REFUTED`` x0.3 and demoted below every
   non-refuted hypothesis, ``NOT_VERIFIED`` unchanged); re-rank; bands high >= 0.75, medium >= 0.5.
3. Verified run: rank 1 is reported as the root cause only if its verdict is ``SUPPORTED`` or
   ``WEAKENED`` and its adjusted score meets ``Service.confidence_threshold``; otherwise the
   outcome is ``INSUFFICIENT_EVIDENCE`` and the remaining hypotheses are unverified leads (no
   band shown). Lower-ranked ``NOT_VERIFIED`` hypotheses are "alternatives (not verified)".
4. Unverified run (VERIFY skipped by the kill switch or the hard deadline): the threshold is
   applied to the score *before* the cap, then every ``score_adjusted`` is capped at
   ``roottrail.verification.unverified-confidence-cap`` (<= 0.49, so the band is at most LOW);
   capping alone never turns an RCA into insufficient evidence; ``excluded_from_accuracy``.
5. Conflicting hypotheses (verified, within ``conflict_margin`` of each other) are both listed,
   with the evidence that would distinguish them as a manual next step (spec edge case).
6. Memory leads (FR-015, US6-2, Principle V comparability): a hypothesis taken from a similar past
   incident (``from_memory_entry_id``) whose cause current evidence contradicts (verdict
   ``REFUTED``, or the verifier lists contradicting evidence) is ranked below every hypothesis
   that is not, and is never reported as the root cause. ``lead_dispositions`` sets
   ``SimilarIncidentLink.disposition`` from the ranked hypotheses: ``SUPPORTED_BY_EVIDENCE`` when a
   hypothesis using the lead is not contradicted, ``CONTRADICTED`` when every one using it is,
   ``NOT_ASSESSED`` when none uses it.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, replace
from decimal import ROUND_HALF_UP, Decimal
from enum import StrEnum
from typing import Final
from uuid import UUID

from roottrail_domain.model import (
    ConfidenceBand,
    Outcome,
    VerificationStatus,
    VerifierVerdict,
)
from roottrail_investigation.pipeline.records import SimilarIncidentDisposition
from roottrail_investigation.pipeline.schemas import HypothesisOut, VerifierFinding

__all__ = [
    "Calibration",
    "Candidate",
    "Presentation",
    "RankCalibrator",
    "RankedHypothesis",
    "adjusted_score",
    "clean_candidates",
    "lead_dispositions",
    "memory_contradicted",
    "order_candidates",
    "to_score",
]

_SUPPORTED_BONUS: Final = Decimal("0.05")
_WEAKENED_PENALTY: Final = Decimal("0.15")
_REFUTED_FACTOR: Final = Decimal("0.3")
_MAX_ADJUSTED: Final = Decimal("0.95")
_MAX_RANKED: Final = 5
_Q: Final = Decimal("0.001")
_REPORTABLE: Final = frozenset({VerifierVerdict.SUPPORTED, VerifierVerdict.WEAKENED})


def to_score(value: float | Decimal) -> Decimal:
    """A score as stored (``numeric(4,3)``), clamped to [0, 1]."""
    number = value if isinstance(value, Decimal) else Decimal(str(value))
    return min(Decimal(1), max(Decimal(0), number)).quantize(_Q, rounding=ROUND_HALF_UP)


@dataclass(frozen=True, slots=True)
class Candidate:
    """An analyst hypothesis; ``number`` is its 1-based position in the analyst's reply."""

    number: int
    hypothesis: HypothesisOut
    from_memory_entry_id: UUID | None = None

    @property
    def raw(self) -> Decimal:
        return to_score(self.hypothesis.confidence)


class Presentation(StrEnum):
    """How the report shows a hypothesis (R1 "Refuted leader", FR-013)."""

    ROOT_CAUSE = "ROOT_CAUSE"
    ALTERNATIVE = "ALTERNATIVE"
    ALTERNATIVE_NOT_VERIFIED = "ALTERNATIVE_NOT_VERIFIED"
    UNVERIFIED_LEAD = "UNVERIFIED_LEAD"
    REFUTED = "REFUTED"


@dataclass(frozen=True, slots=True)
class RankedHypothesis:
    candidate: Candidate
    rank: int
    citations: tuple[str, ...]
    contradicting: tuple[str, ...]
    score_raw: Decimal
    score_adjusted: Decimal
    band: ConfidenceBand
    verdict: VerifierVerdict
    verifier_notes: str | None
    presentation: Presentation

    @property
    def shows_band(self) -> bool:
        return self.presentation is not Presentation.UNVERIFIED_LEAD

    @property
    def contradicted(self) -> bool:
        """Current evidence contradicts it: refuted, or the verifier cites evidence against it."""
        return self.verdict is VerifierVerdict.REFUTED or bool(self.contradicting)


@dataclass(frozen=True, slots=True)
class Calibration:
    ranked: tuple[RankedHypothesis, ...]
    outcome: Outcome
    verification_status: VerificationStatus
    excluded_from_accuracy: bool
    dropped: tuple[int, ...]
    conflict_next_steps: tuple[str, ...]
    reason: str
    """``ACCEPTED``, ``BELOW_THRESHOLD``, ``LEADER_NOT_VERIFIED``, ``LEADER_REFUTED``,
    ``LEADER_MEMORY_CONTRADICTED`` or ``NO_HYPOTHESES`` (trace and report)."""

    @property
    def leader(self) -> RankedHypothesis | None:
        return self.ranked[0] if self.ranked else None


def clean_candidates(
    candidates: Sequence[Candidate], citable: Collection[str]
) -> tuple[list[Candidate], tuple[int, ...]]:
    """Remove unresolvable citations; drop hypotheses left without any (FR-011)."""
    kept: list[Candidate] = []
    dropped: list[int] = []
    for candidate in candidates:
        valid = list(dict.fromkeys(c for c in candidate.hypothesis.citations if c in citable))
        if not valid:
            dropped.append(candidate.number)
            continue
        if valid != candidate.hypothesis.citations:
            candidate = replace(
                candidate,
                hypothesis=candidate.hypothesis.model_copy(update={"citations": valid}),
            )
        kept.append(candidate)
    return kept, tuple(dropped)


def verdict_of(finding: VerifierFinding | None) -> VerifierVerdict:
    return VerifierVerdict.NOT_VERIFIED if finding is None else VerifierVerdict(finding.verdict)


def adjusted_score(raw: Decimal, verdict: VerifierVerdict) -> Decimal:
    match verdict:
        case VerifierVerdict.SUPPORTED:
            return to_score(min(_MAX_ADJUSTED, raw + _SUPPORTED_BONUS))
        case VerifierVerdict.WEAKENED:
            return to_score(raw - _WEAKENED_PENALTY)
        case VerifierVerdict.REFUTED:
            return to_score(raw * _REFUTED_FACTOR)
        case VerifierVerdict.NOT_VERIFIED:
            return raw


def memory_contradicted(candidate: Candidate, finding: VerifierFinding | None) -> bool:
    """A memory-lead hypothesis whose cause current evidence contradicts (item 6)."""
    if candidate.from_memory_entry_id is None or finding is None:
        return False
    return verdict_of(finding) is VerifierVerdict.REFUTED or bool(finding.contradicting_evidence)


def order_candidates(
    candidates: Sequence[Candidate], findings: Mapping[int, VerifierFinding]
) -> list[tuple[Candidate, VerifierVerdict, Decimal]]:
    """Re-rank after verification: non-refuted by adjusted score (ties: analyst order), then the
    contradicted memory leads, then the refuted ones (demoted)."""
    scored = [
        (
            c,
            verdict_of(findings.get(c.number)),
            adjusted_score(c.raw, verdict_of(findings.get(c.number))),
        )
        for c in candidates
    ]
    return sorted(
        scored,
        key=lambda t: (
            t[1] is VerifierVerdict.REFUTED,
            memory_contradicted(t[0], findings.get(t[0].number)),
            -t[2],
            t[0].number,
        ),
    )


def lead_dispositions(
    ranked: Sequence[RankedHypothesis], memory_entry_ids: Sequence[UUID]
) -> dict[UUID, SimilarIncidentDisposition]:
    """``SimilarIncidentLink.disposition`` of each offered lead (item 6)."""
    out: dict[UUID, SimilarIncidentDisposition] = {}
    for entry_id in memory_entry_ids:
        using = [h for h in ranked if h.candidate.from_memory_entry_id == entry_id]
        if any(not h.contradicted for h in using):
            out[entry_id] = SimilarIncidentDisposition.SUPPORTED_BY_EVIDENCE
        elif using:
            out[entry_id] = SimilarIncidentDisposition.CONTRADICTED
        else:
            out[entry_id] = SimilarIncidentDisposition.NOT_ASSESSED
    return out


def _distinguishing_step(
    first: tuple[Candidate, VerifierVerdict, Decimal],
    second: tuple[Candidate, VerifierVerdict, Decimal],
    findings: Mapping[int, VerifierFinding],
) -> str:
    untested: list[str] = []
    for candidate, _, _ in (first, second):
        finding = findings.get(candidate.number)
        if finding is None:
            continue
        untested.extend(p.prediction[:160] for p in finding.predictions if p.status == "UNTESTED")
    checks = (
        "; ".join(dict.fromkeys(untested))
        if untested
        else ("compare the evidence cited by each and query the signal only one of them predicts")
    )
    return (
        f"H1 and H2 are close ({first[2]} vs {second[2]}): to tell them apart, check: {checks}"
    )[:600]


class RankCalibrator:
    def __init__(self, unverified_cap: Decimal, conflict_margin: Decimal = Decimal("0.1")) -> None:
        if not Decimal(0) <= unverified_cap < Decimal("0.5"):
            msg = "the unverified confidence cap must be within 0.0-0.49 (below the MEDIUM band)"
            raise ValueError(msg)
        self._cap = unverified_cap
        self._margin = conflict_margin

    def calibrate(
        self,
        candidates: Sequence[Candidate],
        citable: Collection[str],
        findings: Mapping[int, VerifierFinding],
        threshold: Decimal,
        *,
        skipped: VerificationStatus | None = None,
    ) -> Calibration:
        """``skipped`` is ``UNVERIFIED_KILL_SWITCH``/``UNVERIFIED_DEADLINE`` when VERIFY did not
        run (FR-037), ``None`` when it ran."""
        if skipped not in (
            None,
            VerificationStatus.UNVERIFIED_KILL_SWITCH,
            VerificationStatus.UNVERIFIED_DEADLINE,
        ):
            msg = "skipped is UNVERIFIED_KILL_SWITCH, UNVERIFIED_DEADLINE or None"
            raise ValueError(msg)
        kept, dropped = clean_candidates(candidates, citable)
        if not kept:
            return Calibration(
                ranked=(),
                outcome=Outcome.INSUFFICIENT_EVIDENCE,
                verification_status=VerificationStatus.NOT_APPLICABLE,
                excluded_from_accuracy=False,
                dropped=dropped,
                conflict_next_steps=(),
                reason="NO_HYPOTHESES",
            )
        ordered = order_candidates(kept, findings)[:_MAX_RANKED]
        if skipped is not None:
            return self._unverified(ordered, findings, citable, threshold, skipped, dropped)
        return self._verified(ordered, findings, citable, threshold, dropped)

    def _unverified(
        self,
        ordered: list[tuple[Candidate, VerifierVerdict, Decimal]],
        findings: Mapping[int, VerifierFinding],
        citable: Collection[str],
        threshold: Decimal,
        skipped: VerificationStatus,
        dropped: tuple[int, ...],
    ) -> Calibration:
        passes = ordered[0][2] >= threshold  # the threshold is applied before the cap (FR-013)
        ranked: list[RankedHypothesis] = []
        for rank, (candidate, verdict, adjusted) in enumerate(ordered, start=1):
            if not passes:
                presentation = Presentation.UNVERIFIED_LEAD
            elif rank == 1:
                presentation = Presentation.ROOT_CAUSE
            else:
                presentation = Presentation.ALTERNATIVE_NOT_VERIFIED
            capped = min(adjusted, self._cap)
            ranked.append(
                self._ranked(candidate, rank, verdict, capped, presentation, findings, citable)
            )
        return Calibration(
            ranked=tuple(ranked),
            outcome=Outcome.RCA if passes else Outcome.INSUFFICIENT_EVIDENCE,
            verification_status=skipped,
            excluded_from_accuracy=True,
            dropped=dropped,
            conflict_next_steps=(),
            reason="ACCEPTED" if passes else "BELOW_THRESHOLD",
        )

    def _verified(
        self,
        ordered: list[tuple[Candidate, VerifierVerdict, Decimal]],
        findings: Mapping[int, VerifierFinding],
        citable: Collection[str],
        threshold: Decimal,
        dropped: tuple[int, ...],
    ) -> Calibration:
        leader, leader_verdict, leader_score = ordered[0]
        if leader_verdict not in _REPORTABLE:
            reason = (
                "LEADER_REFUTED"
                if leader_verdict is VerifierVerdict.REFUTED
                else "LEADER_NOT_VERIFIED"
            )
        elif memory_contradicted(leader, findings.get(leader.number)):
            # Only contradicted memory leads are left: a past cause is never the root cause
            # against current evidence (FR-015, US6-2).
            reason = "LEADER_MEMORY_CONTRADICTED"
        elif leader_score < threshold:
            reason = "BELOW_THRESHOLD"
        else:
            reason = "ACCEPTED"
        accepted = reason == "ACCEPTED"
        ranked: list[RankedHypothesis] = []
        for rank, (candidate, verdict, adjusted) in enumerate(ordered, start=1):
            if verdict is VerifierVerdict.REFUTED:
                presentation = Presentation.REFUTED
            elif not accepted:
                presentation = Presentation.UNVERIFIED_LEAD
            elif rank == 1:
                presentation = Presentation.ROOT_CAUSE
            elif verdict in _REPORTABLE:
                presentation = Presentation.ALTERNATIVE
            else:
                presentation = Presentation.ALTERNATIVE_NOT_VERIFIED
            ranked.append(
                self._ranked(candidate, rank, verdict, adjusted, presentation, findings, citable)
            )
        conflict: tuple[str, ...] = ()
        if (
            accepted
            and len(ordered) > 1
            and ordered[1][1] in _REPORTABLE
            and ordered[0][2] - ordered[1][2] <= self._margin
        ):
            conflict = (_distinguishing_step(ordered[0], ordered[1], findings),)
        return Calibration(
            ranked=tuple(ranked),
            outcome=Outcome.RCA if accepted else Outcome.INSUFFICIENT_EVIDENCE,
            verification_status=VerificationStatus.VERIFIED,
            excluded_from_accuracy=False,
            dropped=dropped,
            conflict_next_steps=conflict,
            reason=reason,
        )

    @staticmethod
    def _ranked(
        candidate: Candidate,
        rank: int,
        verdict: VerifierVerdict,
        score: Decimal,
        presentation: Presentation,
        findings: Mapping[int, VerifierFinding],
        citable: Collection[str],
    ) -> RankedHypothesis:
        finding = findings.get(candidate.number)
        contradicting: tuple[str, ...] = ()
        notes: str | None = None
        if finding is not None:
            contradicting = tuple(
                dict.fromkeys(c for c in finding.contradicting_evidence if c in citable)
            )
            notes = finding.notes or None
        return RankedHypothesis(
            candidate=candidate,
            rank=rank,
            citations=tuple(candidate.hypothesis.citations),
            contradicting=contradicting,
            score_raw=candidate.raw,
            score_adjusted=score,
            band=ConfidenceBand.from_score(score),
            verdict=verdict,
            verifier_notes=notes,
            presentation=presentation,
        )
