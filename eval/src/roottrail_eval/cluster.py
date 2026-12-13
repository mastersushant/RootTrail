"""The in-cluster suites' runtime: settings, database, kill switch, memory and the runner.

`roottrail_eval` may not import `roottrail_app` (import-linter), so the Jobs read the same
`ROOTTRAIL__*` environment as the runtime (the `roottrail-config` ConfigMap plus the DB URL and
mounted key files) through this small settings model:

- `ROOTTRAIL__DB__URL`: the runtime `roottrail_app` role (reads `benchmark_case` and memory,
  writes `benchmark_run`/`benchmark_result`); never the migrator (plan P1);
- `ROOTTRAIL__DB__GATE_URL`: the `roottrail_gate` role on the maintenance database, release gate
  only (scratch database `roottrail_gate_<release>`);
- `ROOTTRAIL__MODELS`: `roottrail.models` (R7), for the embedding route and the routing version;
- `ROOTTRAIL__REDACTION__HMAC_KEY_FILE`, `ROOTTRAIL__KILL_SWITCH__MAX_STALENESS`,
  `ROOTTRAIL__MEMORY__PROMOTION__*`, `ROOTTRAIL__BENCHMARK__RELEASE_GATE__TOLERANCE`.
"""

import asyncio
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from pathlib import Path
from typing import Final

from pydantic import BaseModel, Field, SecretStr
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from roottrail_domain.clock import SystemClock
from roottrail_eval.pilot_cases import MemoryView
from roottrail_eval.pilot_store import PilotStore
from roottrail_eval.pilot_suite_runner import PilotSuiteRunner
from roottrail_eval.replayers import MemoryLeadRetriever, RetrievalReplayer
from roottrail_investigation.pipeline.investigation_pipeline import model_routing_version
from roottrail_investigation.pipeline.settings import PipelineSettings
from roottrail_knowledge.memory import ReplayMemoryView, SimilarIncidentRetriever
from roottrail_knowledge.memory.memory_promotion_settings import MemorySettings
from roottrail_llm.gateway import EmbeddingGateway
from roottrail_llm.profiles import ModelProfilesSettings
from roottrail_safety.killswitch import (
    KillSwitchGuard,
    KillSwitchListener,
    KillSwitchSettings,
    KillSwitchState,
)
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

__all__ = ["ClusterSuite", "EvalSettings", "cluster_suite"]

DEFAULT_HMAC_KEY_FILE: Final = Path("/var/run/secrets/roottrail/redaction-hmac/key")


class _Db(BaseModel):
    url: SecretStr | None = None
    gate_url: SecretStr | None = None


class _Redaction(BaseModel):
    hmac_key_file: Path = DEFAULT_HMAC_KEY_FILE


class _KillSwitch(BaseModel):
    max_staleness: timedelta = timedelta(seconds=6)


class _ReleaseGate(BaseModel):
    tolerance: Decimal = Field(default=Decimal("0.0"), ge=Decimal(0), le=Decimal("0.05"))


class _Benchmark(BaseModel):
    release_gate: _ReleaseGate = _ReleaseGate()


class EvalSettings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="ROOTTRAIL__", env_nested_delimiter="__", extra="ignore", frozen=True
    )

    db: _Db = _Db()
    models: ModelProfilesSettings | None = None
    redaction: _Redaction = _Redaction()
    kill_switch: _KillSwitch = _KillSwitch()
    memory: MemorySettings = MemorySettings()
    benchmark: _Benchmark = _Benchmark()

    def require_db_url(self) -> str:
        if self.db.url is None:
            msg = "ROOTTRAIL__DB__URL is required for the in-cluster suites"
            raise ValueError(msg)
        return self.db.url.get_secret_value()

    def require_models(self) -> ModelProfilesSettings:
        if self.models is None:
            msg = "ROOTTRAIL__MODELS (roottrail.models) is required for the in-cluster suites"
            raise ValueError(msg)
        return self.models

    def redactor(self) -> PipelineRedactor:
        key = self.redaction.hmac_key_file
        data = key.read_bytes().strip() if key.is_file() else b""
        if not data:
            msg = f"redaction HMAC key file {key} is missing or empty"
            raise ValueError(msg)
        return PipelineRedactor(HmacPseudonymiser(data))


def _replay_view(view: MemoryView) -> ReplayMemoryView:
    return ReplayMemoryView(
        include_batch_id=view.include_batch_id,
        exclude_investigation_ids=view.exclude_investigation_ids,
        exclude_historical_incident_ids=view.exclude_historical_incident_ids,
    )


@dataclass(frozen=True, slots=True)
class ClusterSuite:
    engine: AsyncEngine
    store: PilotStore
    runner: PilotSuiteRunner
    guard: KillSwitchGuard
    redactor: PipelineRedactor
    embedder: EmbeddingGateway


@asynccontextmanager
async def cluster_suite(settings: EvalSettings, release: str) -> AsyncGenerator[ClusterSuite]:
    """Engine, kill-switch listener (fail closed until the first read) and the pilot runner."""
    url = settings.require_db_url()
    models = settings.require_models()
    redactor = settings.redactor()
    clock = SystemClock()
    engine = create_async_engine(url, pool_size=2, max_overflow=2)
    state = KillSwitchState(
        clock, KillSwitchSettings(max_staleness=settings.kill_switch.max_staleness)
    )
    guard = KillSwitchGuard(state)
    conninfo = make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)
    listener = asyncio.create_task(KillSwitchListener.from_conninfo(state, conninfo).run())
    try:
        for _ in range(50):  # the first read confirms the state (fail closed before it)
            if state.confirmed:
                break
            await asyncio.sleep(0.1)
        embedder = EmbeddingGateway.from_settings(models)
        retriever = SimilarIncidentRetriever(
            engine, embedder, clock, redactor=redactor, kill_switch=guard
        )
        store = PilotStore(engine)
        leads = MemoryLeadRetriever(
            lambda view: retriever.with_view(_replay_view(view)), store.service_id
        )
        runner = PilotSuiteRunner(
            store,
            RetrievalReplayer(leads),
            leads,
            guard,
            clock,
            release=release,
            routing_version=model_routing_version(
                PipelineSettings(routes_fingerprint=models.routing_fingerprint())
            ),
        )
        yield ClusterSuite(engine, store, runner, guard, redactor, embedder)
    finally:
        listener.cancel()
        with suppress(asyncio.CancelledError):
            await listener
        await engine.dispose()
