"""T175d: `/api/v1/admin/benchmark-runs` and release-gate waiver approvals against Postgres.

- `GET /admin/benchmark-runs` (`suite`, `releaseVersion`, `cursor`) and
  `GET /admin/benchmark-runs/{id}`:
  OPERATOR, AUDITOR and waiver approvers read (VIEWER alone: 403); newest first, keyset-paginated;
  each run carries its metrics, gate status, published report (per-metric baseline, candidate and
  delta) and waiver.
- `POST /admin/benchmark-runs/{id}/waiver-approvals`: 403 outside the approver groups and for
  AUDITOR; 404 for an unknown run; 422 for a run that is not a `FAILED` `PILOT` run and for a
  missing or too short reason; the first approval keeps the gate `FAILED`; 409 for the same user or
  group; the other group's approval by a different user sets it `WAIVED`. Each recorded approval
  writes one `BENCHMARK_GATE_WAIVER_APPROVED` audit event (`waived` on the completing one); refused
  attempts write none.
"""

import uuid
from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx
import psycopg.types.json
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.api.admin.benchmark_runs import build_benchmark_runs
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config import Settings
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.csrf import CSRF_HEADER
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.group_service_access_policy import GroupServiceAccessPolicy
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, Identity, SessionLifetimes
from roottrail_app.testing.grading import rows
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

pytestmark = pytest.mark.integration

REDACTOR: Final = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
TECH: Final = "tech-lead"
PRODUCT: Final = "product-lead"
REASON: Final = "Top-3 drop explained by two relabelled cases"
NOW: Final = datetime(2026, 12, 13, 3, 0, tzinfo=UTC)
GOOD: Final = {"top1": 0.6, "top3": 0.8, "citationValidity": 0.95, "injectionPassRate": 1.0}
WORSE: Final = {**GOOD, "top3": 0.7}
SECURITY: Final = SecuritySettings(
    roles=RoleGroupSettings(viewer=("team-a",), operator=("ops",), auditor=("security",)),
    platform_operator_group="platform",
)
LIFETIMES: Final = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)


def insert_run(
    postgres: RoottrailPostgres,
    release: str,
    *,
    suite: str = "PILOT",
    gate: str = "PASSED",
    metrics: Mapping[str, float | None] = GOOD,
    baseline: uuid.UUID | None = None,
    report: Mapping[str, Any] | None = None,
    started_at: datetime = NOW,
) -> uuid.UUID:
    """A finished run as the release gate writes it (status `COMPLETED`, report published)."""
    run_id = uuid.uuid4()
    batch_id: uuid.UUID | None = None
    with postgres.connect(DbRole.APP) as conn:
        if suite == "MEMORY_PROMOTION":
            batch_id = uuid.uuid4()
            conn.execute(
                "INSERT INTO roottrail.memory_promotion_batch (id, status, closed_at, "
                "decided_at, decided_by) VALUES (%s, 'REJECTED', now(), now(), 'system')",
                (batch_id,),
            )
        conn.execute(
            "INSERT INTO roottrail.benchmark_run (id, suite, release_version, "
            "model_routing_version, memory_scope, memory_promotion_batch_id, status, started_at, "
            "finished_at, metrics, case_count, baseline_run_id, regression, gate_status, report, "
            "report_markdown, published_at) VALUES (%s, %s, %s, 'mr-test', %s, %s, 'COMPLETED', "
            "%s, %s, %s, 3, %s, %s, %s, %s, %s, %s)",
            (
                run_id,
                suite,
                release,
                "ACTIVE_PLUS_BATCH" if batch_id else "ACTIVE",
                batch_id,
                started_at,
                started_at,
                psycopg.types.json.Jsonb(dict(metrics)),
                baseline,
                gate == "FAILED",
                gate,
                psycopg.types.json.Jsonb(dict(report)) if report is not None else None,
                "# report" if report is not None else None,
                started_at if report is not None else None,
            ),
        )
    return run_id


def gate_report(release: str, baseline: uuid.UUID) -> dict[str, Any]:
    return {
        "release": release,
        "gateStatus": "FAILED",
        "baselineRunId": str(baseline),
        "baselineRelease": "1.0.0",
        "metrics": WORSE,
        "gatedMetrics": {
            "top1": {"baseline": 0.6, "candidate": 0.6, "delta": 0.0},
            "top3": {"baseline": 0.8, "candidate": 0.7, "delta": -0.1},
        },
        "regressed": ["top3"],
        "cases": 3,
    }


class Api:
    def __init__(self, client: httpx.AsyncClient, store: InMemorySessionStore) -> None:
        self.client = client
        self.store = store
        self.csrf: dict[str, str] = {}

    async def login(self, *groups: str, subject: str) -> None:
        created = await self.store.create_session(
            Identity(subject=subject, display_name=subject.title(), groups=tuple(groups)), None
        )
        self.client.cookies.set(PLAIN_COOKIES.session, created.session_id)
        self.client.cookies.set(PLAIN_COOKIES.csrf, created.csrf_token)
        self.csrf = {CSRF_HEADER: created.csrf_token}

    async def approve(
        self, run_id: uuid.UUID, *groups: str, subject: str, reason: str = REASON
    ) -> httpx.Response:
        await self.login(*groups, subject=subject)
        return await self.client.post(
            f"/api/v1/admin/benchmark-runs/{run_id}/waiver-approvals",
            json={"reason": reason},
            headers=self.csrf,
        )


@pytest.fixture
async def api(app_engine: AsyncEngine) -> AsyncIterator[Api]:
    settings = Settings.model_validate(
        {"ROOTTRAIL_PROFILE": "test", "benchmark": {"waiver": {"approver_groups": [TECH, PRODUCT]}}}
    )
    store = InMemorySessionStore(LIFETIMES)
    resources = ApiResources(
        security=SecurityServices(
            session_store=store,
            lifetimes=LIFETIMES,
            role_mapper=RoleMapper.from_settings(SECURITY),
            access_policy=GroupServiceAccessPolicy(app_engine, platform_operator_group="platform"),
            service_keys=PostgresServiceKeyLookup(app_engine),
            oidc=None,
            cookies=PLAIN_COOKIES,
            waiver_approver_groups=frozenset({TECH, PRODUCT}),
        ),
        health=HealthRegistry(),
        benchmark_runs=build_benchmark_runs(settings, app_engine, REDACTOR, page_size=2),
    )
    app = create_app(resources)
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=app), base_url="http://roottrail.test"
    ) as client:
        yield Api(client, store)


def gate_audits(postgres: RoottrailPostgres, run_id: uuid.UUID) -> list[dict[str, Any]]:
    return rows(
        postgres,
        "SELECT action, actor, actor_role, after FROM roottrail.audit_event "
        "WHERE target_type = 'benchmark_run' AND target_id = %s ORDER BY occurred_at, id",
        str(run_id),
    )


def _release() -> str:
    return f"8.{uuid.uuid4().int % 100_000}.0"


async def test_runs_are_readable_by_operator_auditor_and_approvers(
    api: Api, postgres: RoottrailPostgres
) -> None:
    release = _release()
    baseline = insert_run(postgres, f"base-{release}")
    failed = insert_run(
        postgres,
        release,
        gate="FAILED",
        metrics=WORSE,
        baseline=baseline,
        report=gate_report(release, baseline),
    )
    readers = (
        (("ops",), "olga"),
        (("security",), "sam"),
        ((TECH,), "tina"),
        (("team-a", PRODUCT), "vera"),  # a VIEWER who approves
    )
    for groups, subject in readers:
        await api.login(*groups, subject=subject)
        listed = await api.client.get(
            "/api/v1/admin/benchmark-runs", params={"releaseVersion": release}
        )
        assert listed.status_code == 200, listed.text
        [run] = listed.json()["items"]
        assert run["id"] == str(failed)
        assert run["suite"] == "PILOT"
        assert run["releaseVersion"] == release
        assert run["modelRoutingVersion"] == "mr-test"
        assert run["status"] == "COMPLETED"
        assert run["caseCount"] == 3
        assert run["gateStatus"] == "FAILED"
        assert run["regression"] is True
        assert run["baselineRunId"] == str(baseline)
        assert run["metrics"]["top3"] == pytest.approx(0.7)
        assert run["report"]["gatedMetrics"]["top3"]["delta"] == pytest.approx(-0.1)
        assert run["report"]["regressed"] == ["top3"]
        assert run["publishedAt"] is not None
        assert run["waiver"] is None
        detail = await api.client.get(f"/api/v1/admin/benchmark-runs/{failed}")
        assert detail.status_code == 200, detail.text
        assert detail.json() == run
    assert (await api.client.get(f"/api/v1/admin/benchmark-runs/{uuid.uuid4()}")).status_code == 404

    await api.login("team-a", subject="vic")  # VIEWER only
    assert (await api.client.get("/api/v1/admin/benchmark-runs")).status_code == 403
    assert (await api.client.get(f"/api/v1/admin/benchmark-runs/{failed}")).status_code == 403


async def test_list_filters_and_pages_newest_first(api: Api, postgres: RoottrailPostgres) -> None:
    release = _release()
    ids = [insert_run(postgres, release, started_at=NOW + timedelta(minutes=i)) for i in range(3)]
    insert_run(postgres, release, suite="MEMORY_PROMOTION", gate="PENDING")
    await api.login("ops", subject="olga")
    params = {"releaseVersion": release, "suite": "PILOT"}
    # Two per page (the fixture's page size): newest first, then the oldest.
    first = (await api.client.get("/api/v1/admin/benchmark-runs", params=params)).json()
    assert [i["id"] for i in first["items"]] == [str(ids[2]), str(ids[1])]
    assert first["nextCursor"]
    second = (
        await api.client.get(
            "/api/v1/admin/benchmark-runs", params={**params, "cursor": first["nextCursor"]}
        )
    ).json()
    assert [i["id"] for i in second["items"]] == [str(ids[0])]
    assert second["nextCursor"] is None

    memory = (
        await api.client.get(
            "/api/v1/admin/benchmark-runs",
            params={"releaseVersion": release, "suite": "MEMORY_PROMOTION"},
        )
    ).json()["items"]
    assert [i["suite"] for i in memory] == ["MEMORY_PROMOTION"]
    assert memory[0]["gateStatus"] == "PENDING"

    bad = await api.client.get("/api/v1/admin/benchmark-runs", params={"cursor": "not-a-cursor"})
    assert bad.status_code == 400
    bad_suite = await api.client.get("/api/v1/admin/benchmark-runs", params={"suite": "NOPE"})
    assert bad_suite.status_code in {400, 422}


async def test_waiver_needs_both_groups_by_two_users(api: Api, postgres: RoottrailPostgres) -> None:
    release = _release()
    baseline = insert_run(postgres, f"base-{release}")
    run_id = insert_run(
        postgres,
        release,
        gate="FAILED",
        metrics=WORSE,
        baseline=baseline,
        report=gate_report(release, baseline),
    )

    # Outside the approver groups, and AUDITOR (read-only): 403, nothing stored.
    assert (await api.approve(run_id, "ops", subject="olga")).status_code == 403
    assert (await api.approve(run_id, "security", subject="sam")).status_code == 403
    [row] = rows(postgres, "SELECT waiver FROM roottrail.benchmark_run WHERE id = %s", run_id)
    assert row["waiver"] is None

    # Unknown run 404; a passed or memory-promotion run 422; no valid reason 422.
    assert (await api.approve(uuid.uuid4(), TECH, subject="tina")).status_code == 404
    assert (await api.approve(baseline, TECH, subject="tina")).status_code == 422
    memory_run = insert_run(postgres, release, suite="MEMORY_PROMOTION", gate="FAILED")
    assert (await api.approve(memory_run, TECH, subject="tina")).status_code == 422
    assert (await api.approve(run_id, TECH, subject="tina", reason="no")).status_code == 422
    await api.login(TECH, subject="tina")
    missing = await api.client.post(
        f"/api/v1/admin/benchmark-runs/{run_id}/waiver-approvals", json={}, headers=api.csrf
    )
    assert missing.status_code in {400, 422}

    assert gate_audits(postgres, run_id) == []  # refused attempts write nothing

    # First approval (tech lead): recorded, still FAILED.
    first = await api.approve(run_id, TECH, subject="tina")
    assert first.status_code == 200, first.text
    body = first.json()
    assert body["id"] == str(run_id)
    assert body["gateStatus"] == "FAILED"
    assert [(a["subject"], a["group"]) for a in body["waiver"]["approvals"]] == [("tina", TECH)]
    assert body["waiver"]["approvals"][0]["reason"] == REASON
    assert body["report"]["regressed"] == ["top3"]

    # The same user again (even with the other group), or another tech lead: 409.
    assert (await api.approve(run_id, TECH, PRODUCT, subject="tina")).status_code == 409
    assert (await api.approve(run_id, TECH, subject="tom")).status_code == 409

    # Product lead, a different user: WAIVED.
    second = await api.approve(run_id, PRODUCT, subject="paul")
    assert second.status_code == 200, second.text
    waived = second.json()
    assert waived["gateStatus"] == "WAIVED"
    assert [(a["subject"], a["group"]) for a in waived["waiver"]["approvals"]] == [
        ("tina", TECH),
        ("paul", PRODUCT),
    ]
    [row] = rows(
        postgres, "SELECT gate_status, waiver FROM roottrail.benchmark_run WHERE id = %s", run_id
    )
    assert row["gate_status"] == "WAIVED"
    assert [a["subject"] for a in row["waiver"]["approvals"]] == ["tina", "paul"]

    # One audit event per recorded approval; the completing one is `waived`.
    first_event, second_event = gate_audits(postgres, run_id)
    assert {first_event["action"], second_event["action"]} == {"BENCHMARK_GATE_WAIVER_APPROVED"}
    assert (first_event["actor"], first_event["actor_role"]) == ("tina", None)
    assert first_event["after"] == {
        "run_id": str(run_id),
        "release": release,
        "approver": "tina",
        "group": TECH,
        "reason": REASON,
        "waived": False,
    }
    assert second_event["actor"] == "paul"
    assert second_event["after"]["group"] == PRODUCT
    assert second_event["after"]["waived"] is True

    # Now WAIVED: a further approval is 422 and writes nothing.
    assert (await api.approve(run_id, TECH, subject="tara")).status_code == 422
    assert len(gate_audits(postgres, run_id)) == 2
