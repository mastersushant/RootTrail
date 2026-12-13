"""In-memory doubles of the pilot suites (tests only): run store, replayer, lead retriever."""

import uuid
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from datetime import datetime

from roottrail_domain.model import (
    BenchmarkGateStatus,
    BenchmarkMemoryScope,
    BenchmarkRunStatus,
    BenchmarkSuite,
    RootCauseCategory,
    SimilarIncidentLead,
)
from roottrail_eval.models import CaseOutcome
from roottrail_eval.pilot_cases import MemoryView, PilotCase, PilotScore
from roottrail_knowledge.benchmark.ports import BenchmarkRunRecord


@dataclass
class StoredRun:
    record: BenchmarkRunRecord
    results: dict[uuid.UUID, PilotScore] = field(default_factory=dict[uuid.UUID, PilotScore])
    report: Mapping[str, object] | None = None
    markdown: str | None = None
    published_at: datetime | None = None


class FakeStore:
    def __init__(self, cases: Sequence[PilotCase]) -> None:
        self.cases = list(cases)
        self.runs: dict[uuid.UUID, StoredRun] = {}
        self.order: list[uuid.UUID] = []

    async def active_cases(self) -> list[PilotCase]:
        return list(self.cases)

    async def service_id(self, service_key: str) -> uuid.UUID | None:
        return uuid.uuid5(uuid.NAMESPACE_DNS, service_key)

    async def create_run(
        self,
        *,
        suite: BenchmarkSuite,
        release: str,
        routing_version: str,
        scope: BenchmarkMemoryScope,
        started_at: datetime,
        batch_id: uuid.UUID | None = None,
        baseline_run_id: uuid.UUID | None = None,
        prompt_set_sha: str | None = None,
    ) -> uuid.UUID:
        del started_at, prompt_set_sha
        run_id = uuid.uuid4()
        self.runs[run_id] = StoredRun(
            BenchmarkRunRecord(
                id=run_id,
                suite=suite,
                status=BenchmarkRunStatus.RUNNING,
                release_version=release,
                model_routing_version=routing_version,
                memory_scope=scope,
                memory_promotion_batch_id=batch_id,
                baseline_run_id=baseline_run_id,
            )
        )
        self.order.append(run_id)
        return run_id

    async def add_result(self, run_id: uuid.UUID, score: PilotScore, trace_ref: str | None) -> None:
        del trace_ref
        self.runs[run_id].results[score.case_id] = score

    async def finish_run(
        self,
        run_id: uuid.UUID,
        *,
        status: BenchmarkRunStatus,
        finished_at: datetime,
        metrics: Mapping[str, float | None],
        case_count: int,
        failure_reason: str | None = None,
    ) -> None:
        del finished_at
        stored = self.runs[run_id]
        stored.record = replace(
            stored.record,
            status=status,
            metrics=dict(metrics),
            case_count=case_count,
            failure_reason=failure_reason,
        )

    async def set_gate(
        self,
        run_id: uuid.UUID,
        *,
        gate: BenchmarkGateStatus,
        regression: bool | None,
        baseline_run_id: uuid.UUID | None,
        report: Mapping[str, object],
        markdown: str,
        published_at: datetime | None,
    ) -> None:
        stored = self.runs[run_id]
        stored.record = replace(
            stored.record,
            gate_status=gate,
            regression=regression,
            baseline_run_id=baseline_run_id or stored.record.baseline_run_id,
        )
        stored.report, stored.markdown, stored.published_at = report, markdown, published_at

    async def run(self, run_id: uuid.UUID) -> BenchmarkRunRecord | None:
        stored = self.runs.get(run_id)
        return stored.record if stored else None

    async def latest_runs(
        self,
        *,
        suite: BenchmarkSuite,
        release: str | None = None,
        gates: Sequence[BenchmarkGateStatus] = (),
        exclude_release: str | None = None,
    ) -> list[BenchmarkRunRecord]:
        return [
            self.runs[i].record
            for i in reversed(self.order)
            if self.runs[i].record.suite is suite
            and self.runs[i].record.status is BenchmarkRunStatus.COMPLETED
            and (release is None or self.runs[i].record.release_version == release)
            and (exclude_release is None or self.runs[i].record.release_version != exclude_release)
            and (not gates or self.runs[i].record.gate_status in gates)
        ]

    async def matches(self, run_id: uuid.UUID) -> dict[uuid.UUID, tuple[bool | None, bool | None]]:
        return {c: (s.top1, s.top3) for c, s in self.runs[run_id].results.items()}


@dataclass
class MemoryLead:
    """A memory entry the fake retriever can return."""

    entry_id: uuid.UUID
    category: RootCauseCategory
    summary: str
    batch_id: uuid.UUID | None = None
    """`None` = ACTIVE; else PENDING in that batch."""
    investigation_id: uuid.UUID | None = None
    historical_incident_id: uuid.UUID | None = None


class FakeRetriever:
    """Returns the visible entries of a view, in the given order (candidate batch entries first)."""

    def __init__(self, entries: Sequence[MemoryLead]) -> None:
        self.entries = list(entries)
        self.views: list[MemoryView] = []

    async def leads(
        self, case: PilotCase, view: MemoryView, limit: int
    ) -> Sequence[SimilarIncidentLead]:
        del case
        self.views.append(view)
        visible = [
            e
            for e in self.entries
            if (e.batch_id is None or e.batch_id == view.include_batch_id)
            and e.investigation_id not in view.exclude_investigation_ids
            and e.historical_incident_id not in view.exclude_historical_incident_ids
        ]
        visible.sort(key=lambda e: e.batch_id is None)
        return [
            SimilarIncidentLead(
                memory_entry_id=e.entry_id,
                similarity=0.9,
                root_cause_category=e.category,
                summary=e.summary,
            )
            for e in visible[:limit]
        ]


class FakeReplayer:
    name = "fake"

    def __init__(self, outcome: Callable[[PilotCase, MemoryView], CaseOutcome]) -> None:
        self._outcome = outcome
        self.calls: list[tuple[uuid.UUID, MemoryView]] = []

    async def replay(self, case: PilotCase, view: MemoryView) -> CaseOutcome:
        self.calls.append((case.id, view))
        return self._outcome(case, view)


class Switch:
    def __init__(self) -> None:
        self.blocked = False

    def is_blocked(self, service_id: uuid.UUID | None = None) -> bool:
        del service_id
        return self.blocked
