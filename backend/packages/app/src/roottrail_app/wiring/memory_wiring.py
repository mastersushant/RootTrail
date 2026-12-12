"""Composition of the worker's memory-embedding task (T141; FR-042, plan P15).

`build_memory_embedding_task` builds the task over the `EmbeddingGateway` (the `embedding` role's
profile, endpoints validated against the allowed CIDRs), the kill switch and the redaction re-scan;
the worker runtime schedules it every 30 s and wakes it on `NOTIFY roottrail_memory_entry`.
`roottrail-api` never imports this module: it has no model access. (`MemoryWriter`, which never
embeds, is built where it is used: the investigation wiring and the API's grading endpoint.)
"""

from typing import Final

import httpx2
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_domain.clock import Clock
from roottrail_knowledge.memory import MEMORY_EMBEDDING_INTERVAL, MemoryEmbeddingTask
from roottrail_llm.gateway import EmbeddingGateway
from roottrail_llm.profiles import HostResolver, ModelProfilesSettings, system_resolver
from roottrail_safety.killswitch import KillSwitchGuard
from roottrail_safety.redaction import PipelineRedactor

__all__ = ["MEMORY_EMBEDDING_INTERVAL", "MEMORY_EMBEDDING_TASK_NAME", "build_memory_embedding_task"]

MEMORY_EMBEDDING_TASK_NAME: Final = "memory-embedding"
"""Scheduler name of the task (interval `MEMORY_EMBEDDING_INTERVAL`, 30 s)."""


def build_memory_embedding_task(
    models: ModelProfilesSettings,
    engine: AsyncEngine,
    clock: Clock,
    *,
    kill_switch: KillSwitchGuard,
    redactor: PipelineRedactor,
    resolver: HostResolver = system_resolver,
    http_client: httpx2.AsyncClient | None = None,
) -> MemoryEmbeddingTask:
    gateway = EmbeddingGateway.from_settings(models, resolver=resolver, http_client=http_client)
    return MemoryEmbeddingTask(engine, gateway, clock, kill_switch=kill_switch, scanner=redactor)
