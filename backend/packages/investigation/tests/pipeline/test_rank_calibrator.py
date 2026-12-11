"""T064: RANK/CALIBRATE and the refuted-leader second pass (FR-011, FR-012, FR-013, FR-037, R19,
Principle II, spec edge case "conflicting hypotheses with similar confidence")."""

from datetime import timedelta
from decimal import Decimal

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from roottrail_domain.model import (
    ConfidenceBand,
    InvestigationStatus,
    Outcome,
    TraceStepType,
    VerificationStatus,
    VerifierVerdict,
)
from roottrail_investigation.pipeline.rank_calibrator import (
    Candidate,
    Presentation,
    RankCalibrator,
)
from roottrail_investigation.pipeline.records import LimitationProblem
from roottrail_investigation.pipeline.schemas import (
    HypothesisOut,
    Prediction,
    VerifierFinding,
)
from roottrail_llm.profiles import TaskRole

CITABLE = frozenset({"E1", "E2", "E3"})
THRESHOLD = Decimal("0.50")
CAP = Decimal("0.49")


def cand(number: int, confidence: float, citations: tuple[str, ...] = ("E2",)) -> Candidate:
    return Candidate(
        number=number,
        hypothesis=HypothesisOut.model_validate(
            {
                "claim": f"cause {number}",
                "mechanism": "m",
                "category": "DEPLOY",
                "citations": list(citations),
                "confidence": confidence,
                "nextSteps": [f"check {number}"],
            }
        ),
    )


def verdict(value: str, *, untested: str = "only new pods fail") -> VerifierFinding:
    return VerifierFinding(
        hypothesis_rank=1,
        predictions=[Prediction(prediction=untested, status="UNTESTED", evidence=[])],
        verdict=value,  # type: ignore[arg-type]
        contradicting_evidence=["E3", "E99"] if value == "REFUTED" else [],
        notes="n",
    )


@pytest.fixture
def calibrator() -> RankCalibrator:
    return RankCalibrator(CAP)


# -- citations (FR-011) -----------------------------------------------------------------------


def test_uncited_and_unresolved_citations_are_dropped(calibrator: RankCalibrator) -> None:
    result = calibrator.calibrate(
        [cand(1, 0.9, ("E9",)), cand(2, 0.7, ("E2", "E9", "E2"))],
        CITABLE,
        {2: verdict("SUPPORTED")},
        THRESHOLD,
    )
    assert result.dropped == (1,)
    [only] = result.ranked
    assert only.candidate.number == 2
    assert only.citations == ("E2",)


def test_no_hypothesis_left_is_insufficient_evidence_not_applicable(calibrator) -> None:
    result = calibrator.calibrate([cand(1, 0.9, ("E7",))], CITABLE, {}, THRESHOLD)
    assert result.outcome is Outcome.INSUFFICIENT_EVIDENCE
    assert result.verification_status is VerificationStatus.NOT_APPLICABLE
    assert result.ranked == ()
    assert result.reason == "NO_HYPOTHESES"


# -- verifier adjustments and bands (R19) -----------------------------------------------------


@pytest.mark.parametrize(
    ("raw", "value", "adjusted", "band"),
    [
        (0.80, "SUPPORTED", "0.850", ConfidenceBand.HIGH),
        (0.93, "SUPPORTED", "0.950", ConfidenceBand.HIGH),  # capped at 0.95
        (0.80, "WEAKENED", "0.650", ConfidenceBand.MEDIUM),
        (0.60, "WEAKENED", "0.450", ConfidenceBand.LOW),
        (0.70, "SUPPORTED", "0.750", ConfidenceBand.HIGH),
        (0.45, "SUPPORTED", "0.500", ConfidenceBand.MEDIUM),
    ],
)
def test_verifier_adjustments_and_bands(calibrator, raw, value, adjusted, band) -> None:
    result = calibrator.calibrate([cand(1, raw)], CITABLE, {1: verdict(value)}, Decimal("0.10"))
    [h] = result.ranked
    assert h.score_raw == Decimal(str(raw)).quantize(Decimal("0.001"))
    assert h.score_adjusted == Decimal(adjusted)
    assert h.band is band


def test_refuted_is_scaled_and_demoted_below_every_non_refuted(calibrator) -> None:
    result = calibrator.calibrate(
        [cand(1, 0.9), cand(2, 0.6)],
        CITABLE,
        {1: verdict("REFUTED"), 2: verdict("SUPPORTED")},
        THRESHOLD,
    )
    first, second = result.ranked
    assert first.candidate.number == 2
    assert first.presentation is Presentation.ROOT_CAUSE
    assert second.candidate.number == 1
    assert second.score_adjusted == Decimal("0.270")
    assert second.verdict is VerifierVerdict.REFUTED
    assert second.presentation is Presentation.REFUTED
    assert second.contradicting == ("E3",)  # unresolvable E99 removed
    assert result.outcome is Outcome.RCA


# -- threshold (FR-013) -----------------------------------------------------------------------


def test_below_threshold_is_insufficient_evidence_with_leads_without_bands(calibrator) -> None:
    result = calibrator.calibrate([cand(1, 0.40)], CITABLE, {1: verdict("SUPPORTED")}, THRESHOLD)
    assert result.outcome is Outcome.INSUFFICIENT_EVIDENCE
    assert result.verification_status is VerificationStatus.VERIFIED
    assert result.reason == "BELOW_THRESHOLD"
    [h] = result.ranked
    assert h.presentation is Presentation.UNVERIFIED_LEAD
    assert not h.shows_band


def test_per_service_threshold_is_used(calibrator) -> None:
    result = calibrator.calibrate(
        [cand(1, 0.70)], CITABLE, {1: verdict("SUPPORTED")}, Decimal("0.80")
    )
    assert result.outcome is Outcome.INSUFFICIENT_EVIDENCE


# -- unverified (FR-037): threshold before the cap --------------------------------------------


@pytest.mark.parametrize(
    "skipped",
    [VerificationStatus.UNVERIFIED_DEADLINE, VerificationStatus.UNVERIFIED_KILL_SWITCH],
)
def test_unverified_threshold_applies_before_the_cap(calibrator, skipped) -> None:
    listed = calibrator.calibrate([cand(1, 0.62)], CITABLE, {}, THRESHOLD, skipped=skipped)
    assert listed.outcome is Outcome.RCA
    assert listed.verification_status is skipped
    assert listed.excluded_from_accuracy is True
    [h] = listed.ranked
    assert h.score_raw == Decimal("0.620")
    assert h.score_adjusted == Decimal("0.490")
    assert h.band is ConfidenceBand.LOW
    assert h.presentation is Presentation.ROOT_CAUSE
    assert h.verdict is VerifierVerdict.NOT_VERIFIED

    low = calibrator.calibrate([cand(1, 0.40)], CITABLE, {}, THRESHOLD, skipped=skipped)
    assert low.outcome is Outcome.INSUFFICIENT_EVIDENCE
    assert low.verification_status is skipped
    assert low.ranked[0].presentation is Presentation.UNVERIFIED_LEAD


def test_unverified_alternatives_are_not_verified_and_capped(calibrator) -> None:
    result = calibrator.calibrate(
        [cand(1, 0.9), cand(2, 0.7)],
        CITABLE,
        {},
        THRESHOLD,
        skipped=VerificationStatus.UNVERIFIED_DEADLINE,
    )
    assert [h.presentation for h in result.ranked] == [
        Presentation.ROOT_CAUSE,
        Presentation.ALTERNATIVE_NOT_VERIFIED,
    ]
    assert all(h.score_adjusted <= CAP for h in result.ranked)


def test_cap_must_stay_below_the_medium_band() -> None:
    with pytest.raises(ValueError, match=r"0.49"):
        RankCalibrator(Decimal("0.50"))


# -- refuted leader (R1, Principle II) --------------------------------------------------------


def test_refuted_leader_with_unexamined_runner_up_is_insufficient_evidence(calibrator) -> None:
    # The second pass could not run: the runner-up has no finding.
    result = calibrator.calibrate(
        [cand(1, 0.9), cand(2, 0.6)], CITABLE, {1: verdict("REFUTED")}, THRESHOLD
    )
    assert result.outcome is Outcome.INSUFFICIENT_EVIDENCE
    assert result.verification_status is VerificationStatus.VERIFIED
    assert result.reason == "LEADER_NOT_VERIFIED"
    lead, refuted = result.ranked
    assert lead.verdict is VerifierVerdict.NOT_VERIFIED
    assert lead.presentation is Presentation.UNVERIFIED_LEAD
    assert refuted.presentation is Presentation.REFUTED


def test_all_refuted_is_insufficient_evidence(calibrator) -> None:
    result = calibrator.calibrate(
        [cand(1, 0.9), cand(2, 0.6)],
        CITABLE,
        {1: verdict("REFUTED"), 2: verdict("REFUTED")},
        THRESHOLD,
    )
    assert result.outcome is Outcome.INSUFFICIENT_EVIDENCE
    assert result.reason == "LEADER_REFUTED"


def test_lower_ranked_unexamined_are_alternatives_not_verified(calibrator) -> None:
    result = calibrator.calibrate(
        [cand(1, 0.9), cand(2, 0.5)], CITABLE, {1: verdict("SUPPORTED")}, THRESHOLD
    )
    assert [h.presentation for h in result.ranked] == [
        Presentation.ROOT_CAUSE,
        Presentation.ALTERNATIVE_NOT_VERIFIED,
    ]


_VERDICTS = st.sampled_from([None, "SUPPORTED", "WEAKENED", "REFUTED"])


@settings(max_examples=300, deadline=None)
@given(
    scores=st.lists(st.floats(min_value=0, max_value=1), min_size=1, max_size=5),
    verdicts=st.lists(_VERDICTS, min_size=5, max_size=5),
    threshold=st.decimals(min_value=Decimal("0.10"), max_value=Decimal("0.95"), places=2),
)
def test_rank_one_of_a_verified_rca_is_never_not_verified_or_refuted(
    scores: list[float], verdicts: list[str | None], threshold: Decimal
) -> None:
    calibrator = RankCalibrator(CAP)
    candidates = [cand(i + 1, s) for i, s in enumerate(scores)]
    findings = {i + 1: verdict(v) for i, v in enumerate(verdicts[: len(scores)]) if v is not None}
    result = calibrator.calibrate(candidates, CITABLE, findings, threshold)
    if result.outcome is Outcome.RCA:
        leader = result.ranked[0]
        assert result.verification_status is VerificationStatus.VERIFIED
        assert leader.verdict in (VerifierVerdict.SUPPORTED, VerifierVerdict.WEAKENED)
        assert leader.score_adjusted >= threshold
    for h in result.ranked:
        assert h.presentation is not Presentation.ROOT_CAUSE or h.rank == 1
        assert h.band is ConfidenceBand.from_score(h.score_adjusted)


# -- conflicting hypotheses (spec edge case) ---------------------------------------------------


def test_conflicting_hypotheses_within_margin_are_both_listed_with_a_distinguishing_step(
    calibrator,
) -> None:
    result = calibrator.calibrate(
        [cand(1, 0.80), cand(2, 0.75)],
        CITABLE,
        {
            1: verdict("SUPPORTED", untested="errors only on pods of ReplicaSet R"),
            2: verdict("SUPPORTED", untested="dependency latency rises first"),
        },
        THRESHOLD,
    )
    assert result.outcome is Outcome.RCA
    assert [h.presentation for h in result.ranked] == [
        Presentation.ROOT_CAUSE,
        Presentation.ALTERNATIVE,
    ]
    [step] = result.conflict_next_steps
    assert "H1 and H2" in step
    assert "ReplicaSet R" in step
    assert "dependency latency" in step


# -- the VERIFY phase drives the second pass (through the pipeline) ----------------------------


def _two_hypotheses(canned):
    return canned.hypotheses(
        canned.hypothesis("deploy broke checkout", confidence=0.8),
        canned.hypothesis("database saturation", confidence=0.6, category="CAPACITY"),
    )


async def test_refuted_leader_triggers_a_second_pass_on_the_new_leader(harness, canned) -> None:
    harness.model.script(
        TaskRole.PLANNER, canned.plan(canned.metrics_intent(), canned.logs_intent())
    )
    harness.model.script(TaskRole.ANALYST, _two_hypotheses(canned))
    harness.model.script(
        TaskRole.VERIFIER,
        canned.finding("REFUTED", contradicting=("E2",)),
        canned.finding("SUPPORTED"),
    )
    harness.model.default(TaskRole.SUMMARIZER, canned.summary())

    result = await harness.run()

    assert result.status is InvestigationStatus.COMPLETED
    assert result.outcome is Outcome.RCA
    assert result.verification_status is VerificationStatus.VERIFIED
    findings = harness.steps_of(TraceStepType.VERIFIER_FINDING)
    assert [(f.content["hypothesis"], f.content["verifyRound"]) for f in findings] == [
        (1, 1),
        (2, 2),
    ]
    h1, h2 = harness.rca.hypotheses
    assert h1.claim == "database saturation"
    assert h1.verifier_verdict is VerifierVerdict.SUPPORTED
    assert h2.verifier_verdict is VerifierVerdict.REFUTED
    assert harness.rca.report.rendered_json["hypotheses"][1]["presentation"] == "REFUTED"


async def test_second_pass_refuting_the_new_leader_is_insufficient_evidence(
    harness, canned
) -> None:
    harness.model.script(
        TaskRole.PLANNER, canned.plan(canned.metrics_intent(), canned.logs_intent())
    )
    harness.model.script(TaskRole.ANALYST, _two_hypotheses(canned))
    harness.model.script(TaskRole.VERIFIER, canned.finding("REFUTED"), canned.finding("REFUTED"))
    harness.model.default(TaskRole.SUMMARIZER, canned.summary())

    result = await harness.run()

    assert result.outcome is Outcome.INSUFFICIENT_EVIDENCE
    assert result.verification_status is VerificationStatus.VERIFIED
    assert all(h.verifier_verdict is VerifierVerdict.REFUTED for h in harness.rca.hypotheses)


async def test_second_pass_that_cannot_run_is_insufficient_evidence(harness, canned) -> None:
    harness.model.script(
        TaskRole.PLANNER, canned.plan(canned.metrics_intent(), canned.logs_intent())
    )
    harness.model.script(TaskRole.ANALYST, _two_hypotheses(canned))

    def refute_at_the_deadline(_prompt):
        harness.clock.set(canned.NOW + timedelta(seconds=436))  # VERIFY deadline is 435 s
        return canned.finding("REFUTED")

    harness.model.script(TaskRole.VERIFIER, refute_at_the_deadline)
    harness.model.default(TaskRole.SUMMARIZER, canned.summary())

    result = await harness.run()

    assert result.status is InvestigationStatus.COMPLETED
    assert result.outcome is Outcome.INSUFFICIENT_EVIDENCE
    # The leader was examined, so this is not "UNVERIFIED - partial".
    assert result.verification_status is VerificationStatus.VERIFIED
    lead, refuted = harness.rca.hypotheses
    assert lead.verifier_verdict is VerifierVerdict.NOT_VERIFIED
    assert refuted.verifier_verdict is VerifierVerdict.REFUTED
    assert harness.rca.report.rendered_json["hypotheses"][0]["presentation"] == "UNVERIFIED_LEAD"
    assert any(
        lim.problem is LimitationProblem.SECOND_VERIFICATION_NOT_RUN
        for lim in harness.end.limitations
    )
    assert "Root cause" not in harness.rca.report.rendered_markdown


async def test_conflicting_hypotheses_are_both_verified_in_the_first_pass(harness, canned) -> None:
    harness.model.script(
        TaskRole.PLANNER, canned.plan(canned.metrics_intent(), canned.logs_intent())
    )
    harness.model.script(
        TaskRole.ANALYST,
        canned.hypotheses(
            canned.hypothesis("deploy broke checkout", confidence=0.80),
            canned.hypothesis("database saturation", confidence=0.75, category="CAPACITY"),
        ),
    )
    harness.model.script(
        TaskRole.VERIFIER, canned.finding("SUPPORTED"), canned.finding("SUPPORTED", rank=2)
    )
    harness.model.default(TaskRole.SUMMARIZER, canned.summary())

    result = await harness.run()

    assert result.outcome is Outcome.RCA
    findings = harness.steps_of(TraceStepType.VERIFIER_FINDING)
    assert [(f.content["hypothesis"], f.content["rank"]) for f in findings] == [(1, 1), (2, 2)]
    assert [h.verifier_verdict for h in harness.rca.hypotheses] == [
        VerifierVerdict.SUPPORTED,
        VerifierVerdict.SUPPORTED,
    ]
    assert any("H1 and H2" in s for s in harness.rca.report.manual_next_steps)
