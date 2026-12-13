"""T164: historical import through `POST /api/v1/admin/imports` and the worker (FR-033, SC-012).

Upload as an operator of the platform-operator group, then the worker's `ImportRunner` claims the
queued run (`FOR UPDATE SKIP LOCKED`) and imports it:

- a dry run reports what it would do and writes no incident, memory entry or benchmark case;
- a real run reports imported/skipped/redaction counts; malformed, schema-invalid, duplicate and
  non-onboarded records are skipped with reasons; entries are `IMPORTED` and `PENDING` in the
  `OPEN` batch, embedded through the embedder; one benchmark case per incident;
- a re-run writes nothing (unchanged); changed content updates the incident and adds a
  superseding `PENDING` entry;
- the canary secret and the e-mail address are stored nowhere;
- each run writes one `IMPORT_RUN` audit event without content;
- a kill switch stops a run; a caller outside the platform-operator group gets 403; a bundle
  without a manifest gets 422.
"""

import io
import json
import uuid
import zipfile
from collections.abc import AsyncIterator, Sequence
from datetime import timedelta
from typing import Any, Final

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.api.admin.imports import ImportEndpoint
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.csrf import CSRF_HEADER
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, Identity, SessionLifetimes
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_app.worker.import_runner import build_import_runner
from roottrail_domain.clock import SystemClock
from roottrail_domain.ports import RoleOnlyServiceAccessPolicy
from roottrail_knowledge.memory.reembed_job import SqlReembedStore
from roottrail_llm.messages import EmbeddingReply, TokenUsage
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

pytestmark = pytest.mark.integration

CANARY: Final = "AKIA" + "IOSFODNN7" + "CANARYQ"  # built from parts: never a committed literal
EMAIL: Final = "jane.doe@example.com"
REDACTOR: Final = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
LIFETIMES: Final = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)
SECURITY: Final = SecuritySettings(
    roles=RoleGroupSettings(viewer=("team-a",), operator=("ops",), auditor=("security",)),
    platform_operator_group="platform",
)


class Embedder:
    def __init__(self) -> None:
        self.texts: list[str] = []

    async def embed(
        self, texts: Sequence[str], *, timeout_s: float | None = None
    ) -> EmbeddingReply:
        self.texts.extend(texts)
        return EmbeddingReply(
            vectors=tuple(tuple([0.25] * 1024) for _ in texts),
            usage=TokenUsage(input_tokens=1),
            profile="embedder",
            model_name="bge-m3",
            latency_s=0.01,
        )


class Switch:
    def __init__(self) -> None:
        self.blocked: set[uuid.UUID | None] = set()

    def is_blocked(self, service_id: uuid.UUID | None = None) -> bool:
        return None in self.blocked or service_id in self.blocked


class Env:
    def __init__(self, client: httpx.AsyncClient, store: InMemorySessionStore) -> None:
        self.client = client
        self.store = store
        self.csrf: dict[str, str] = {}

    async def login(self, *groups: str) -> None:
        created = await self.store.create_session(
            Identity(subject="alice", display_name="Alice", groups=tuple(groups)), None
        )
        self.client.cookies.set(PLAIN_COOKIES.session, created.session_id)
        self.client.cookies.set(PLAIN_COOKIES.csrf, created.csrf_token)
        self.csrf = {CSRF_HEADER: created.csrf_token}

    async def upload(self, data: bytes, *, dry_run: bool) -> httpx.Response:
        return await self.client.post(
            "/api/v1/admin/imports",
            params={"dryRun": str(dry_run).lower()},
            files={"bundle": ("bundle.zip", data, "application/zip")},
            headers=self.csrf,
        )


@pytest.fixture
async def env(app_engine: AsyncEngine) -> AsyncIterator[Env]:
    store = InMemorySessionStore(LIFETIMES)
    resources = ApiResources(
        security=SecurityServices(
            session_store=store,
            lifetimes=LIFETIMES,
            role_mapper=RoleMapper.from_settings(SECURITY),
            access_policy=RoleOnlyServiceAccessPolicy(),
            service_keys=PostgresServiceKeyLookup(app_engine),
            oidc=None,
            cookies=PLAIN_COOKIES,
        ),
        health=HealthRegistry(),
        imports=ImportEndpoint(app_engine),
    )
    app = create_app(resources)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://roottrail.test"
    ) as client:
        yield Env(client, store)


def seed_service(postgres: RoottrailPostgres) -> tuple[uuid.UUID, str]:
    service_id = uuid.uuid4()
    key = f"imp-{service_id.hex[:8]}"
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
            "budget_max_tokens, budget_max_tool_calls) VALUES (%s, %s, 'Imp', 'chan', 30000, 40)",
            (service_id, key),
        )
    return service_id, key


def incident(source: str, source_id: str, service: str, **extra: Any) -> dict[str, Any]:
    record: dict[str, Any] = {
        "sourceSystem": source,
        "sourceId": source_id,
        "service": service,
        "title": f"Outage reported by {EMAIL}",
        "startedAt": "2026-10-01T10:00:00Z",
        "resolvedAt": "2026-10-01T11:00:00Z",
        "alerts": [{"name": "HighErrorRate", "labels": {"namespace": "demo"}}],
        "rootCause": f"Deploy leaked aws_access_key_id={CANARY} into the config",
        "rootCauseCategory": "DEPLOY",
        "resolution": "rolled back",
    }
    record.update(extra)
    return record


def bundle(service: str, source: str, *, resolution: str = "rolled back") -> bytes:
    snapshot = {
        "logs": [
            {
                "query": "level:error",
                "lines": [{"ts": "2026-10-01T10:05:00Z", "message": f"auth {CANARY}"}],
            }
        ]
    }
    lines = [
        json.dumps(
            incident(source, "A-1", service, evidenceSnapshot=snapshot, resolution=resolution)
        ),
        json.dumps(
            incident(source, "A-2", service, postmortem={"attachment": "attachments/pm.md"})
        ),
        json.dumps(
            incident(
                source, "A-3", service, links=[{"url": f"https://wiki.local/pm?token={CANARY}"}]
            )
        ),
        '{"sourceSystem": "' + source + '", "sourceId": "A-4", broken',
        json.dumps(incident(source, "A-5", service, rootCause="short")),
        json.dumps(incident(source, "A-1", service)),
        json.dumps(incident(source, "A-6", "not-onboarded")),
    ]
    manifest = {
        "schemaVersion": "1.0",
        "exportedAt": "2026-12-01T09:00:00Z",
        "exportedBy": "sre-team",
        "sourceSystems": [source],
        "services": [service, "not-onboarded"],
        "notes": f"contact {EMAIL}",
    }
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("manifest.json", json.dumps(manifest))
        zf.writestr("incidents.jsonl", "\n".join(lines))
        zf.writestr("attachments/pm.md", f"# PM\nkey {CANARY}, mail {EMAIL}")
    return buf.getvalue()


def rows(postgres: RoottrailPostgres, sql: str, *params: object) -> list[tuple[Any, ...]]:
    with postgres.connect(DbRole.APP) as conn:
        return conn.execute(sql, params).fetchall()


def runner(app_engine: AsyncEngine, embedder: Embedder, switch: Switch) -> Any:
    return build_import_runner(
        app_engine,
        SystemClock(),
        redactor=REDACTOR,
        embedder=embedder,
        kill_switch=switch,
        owner="test-worker",
    )


async def run(
    env: Env,
    app_engine: AsyncEngine,
    data: bytes,
    *,
    dry_run: bool,
    embedder: Embedder | None = None,
    switch: Switch | None = None,
) -> dict[str, Any]:
    queued = await env.upload(data, dry_run=dry_run)
    assert queued.status_code == 202, queued.text
    body = queued.json()
    assert body["status"] == "VALIDATING"
    assert body["dryRun"] is dry_run
    worker = runner(app_engine, embedder or Embedder(), switch or Switch())
    # Other queued runs of the shared test database may be claimed first.
    for _ in range(10):
        assert await worker.run_once() >= 1
        done = await env.client.get(f"/api/v1/admin/imports/{body['id']}")
        assert done.status_code == 200
        if done.json()["status"] in ("COMPLETED", "FAILED"):
            return done.json()
    pytest.fail("the import run was not processed")


async def test_dry_run_real_run_rerun_and_update(
    env: Env, app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    service_id, key = seed_service(postgres)
    source = f"jira-{uuid.uuid4().hex[:8]}"
    await env.login("ops", "platform")

    # Dry run: the report, nothing written.
    dry = await run(env, app_engine, bundle(key, source), dry_run=True)
    assert dry["status"] == "COMPLETED"
    assert dry["counts"]["imported"] == 3
    assert dry["promotionBatchId"] is None
    assert (
        rows(
            postgres, "SELECT 1 FROM roottrail.historical_incident WHERE source_system = %s", source
        )
        == []
    )
    assert (
        rows(
            postgres,
            "SELECT 1 FROM roottrail.incident_memory_entry WHERE service_id = %s",
            service_id,
        )
        == []
    )

    # Real run.
    embedder = Embedder()
    real = await run(env, app_engine, bundle(key, source), dry_run=False, embedder=embedder)
    counts = real["counts"]
    assert real["status"] == "COMPLETED"
    assert (counts["total"], counts["imported"], counts["updated"], counts["skipped"]) == (
        7,
        3,
        0,
        4,
    )
    assert (counts["benchmarkReplayable"], counts["benchmarkLabelOnly"]) == (1, 2)
    assert counts["redactions"]["SECRET"] >= 3
    assert counts["redactions"]["EMAIL"] >= 3
    assert [(s["line"], s["reason"]) for s in real["skipped"]] == [
        (4, "MALFORMED_JSON"),
        (5, "SCHEMA_INVALID"),
        (6, "DUPLICATE"),
        (7, "SERVICE_NOT_ONBOARDED"),
    ]
    open_batch = rows(
        postgres, "SELECT id FROM roottrail.memory_promotion_batch WHERE status = 'OPEN'"
    )[0][0]
    assert real["promotionBatchId"] == str(open_batch)
    entries = rows(
        postgres,
        "SELECT provenance, status, promotion_batch_id, source_ref, embedding_model, "
        "historical_incident_id FROM roottrail.incident_memory_entry WHERE service_id = %s",
        service_id,
    )
    assert len(entries) == 3
    assert {e[0] for e in entries} == {"IMPORTED"}
    assert {e[1] for e in entries} == {"PENDING"}  # not retrievable until promoted
    assert {e[2] for e in entries} == {open_batch}
    assert all(e[3].startswith(f"{source}:") for e in entries)
    assert {e[4] for e in entries} == {"bge-m3"}
    assert len(embedder.texts) == 3
    assert not any(CANARY in t or EMAIL in t for t in embedder.texts)
    cases = rows(
        postgres,
        "SELECT replayability, evidence_fixture FROM roottrail.benchmark_case c "
        "JOIN roottrail.historical_incident h ON h.id = c.historical_incident_id "
        "WHERE h.source_system = %s ORDER BY replayability DESC",
        source,
    )
    assert [c[0] for c in cases] == ["REPLAYABLE", "LABEL_ONLY", "LABEL_ONLY"]
    assert cases[0][1]["format"] == "roottrail.evidence-fixture.v1"

    # Re-run: nothing new, nothing written.
    again = await run(env, app_engine, bundle(key, source), dry_run=False)
    assert (
        again["counts"]["imported"],
        again["counts"]["updated"],
        again["counts"]["unchanged"],
    ) == (0, 0, 3)
    assert (
        len(
            rows(
                postgres,
                "SELECT 1 FROM roottrail.incident_memory_entry WHERE service_id = %s",
                service_id,
            )
        )
        == 3
    )

    # Changed content: the incident is updated and a superseding PENDING entry added.
    changed = await run(env, app_engine, bundle(key, source, resolution="restarted"), dry_run=False)
    assert (changed["counts"]["imported"], changed["counts"]["updated"]) == (0, 1)
    statuses = sorted(
        r[0]
        for r in rows(
            postgres,
            "SELECT status FROM roottrail.incident_memory_entry WHERE service_id = %s",
            service_id,
        )
    )
    assert statuses == ["PENDING", "PENDING", "PENDING", "SUPERSEDED"]
    assert (
        len(
            rows(
                postgres,
                "SELECT 1 FROM roottrail.historical_incident WHERE source_system = %s",
                source,
            )
        )
        == 3
    )

    # Canary and e-mail stored nowhere.
    dumps = [
        rows(
            postgres,
            "SELECT to_jsonb(h)::text FROM roottrail.historical_incident h "
            "WHERE source_system = %s",
            source,
        ),
        rows(
            postgres,
            "SELECT (to_jsonb(e) - 'embedding')::text FROM "
            "roottrail.incident_memory_entry e WHERE service_id = %s",
            service_id,
        ),
        rows(
            postgres,
            "SELECT to_jsonb(c)::text FROM roottrail.benchmark_case c WHERE service_key = %s",
            key,
        ),
        rows(
            postgres,
            "SELECT (to_jsonb(r) - 'bundle')::text FROM roottrail.import_run r WHERE id = ANY(%s)",
            [uuid.UUID(x["id"]) for x in (dry, real, again, changed)],
        ),
    ]
    text = json.dumps([[r[0] for r in d] for d in dumps])
    assert CANARY not in text
    assert EMAIL not in text
    assert (
        rows(
            postgres,
            "SELECT 1 FROM roottrail.import_run WHERE id = ANY(%s) AND bundle IS NOT NULL",
            [uuid.UUID(x["id"]) for x in (dry, real, again, changed)],
        )
        == []
    )

    # One IMPORT_RUN audit event per run, metadata only.
    audits = rows(
        postgres,
        "SELECT target_id, actor, actor_role, after::text FROM roottrail.audit_event "
        "WHERE action = 'IMPORT_RUN' AND target_id = ANY(%s)",
        [x["id"] for x in (dry, real, again, changed)],
    )
    assert sorted(a[0] for a in audits) == sorted(x["id"] for x in (dry, real, again, changed))
    assert {(a[1], a[2]) for a in audits} == {("alice", "OPERATOR")}
    assert not any(CANARY in a[3] or EMAIL in a[3] or "Deploy leaked" in a[3] for a in audits)


async def test_kill_switch_stops_a_run(
    env: Env, app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    service_id, key = seed_service(postgres)
    source = f"jira-{uuid.uuid4().hex[:8]}"
    await env.login("ops", "platform")
    switch = Switch()
    switch.blocked.add(service_id)
    embedder = Embedder()
    stopped = await run(
        env, app_engine, bundle(key, source), dry_run=False, embedder=embedder, switch=switch
    )
    assert stopped["status"] == "FAILED"
    assert stopped["failureReason"] == "KILL_SWITCH_ACTIVE"
    assert embedder.texts == []
    assert (
        rows(
            postgres, "SELECT 1 FROM roottrail.historical_incident WHERE source_system = %s", source
        )
        == []
    )
    # A global switch: the runner claims nothing; the run stays queued until it is released.
    switch.blocked = {None}
    queued = await env.upload(bundle(key, source), dry_run=True)
    assert await runner(app_engine, embedder, switch).run_once() == 0
    switch.blocked = set()
    assert await runner(app_engine, embedder, switch).run_once() >= 1
    final = await env.client.get(f"/api/v1/admin/imports/{queued.json()['id']}")
    assert final.json()["status"] == "COMPLETED"


async def test_only_platform_operators_and_valid_bundles(
    env: Env, postgres: RoottrailPostgres
) -> None:
    _, key = seed_service(postgres)
    await env.login("ops")
    assert (await env.upload(bundle(key, "jira"), dry_run=True)).status_code == 403
    await env.login("security")
    assert (await env.client.get(f"/api/v1/admin/imports/{uuid.uuid4()}")).status_code == 403
    await env.login("ops", "platform")
    assert (await env.client.get(f"/api/v1/admin/imports/{uuid.uuid4()}")).status_code == 404
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w") as zf:
        zf.writestr("incidents.jsonl", "")
    refused = await env.upload(buf.getvalue(), dry_run=True)
    assert refused.status_code == 422
    assert "MISSING_MANIFEST" in refused.json()["detail"]
    assert (await env.upload(b"not a zip", dry_run=True)).status_code == 422


async def test_reembed_store_reads_the_gate_and_candidates(
    env: Env, app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    """T173 SQL (read side only: re-embedding would touch other tests' rows)."""
    service_id, key = seed_service(postgres)
    await env.login("ops", "platform")
    await run(env, app_engine, bundle(key, f"jira-{uuid.uuid4().hex[:8]}"), dry_run=False)
    store = SqlReembedStore(app_engine)
    release = f"rel-{uuid.uuid4().hex[:8]}"
    assert not await store.release_gate_passed(release)
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.benchmark_run (id, suite, release_version, "
            "model_routing_version, status, finished_at, gate_status) "
            "VALUES (%s, 'PILOT', %s, 'r1', 'COMPLETED', now(), 'PASSED')",
            (uuid.uuid4(), release),
        )
    assert await store.release_gate_passed(release)
    ours: list[uuid.UUID] = []
    after: uuid.UUID | None = None
    while batch := await store.candidates_for("bge-m3-v2", after, 100):
        ours += [c.id for c in batch if c.service_id == service_id]
        after = batch[-1].id
    assert len(ours) == 3
    assert not [
        c for c in await store.candidates_for("bge-m3", None, 10_000) if c.service_id == service_id
    ]
