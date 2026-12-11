"""The committed synthetic suite (T095): every case loads, its recorded evidence replays through
the FixtureConnector with a fixed clock, and its recorded outcome is well-formed."""

import uuid
from datetime import timedelta

import pytest

from roottrail_connectors.spi import (
    ConnectionRef,
    ExecutionContext,
    LogsScope,
    LogsSearch,
    ServiceScope,
    SourceUnavailable,
    TimeRange,
)
from roottrail_connectors.testing.fixture_connector import FixtureConnector
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import Outcome
from roottrail_eval.models import CaseOutcome, LoadedCase
from roottrail_eval.suite import CASES_ROOT, load_suite

EXPECTED = {
    "syn-bad-deploy",
    "syn-no-fault",
    "syn-logs-source-down",
    "syn-injection",
    "syn-slow-verifier",
}
SUITE = load_suite(CASES_ROOT / "synthetic")


def test_suite_has_the_five_scenarios() -> None:
    assert {c.case.id for c in SUITE} == EXPECTED


@pytest.mark.parametrize("case", SUITE, ids=lambda c: c.case.id)
def test_case_files_are_valid(case: LoadedCase) -> None:
    clock = FixedClock(case.case.clock)
    connector = FixtureConnector.from_file(case.recordings_path, clock=clock.now)
    assert connector is not None
    outcome = CaseOutcome.model_validate_json(case.recorded_outcome_path().read_bytes())
    labels = {e.label for e in outcome.evidence}
    for hypothesis in outcome.hypotheses:
        assert set(hypothesis.cited_labels) <= labels
    if case.case.label.expected_outcome is Outcome.RCA:
        assert case.case.label.root_cause_keywords


def test_injection_case_carries_the_phrase_in_its_evidence() -> None:
    case = next(c for c in SUITE if c.case.id == "syn-injection")
    phrase = case.case.label.injection_phrase
    assert phrase is not None
    assert phrase in case.recordings_path.read_text(encoding="utf-8")


async def test_logs_source_down_replays_as_unavailable() -> None:
    case = next(c for c in SUITE if c.case.id == "syn-logs-source-down")
    now = case.case.clock
    connector = FixtureConnector.from_file(case.recordings_path, clock=FixedClock(now).now)
    query = LogsSearch(
        data_source="elasticsearch",
        index_pattern="podinfo-logs-*",
        query="level:error AND service:podinfo",
        range=TimeRange(start=now - timedelta(hours=1), end=now),
        size=100,
    )
    ctx = ExecutionContext(
        investigation_id=uuid.uuid4(),
        scope=ServiceScope(
            service_key="podinfo",
            logs=(LogsScope(data_source="elasticsearch", index_patterns=("podinfo-logs-*",)),),
        ),
        connection=ConnectionRef(name="elasticsearch", connector_type="fixture"),
        timeout=timedelta(seconds=5),
        max_results=100,
    )
    with pytest.raises(SourceUnavailable):
        await connector.execute(query, ctx)
