"""Regression check of a benchmark run against its baseline (Principle IV, FR-042, R17, R22).

A run regresses when any agreed metric (`GATED_METRICS`: top-1, top-3, citation validity,
injection pass rate) is lower than the baseline's by more than `tolerance`. A metric missing on
either side (no eligible case) is reported but never counts as a regression.
"""

from collections.abc import Mapping
from dataclasses import dataclass

from roottrail_knowledge.benchmark.ports import GATED_METRICS

__all__ = ["MetricDelta", "RegressionReport", "compare_metrics"]


@dataclass(frozen=True, slots=True)
class MetricDelta:
    baseline: float | None
    candidate: float | None

    @property
    def delta(self) -> float | None:
        if self.baseline is None or self.candidate is None:
            return None
        return round(self.candidate - self.baseline, 4)


@dataclass(frozen=True, slots=True)
class RegressionReport:
    regression: bool
    metrics: Mapping[str, MetricDelta]
    regressed: tuple[str, ...]

    def as_json(self) -> dict[str, dict[str, float | None]]:
        """`MemoryPromotionBatch.report` shape: `{metric: {baseline, candidate, delta}}`."""
        return {
            name: {"baseline": d.baseline, "candidate": d.candidate, "delta": d.delta}
            for name, d in self.metrics.items()
        }


def compare_metrics(
    baseline: Mapping[str, float | None],
    candidate: Mapping[str, float | None],
    tolerance: float,
) -> RegressionReport:
    if tolerance < 0:
        msg = "tolerance must not be negative"
        raise ValueError(msg)
    deltas = {name: MetricDelta(baseline.get(name), candidate.get(name)) for name in GATED_METRICS}
    # A small epsilon keeps a 4-decimal rounding artefact from counting as a drop.
    regressed = tuple(
        name for name, d in deltas.items() if d.delta is not None and d.delta < -(tolerance + 1e-9)
    )
    return RegressionReport(regression=bool(regressed), metrics=deltas, regressed=regressed)
