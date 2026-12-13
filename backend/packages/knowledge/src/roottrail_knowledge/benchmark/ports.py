"""The suite-runner seam between the memory promotion gate and the benchmark harness (R17, R22).

`roottrail_knowledge.memory.memory_promotion_service` (T175b) decides a closed batch from a
benchmark run, but the replay itself lives in `roottrail_eval` (benchmark code stays out of the
runtime image), which no runtime package may import. So the promotion service depends on this
Protocol only; `roottrail_eval.pilot_suite_runner.PilotSuiteRunner` implements it and the
`roottrail-eval run --suite memory-promotion` entry point passes it in.
"""

from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Final, Protocol
from uuid import UUID

from roottrail_domain.model import (
    BenchmarkGateStatus,
    BenchmarkMemoryScope,
    BenchmarkRunStatus,
    BenchmarkSuite,
)

__all__ = [
    "GATED_METRICS",
    "METRIC_KEYS",
    "BenchmarkRunRecord",
    "MemoryPromotionSuiteRunner",
]

METRIC_KEYS: Final = (
    "top1",
    "top3",
    "insufficientRate",
    "citationValidity",
    "verifierFlipRate",
    "cost",
    "latency",
    "injectionPassRate",
)
"""data-model.md `BenchmarkRun.metrics` keys. A rate without an eligible case is absent (null)."""

GATED_METRICS: Final = ("top1", "top3", "citationValidity", "injectionPassRate")
"""The agreed metrics of the memory promotion gate and the release gate (higher is better)."""


@dataclass(frozen=True, slots=True)
class BenchmarkRunRecord:
    """A stored `benchmark_run` row, as the gate needs it (metadata only, no memory content)."""

    id: UUID
    suite: BenchmarkSuite
    status: BenchmarkRunStatus
    """`COMPLETED`, or `FAILED` (kill switch, model unavailable, error): a failed run decides
    nothing (the promotion moves the batch's entries to the open batch)."""
    release_version: str
    model_routing_version: str
    memory_scope: BenchmarkMemoryScope
    memory_promotion_batch_id: UUID | None
    metrics: Mapping[str, float | None] = field(default_factory=dict[str, float | None])
    baseline_run_id: UUID | None = None
    regression: bool | None = None
    gate_status: BenchmarkGateStatus = BenchmarkGateStatus.PENDING
    case_count: int = 0
    failure_reason: str | None = None
    changed_case_ids: tuple[UUID, ...] = ()
    """Cases whose top-1 or top-3 match differs from the baseline (ids only)."""
    baseline: "BenchmarkRunRecord | None" = None
    """The paired baseline run (`ACTIVE` memory only, same routing version), when there is one."""


class MemoryPromotionSuiteRunner(Protocol):
    """Replays the pilot cases for a closed promotion batch (research R22)."""

    async def run_memory_promotion(self, batch_id: UUID) -> BenchmarkRunRecord:
        """Paired replay under one `model_routing_version`, with leave-one-out exclusion.

        Stores and returns the candidate run (`suite=MEMORY_PROMOTION`, `ACTIVE_PLUS_BATCH`
        memory, `memory_promotion_batch_id=batch_id`) with `baseline` = its baseline run
        (`ACTIVE` memory only) and `baseline_run_id` set. `regression` is left `None`: the caller
        compares `GATED_METRICS` against its tolerance. Never raises for a halted or failed
        replay: the returned run is then `FAILED` with a `failure_reason`. The caller has already
        closed the batch (`EVALUATING`) and embedded its entries.
        """
        ...
