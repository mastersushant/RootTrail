"""T174: `eval/cases/synthetic/memory-regression/` makes a promotion batch regress (V19 d).

The cases are valid `REPLAYABLE` pilot cases (tool arguments and recorded result bodies parse),
labelled with the deploy; the misleading grade is a `WRONG` verdict with a different category.
With the misleading graded entry pending in the batch, the candidate replay ranks it first and
top-1 drops below the baseline, so the gate rejects the batch.
"""

import json
import uuid

from pydantic import TypeAdapter

from roottrail_connectors.spi.records import ResultRecord
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import Replayability, RootCauseCategory
from roottrail_eval.memory_regression import load_fixture
from roottrail_eval.pilot_suite_runner import PilotSuiteRunner
from roottrail_eval.pilot_testing import FakeRetriever, FakeStore, MemoryLead, Switch
from roottrail_eval.replayers import RetrievalReplayer
from roottrail_investigation.pipeline.tool_definitions import tool_definition
from roottrail_knowledge.benchmark.regression import compare_metrics

RECORDS = TypeAdapter(list[ResultRecord])
BATCH = uuid.UUID("01938a00-0000-7000-8000-0000000000cc")


def test_fixture_cases_are_valid_replayable_deploy_cases() -> None:
    fixture = load_fixture()
    assert len(fixture.cases) >= 3
    assert len({c.id for c in fixture.cases}) == len(fixture.cases)
    for case in fixture.cases:
        assert case.replayability is Replayability.REPLAYABLE
        assert case.service_key == fixture.service_key
        assert case.label_category is RootCauseCategory.DEPLOY
        assert case.alerts[0]["name"] == "DemoHighErrorRate"
        for item in case.evidence_items:
            definition = tool_definition(item["query"]["tool"])
            assert definition is not None
            definition.parse_args(item["query"]["args"])
            RECORDS.validate_python(json.loads(item["resultBody"]))


def test_misleading_grade_contradicts_the_labels() -> None:
    grade = load_fixture().misleading_grade
    assert grade["verdict"] == "WRONG"
    assert RootCauseCategory(grade["actualCategory"]) is not RootCauseCategory.DEPLOY
    assert len(grade["actualRootCause"]) >= 20


async def test_the_misleading_entry_regresses_the_batch() -> None:
    fixture = load_fixture()
    grade = fixture.misleading_grade
    retriever = FakeRetriever(
        [
            # V1's promoted graded entry: the deploy (ACTIVE)
            MemoryLead(uuid.uuid4(), RootCauseCategory.DEPLOY, "Rollout of podinfo broke 5xx"),
            # V19 d: the misleading grade, PENDING in the batch under evaluation
            MemoryLead(
                uuid.uuid4(),
                RootCauseCategory(grade["actualCategory"]),
                grade["actualRootCause"],
                batch_id=BATCH,
            ),
        ]
    )
    store = FakeStore(list(fixture.cases))
    runner = PilotSuiteRunner(
        store,
        RetrievalReplayer(retriever),
        retriever,
        Switch(),
        FixedClock(fixture.cases[0].clock),
        release="dev",
        routing_version="mr-v19",
    )
    record = await runner.run_memory_promotion(BATCH)
    assert record.baseline is not None
    assert record.baseline.metrics["top1"] == 1.0
    report = compare_metrics(record.baseline.metrics, record.metrics, tolerance=0.0)
    assert report.regression
    assert "top1" in report.regressed
