"""`roottrail-eval run --suite memory-promotion` (T175b; FR-042, research R22).

The `roottrail-memory-promotion` CronJob's entry point: one `MemoryPromotionService.run_scheduled`
cycle (close the `OPEN` batch, embed what is left, replay, decide) with `PilotSuiteRunner` as its
`MemoryPromotionSuiteRunner` (paired baseline/candidate replay under one routing version,
leave-one-out, kill switch). Exit code 1 only for a `FAILED` cycle; `EMPTY` and `BUSY` are 0.
"""

from roottrail_domain.clock import SystemClock
from roottrail_eval.cluster import EvalSettings, cluster_suite
from roottrail_knowledge.benchmark.memory_promotion_service import (
    MemoryPromotionService,
    PromotionDecision,
    PromotionOutcome,
)
from roottrail_knowledge.memory import MemoryEmbeddingTask

__all__ = ["exit_code", "run_memory_promotion"]


def exit_code(outcome: PromotionOutcome) -> int:
    return 1 if outcome.decision is PromotionDecision.FAILED else 0


async def run_memory_promotion(settings: EvalSettings, release: str) -> PromotionOutcome:
    async with cluster_suite(settings, release) as suite:
        clock = SystemClock()
        promotion = settings.memory.promotion
        service = MemoryPromotionService(
            suite.engine,
            clock,
            suite.redactor,
            tolerance=promotion.tolerance,
            evaluation_timeout=promotion.evaluation_timeout,
        )
        embedder = MemoryEmbeddingTask(
            suite.engine, suite.embedder, clock, kill_switch=suite.guard, scanner=suite.redactor
        )
        return await service.run_scheduled(suite.runner, embedder)
