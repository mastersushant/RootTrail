"""T131a/T141a: a grade through the API reaches incident memory with redacted content only.

The grading API runs with the production memory sink (`MemoryWriter`, as `api_main` wires it).
A web grade whose actual cause and postmortem carry a canary secret, an e-mail address and a
token in the link's query string writes a `PENDING` `GRADED_INVESTIGATION` entry, without an
embedding, whose root cause, postmortem and signature hold the redacted grade texts; the worker's
memory-embedding task then sends only that redacted signature to the embedding model.
`api_main.build_resources` passes a `MemoryWriter` to the grading endpoint.
"""

import uuid
from collections.abc import AsyncIterator, Sequence
from contextlib import asynccontextmanager
from datetime import UTC, datetime

import httpx
import pytest
from pydantic import SecretStr
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.api.grading import build_grading
from roottrail_app.api_main import ApiResources, build_resources, create_app
from roottrail_app.config import Settings
from roottrail_app.config.db_settings import DbSettings
from roottrail_app.config.redaction_settings import RedactionSettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.group_service_access_policy import GroupServiceAccessPolicy
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES
from roottrail_app.testing.grading import (
    CANARY,
    EMAIL,
    LIFETIMES,
    SECURITY,
    GradingApi,
    RecordingMemorySink,
    rows,
    seed,
)
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_domain.clock import FixedClock, SystemClock
from roottrail_knowledge.benchmark.graded_case_builder import GradedCaseBuilder
from roottrail_knowledge.memory import MemoryEmbeddingTask, MemoryEntryBuilder, MemoryWriter
from roottrail_llm.messages import EmbeddingReply, TokenUsage
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

pytestmark = pytest.mark.integration

URL_TOKEN = "s3cr3tT0kenValue42"  # noqa: S105 - test-only token
SECRETS = (CANARY, EMAIL, URL_TOKEN)
REDACTOR = PipelineRedactor(HmacPseudonymiser(b"k" * 32))


def _url(investigation_id: uuid.UUID) -> str:
    return f"https://roottrail.example/investigations/{investigation_id}"


@asynccontextmanager
async def _api(app_engine: AsyncEngine) -> AsyncIterator[GradingApi]:
    """The grading API with `MemoryWriter` as its memory sink (as `api_main` wires it)."""
    store = InMemorySessionStore(LIFETIMES)
    access = GroupServiceAccessPolicy(app_engine, platform_operator_group="platform")
    writer = MemoryWriter(app_engine, MemoryEntryBuilder(REDACTOR, _url), SystemClock())
    grading = build_grading(app_engine, REDACTOR, access, memory=writer)
    resources = ApiResources(
        security=SecurityServices(
            session_store=store,
            lifetimes=LIFETIMES,
            role_mapper=RoleMapper.from_settings(SECURITY),
            access_policy=access,
            service_keys=PostgresServiceKeyLookup(app_engine),
            oidc=None,
            cookies=PLAIN_COOKIES,
        ),
        health=HealthRegistry(),
        grading_endpoint=grading,
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(resources)), base_url="http://roottrail.test"
    ) as client:
        yield GradingApi(client, store, grading.service, RecordingMemorySink())


class RecordingEmbedder:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def embed(
        self, texts: Sequence[str], *, timeout_s: float | None = None
    ) -> EmbeddingReply:
        del timeout_s
        self.texts.extend(texts)
        return EmbeddingReply(
            vectors=tuple(tuple([0.25] * 1024) for _ in texts),
            usage=TokenUsage(input_tokens=1),
            profile="embedder",
            model_name="bge-m3",
            latency_s=0.0,
        )


class Open:
    def is_blocked(self, service_id: uuid.UUID | None = None) -> bool:
        del service_id
        return False


async def test_web_grade_writes_a_redacted_pending_entry_and_embeds_only_redacted_text(
    app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    investigation_id = seed(postgres)
    cause = f"Leaked key {CANARY} in the deploy config; owner {EMAIL}"
    text = f"Postmortem: rotate {CANARY} and tell {EMAIL}. Rotation job was disabled."
    link = f"https://wiki.example/pm/42?token={URL_TOKEN}&by={EMAIL}"

    async with _api(app_engine) as api:
        await api.login("alice", "team-a")
        response = await api.grade(
            investigation_id,
            verdict="WRONG",
            actualRootCause=cause,
            actualCategory="CONFIG",
            postmortemUrl=link,
            postmortemText=text,
        )
    assert response.status_code == 201, response.text

    [grade] = rows(
        postgres,
        "SELECT actual_root_cause, postmortem_url, postmortem_text FROM roottrail.grade "
        "WHERE investigation_id = %s",
        investigation_id,
    )
    [entry] = rows(
        postgres,
        "SELECT provenance, status, root_cause, root_cause_category, postmortem_url, "
        "postmortem_text, signature_text, embedding IS NULL AS unembedded "
        "FROM roottrail.incident_memory_entry WHERE investigation_id = %s",
        investigation_id,
    )
    assert entry["provenance"] == "GRADED_INVESTIGATION"
    assert entry["status"] == "PENDING"
    assert entry["unembedded"] is True  # the API makes no model call
    assert entry["root_cause"] == grade["actual_root_cause"]
    assert entry["root_cause_category"] == "CONFIG"
    assert entry["postmortem_url"] == grade["postmortem_url"]
    assert entry["postmortem_text"] == grade["postmortem_text"]
    assert "Rotation job was disabled" in str(entry["signature_text"])
    for secret in SECRETS:
        assert secret not in str(entry)

    embedder = RecordingEmbedder()
    task = MemoryEmbeddingTask(
        app_engine,
        embedder,
        FixedClock(datetime.now(UTC)),
        kill_switch=Open(),
        scanner=REDACTOR,
        batch_size=50,
        max_batches_per_tick=50,
    )
    await task.run_once()

    assert entry["signature_text"] in embedder.texts
    for sent in embedder.texts:
        assert not REDACTOR.find(sent)
        for secret in SECRETS:
            assert secret not in sent
    [after] = rows(
        postgres,
        "SELECT embedding IS NOT NULL AS embedded, embedding_model "
        "FROM roottrail.incident_memory_entry WHERE investigation_id = %s",
        investigation_id,
    )
    assert after == {"embedded": True, "embedding_model": "bge-m3"}


def test_api_main_wires_memory_writer_into_grading(
    postgres: RoottrailPostgres,
    tmp_path_factory: pytest.TempPathFactory,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    key = tmp_path_factory.mktemp("redaction") / "hmac.key"
    key.write_bytes(b"k" * 32)
    settings = Settings(  # pyright: ignore[reportCallIssue]
        db=DbSettings(url=SecretStr(postgres.url(DbRole.APP))),
        redaction=RedactionSettings(hmac_key_file=key),
    )
    resources = build_resources(settings)
    assert resources.grading_endpoint is not None
    memory = resources.grading_endpoint.service._memory  # pyright: ignore[reportPrivateUsage]
    # T175a: the benchmark-case builder wraps MemoryWriter; both run on every verdict grade.
    assert isinstance(memory, GradedCaseBuilder)
    assert isinstance(memory.inner, MemoryWriter)
