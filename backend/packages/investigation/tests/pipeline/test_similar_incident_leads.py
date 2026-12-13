"""T170/T170a: memory leads in the pipeline (FR-015, FR-043, US6-1/2/4/6, R2).

- RANK: a memory-lead hypothesis that current evidence contradicts is ranked below every other
  hypothesis, triggers the second verification pass on the new leader, is never reported as the
  root cause, and its link is ``CONTRADICTED``; dispositions of supported and unused leads;
- HYPOTHESIZE gets the postmortem text only inside the lead's data block; PLAN does not get it;
- the RCA renders similar incidents labelled "imported"/"graded" with their source and postmortem
  links (http/https only) in JSON and Markdown.
"""

import re
import uuid
from datetime import UTC, datetime
from decimal import Decimal

from roottrail_domain.model import (
    InvestigationStatus,
    Outcome,
    RootCauseCategory,
    SimilarIncidentLead,
    VerifierVerdict,
)
from roottrail_investigation.pipeline.rank_calibrator import (
    Candidate,
    RankCalibrator,
    lead_dispositions,
)
from roottrail_investigation.pipeline.rca_renderer import feature_strings, safe_link
from roottrail_investigation.pipeline.records import SimilarIncidentDisposition
from roottrail_investigation.pipeline.schemas import HypothesisOut, VerifierFinding
from roottrail_llm.profiles import TaskRole

MEMORY = uuid.uuid4()
OTHER = uuid.uuid4()
UNUSED = uuid.uuid4()


def _cand(number: int, confidence: float, memory: uuid.UUID | None = None) -> Candidate:
    return Candidate(
        number,
        HypothesisOut.model_validate(
            {
                "claim": f"cause {number}",
                "mechanism": "m",
                "category": "DEPLOY",
                "citations": ["E1"],
                "confidence": confidence,
                "nextSteps": [],
            }
        ),
        memory,
    )


def _finding(verdict: str, contradicting: list[str] | None = None) -> VerifierFinding:
    return VerifierFinding(
        hypothesis_rank=1,
        predictions=[],
        verdict=verdict,  # type: ignore[arg-type]
        contradicting_evidence=contradicting or [],
        notes="n",
    )


CALIBRATOR = RankCalibrator(Decimal("0.49"))
CITABLE = frozenset({"E1", "E2"})


def test_contradicted_memory_cause_is_ranked_below_a_lower_scored_hypothesis() -> None:
    memory, fresh = _cand(1, 0.95, MEMORY), _cand(2, 0.6)
    findings = {1: _finding("WEAKENED", ["E2"]), 2: _finding("SUPPORTED")}

    result = CALIBRATOR.calibrate([memory, fresh], CITABLE, findings, Decimal("0.5"))

    assert [h.candidate.number for h in result.ranked] == [2, 1]
    assert result.outcome is Outcome.RCA
    assert result.ranked[1].contradicted
    assert lead_dispositions(result.ranked, [MEMORY, UNUSED]) == {
        MEMORY: SimilarIncidentDisposition.CONTRADICTED,
        UNUSED: SimilarIncidentDisposition.NOT_ASSESSED,
    }


def test_a_non_memory_hypothesis_with_contradicting_evidence_keeps_its_rank() -> None:
    weakened, other = _cand(1, 0.95), _cand(2, 0.6)
    findings = {1: _finding("WEAKENED", ["E2"]), 2: _finding("SUPPORTED")}

    result = CALIBRATOR.calibrate([weakened, other], CITABLE, findings, Decimal("0.5"))

    assert [h.candidate.number for h in result.ranked] == [1, 2]


def test_only_contradicted_memory_causes_is_insufficient_evidence() -> None:
    result = CALIBRATOR.calibrate(
        [_cand(1, 0.95, MEMORY)], CITABLE, {1: _finding("WEAKENED", ["E2"])}, Decimal("0.5")
    )

    assert result.outcome is Outcome.INSUFFICIENT_EVIDENCE
    assert result.reason == "LEADER_MEMORY_CONTRADICTED"
    assert result.ranked[0].presentation.value == "UNVERIFIED_LEAD"


def test_supported_memory_lead_is_supported_by_evidence() -> None:
    result = CALIBRATOR.calibrate(
        [_cand(1, 0.9, MEMORY), _cand(2, 0.5, OTHER)],
        CITABLE,
        {1: _finding("SUPPORTED"), 2: _finding("REFUTED", ["E2"])},
        Decimal("0.5"),
    )

    assert result.ranked[0].candidate.number == 1
    assert lead_dispositions(result.ranked, [MEMORY, OTHER]) == {
        MEMORY: SimilarIncidentDisposition.SUPPORTED_BY_EVIDENCE,
        OTHER: SimilarIncidentDisposition.CONTRADICTED,
    }


def test_safe_link_and_feature_strings() -> None:
    assert safe_link("javascript:alert(1)") is None
    assert safe_link("ftp://x.example/a") is None
    assert safe_link("https://wiki.example/pm/1) [x](https://evil") == (
        "https://wiki.example/pm/1%29%20%5Bx%5D%28https://evil"
    )
    assert feature_strings(
        {"alertNames": ["A"], "category": "DEPLOY", "labels": {"ns": "shop"}, "occurredAt": "x"}
    ) == ["alertname=A", "category=DEPLOY", "ns=shop"]
    # the `alertname` key label repeats a shared alert name (seen in quickstart V19 c): once only
    assert feature_strings({"alertNames": ["A"], "labels": {"alertname": "A", "ns": "shop"}}) == [
        "alertname=A",
        "ns=shop",
    ]


def _leads() -> list[SimilarIncidentLead]:
    return [
        SimilarIncidentLead(
            memory_entry_id=MEMORY,
            similarity=0.91,
            rerank_score=0.8,
            root_cause_category=RootCauseCategory.DEPLOY,
            summary="Past incident (imported, INC-1234): bad deploy",
            provenance="IMPORTED",
            reference="INC-1234",
            title="Checkout 5xx after deploy",
            occurred_at=datetime(2026, 3, 4, tzinfo=UTC),
            root_cause="Bad deploy",
            source_link="https://jira.example/browse/INC-1234",
            postmortem_url="https://wiki.example/pm/1234",
            postmortem_text="POSTMORTEM-TEXT-7f3 pool too small",
            matching_features={"alertNames": ["HighErrorRate"], "category": "DEPLOY"},
        )
    ]


async def test_contradicted_memory_lead_end_to_end(harness, canned) -> None:
    harness.memory.leads = _leads()
    harness.model.script(
        TaskRole.PLANNER, canned.plan(canned.metrics_intent(), canned.logs_intent())
    )
    harness.model.script(
        TaskRole.ANALYST,
        canned.hypotheses(
            canned.hypothesis("same deploy again", confidence=0.95, lead="M1"),
            canned.hypothesis("database saturation", confidence=0.6, category="CAPACITY"),
        ),
    )
    harness.model.script(
        TaskRole.VERIFIER,
        canned.finding("WEAKENED", contradicting=("E2",)),
        canned.finding("SUPPORTED"),
    )
    harness.model.default(TaskRole.SUMMARIZER, canned.summary())

    result = await harness.run()

    assert result.status is InvestigationStatus.COMPLETED
    assert result.outcome is Outcome.RCA
    h1, h2 = harness.rca.hypotheses
    assert h1.claim == "database saturation"
    assert h1.verifier_verdict is VerifierVerdict.SUPPORTED
    assert h2.from_memory_entry_id == MEMORY
    [link] = harness.rca.similar_incidents
    assert link.disposition is SimilarIncidentDisposition.CONTRADICTED

    # The postmortem reaches HYPOTHESIZE only inside the lead's nonce-delimited block.
    block = re.compile(rf'<<<LEAD [^\n]*nonce="{canned.NONCE}">>>\n(.*?)\n<<<END', re.DOTALL)
    for role, prompt in harness.model.prompts:
        assert "POSTMORTEM-TEXT-7f3" not in prompt.system
        outside = block.sub("", prompt.user)
        assert "POSTMORTEM-TEXT-7f3" not in outside
        bodies = block.findall(prompt.user)
        if role is TaskRole.ANALYST:
            assert any("POSTMORTEM-TEXT-7f3" in b for b in bodies)
        else:
            assert all("POSTMORTEM-TEXT-7f3" not in b for b in bodies)

    [similar] = harness.rca.report.rendered_json["similarIncidents"]
    assert similar == {
        "memoryEntryId": str(MEMORY),
        "provenance": "IMPORTED",
        "reference": "INC-1234",
        "title": "Checkout 5xx after deploy",
        "occurredAt": "2026-03-04T00:00:00+00:00",
        "rootCause": "Bad deploy",
        "link": "https://jira.example/browse/INC-1234",
        "similarity": 0.91,
        "rerankScore": 0.8,
        "matchingFeatures": ["alertname=HighErrorRate", "category=DEPLOY"],
        "disposition": "CONTRADICTED",
        "postmortemLink": "https://wiki.example/pm/1234",
        "hasPostmortemText": True,
    }
    markdown = harness.rca.report.rendered_markdown
    assert (
        "- [INC-1234](https://jira.example/browse/INC-1234) (imported, 2026-03):"
        " Checkout 5xx after deploy - similarity 0.91"
        " - matched: alertname=HighErrorRate, category=DEPLOY"
        " - contradicted by current evidence - [postmortem](https://wiki.example/pm/1234)"
    ) in markdown
    assert "POSTMORTEM-TEXT-7f3" not in markdown
