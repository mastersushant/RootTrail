"""T121: `GET /api/v1/investigations`, `/{id}`, `/{id}/trace` and `/{id}/evidence/{label}` (US2).

- The list filters (service, status, outcome, grade, time range) and keyset pagination, newest
  first; `notInvestigatedReason` on not-investigated items.
- Per-service access (FR-040): a viewer sees only the services of their groups; other services'
  investigations answer 404 on every single-object endpoint.
- The trace is ordered by `seq` with per-step tokens and duration; `chainVerified` is true, and
  false after steps were removed through the retention role (`drop_partitions_before`), also on a
  later page whose anchor (the step just before `afterSeq`) is gone (page boundary).
- A `PURGED` investigation is a tombstone: no trace, evidence or RCA content; trace and evidence
  answer 410.
- A canary credential written into the trace, evidence and alert appears in no response.
"""

import json
import uuid
from collections.abc import AsyncIterator, Iterator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import httpx
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.investigations import build_investigation_endpoints
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.group_service_access_policy import GroupServiceAccessPolicy
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, Identity, SessionLifetimes
from roottrail_app.testing.grading import park
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_domain.model import EvidenceStatus, SourceKind, TracePhase, TraceStepType
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import (
    EvidenceItemRow,
    EvidenceItemStore,
    TraceStepDraft,
    TraceStepStore,
)

pytestmark = pytest.mark.integration

CANARY: Final = "AKIAIOSFODNN7CANARYQ"  # AWS access key id shape: redacted before storage
LIFETIMES: Final = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)
SECURITY: Final = SecuritySettings(
    roles=RoleGroupSettings(viewer=("team-a", "team-b"), operator=("ops",), auditor=("security",)),
    platform_operator_group="platform",
)
REDACTOR: Final = PipelineRedactor(HmacPseudonymiser(b"k" * 32))


@dataclass
class Seed:
    """Two services (owned by `team-a` and `team-b`) and five investigations a minute apart in a
    far-future window no other test writes to."""

    base: datetime
    service_a: uuid.UUID
    key_a: str
    service_b: uuid.UUID
    key_b: str
    ids: dict[str, uuid.UUID] = field(default_factory=dict[str, uuid.UUID])

    @property
    def window(self) -> dict[str, str]:
        return {"from": self.base.isoformat(), "to": (self.base + timedelta(hours=1)).isoformat()}


def _service(conn: Any, service_id: uuid.UUID, key: str, group: str) -> None:
    conn.execute(
        "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
        "budget_max_tokens, budget_max_tool_calls, owning_groups) "
        "VALUES (%s, %s, 'S', 'chan', 30000, 10, %s)",
        (service_id, key, [group]),
    )


def _investigation(
    conn: Any,
    service_id: uuid.UUID,
    at: datetime,
    status: str,
    *,
    outcome: str | None = None,
    reason: str | None = None,
    started: bool = True,
) -> uuid.UUID:
    investigation_id = uuid.uuid4()
    ended = status in {"COMPLETED", "HALTED", "FAILED", "PURGED"}
    conn.execute(
        "INSERT INTO roottrail.investigation (id, service_id, status, outcome, "
        "not_investigated_reason, verification_status, severity_rank, group_opened_at, "
        "first_alert_at, queued_at, started_at, completed_at, purged_at, budget_snapshot, usage, "
        "limitations) VALUES (%s, %s, %s, %s, %s, %s, 2, %s, %s, %s, %s, %s, %s, %s, %s, %s)",
        (
            investigation_id,
            service_id,
            status,
            outcome,
            reason,
            "VERIFIED" if outcome == "RCA" else None,
            at,
            at,
            at if started else None,
            at if started else None,
            at + timedelta(minutes=3) if ended else None,
            at + timedelta(days=366) if status == "PURGED" else None,
            json.dumps({"wallClockS": 900, "maxTokens": 30000, "maxToolCalls": 10, "maxRounds": 3}),
            json.dumps(
                {
                    "wall_clock_ms": 120000,
                    "tokens_in": 900,
                    "tokens_out": 100,
                    "tool_calls": 2,
                    "rounds": 1,
                    "cost_units": "1.5",
                }
            ),
            json.dumps([{"source": "logs", "problem": "timeout", "impact": "no log evidence"}]),
        ),
    )
    return investigation_id


def _rca(conn: Any, investigation_id: uuid.UUID, key: str, at: datetime) -> None:
    hypothesis_id = uuid.uuid4()
    rendered = {
        "version": 1,
        "service": key,
        "outcome": "RCA",
        "verificationStatus": "VERIFIED",
        "summary": "Deploy v2 broke checkout.",
        "hypotheses": [
            {
                "id": str(hypothesis_id),
                "rank": 1,
                "presentation": "ROOT_CAUSE",
                "claim": "Deploy v2 introduced a null pointer",
                "mechanism": "new code path",
                "category": "DEPLOY",
                "confidence": 0.82,
                "confidenceRaw": 0.82,
                "confidenceBand": "HIGH",
                "showBand": True,
                "verifierVerdict": "SUPPORTED",
                "verifierNotes": "logs agree",
                "citations": [
                    {"evidenceLabel": "E1", "role": "SUPPORTS", "sourceLink": "http://logs/q"},
                    {"evidenceLabel": "E2", "role": "SUPPORTS", "sourceLink": None},
                ],
                "nextSteps": ["roll back"],
            }
        ],
        "similarIncidents": [],
        "limitations": [],
        "sourcesChecked": ["logs"],
        "manualNextSteps": ["check the deploy"],
        "investigationUrl": f"http://ui.test/investigations/{investigation_id}",
    }
    conn.execute(
        "INSERT INTO roottrail.rca_report (investigation_id, version, outcome, rendered_markdown, "
        "rendered_json) VALUES (%s, 1, 'RCA', 'md', %s)",
        (investigation_id, json.dumps(rendered)),
    )
    conn.execute(
        "INSERT INTO roottrail.hypothesis (id, investigation_id, rca_version, rank, claim, "
        "category, score_raw, score_adjusted, confidence_band, verifier_verdict) "
        "VALUES (%s, %s, 1, 1, 'Deploy v2 introduced a null pointer', 'DEPLOY', 0.82, 0.82, "
        "'HIGH', 'SUPPORTED')",
        (hypothesis_id, investigation_id),
    )
    conn.execute(
        "INSERT INTO roottrail.delivery_attempt (id, investigation_id, rca_version, "
        "channel_type, channel_ref, posting_mode_at_delivery, attempt_no, status, "
        "external_post_id, delivered_at) "
        "VALUES (%s, %s, 1, 'MATTERMOST', 'chan', 'SHADOW', 1, 'DELIVERED', 'p1', %s)",
        (uuid.uuid4(), investigation_id, at + timedelta(minutes=4)),
    )


def _alert(conn: Any, investigation_id: uuid.UUID, service_id: uuid.UUID, at: datetime) -> None:
    labels = REDACTOR.redact_json({"service": "checkout", "key": CANARY}, "alert.labels").value
    conn.execute(
        "INSERT INTO roottrail.alert (id, alert_key, source_type, source_instance, "
        "investigation_id, service_id, name, severity, severity_rank, status, starts_at, "
        "first_received_at, last_seen_at, membership, intake_disposition, labels) "
        "VALUES (%s, %s, 'ALERTMANAGER', 'am', %s, %s, 'CheckoutErrors', 'CRITICAL', 1, "
        "'FIRING', %s, %s, %s, 'PRIMARY', 'INVESTIGATED', %s)",
        (
            uuid.uuid4(),
            uuid.uuid4().hex * 2,
            investigation_id,
            service_id,
            at,
            at,
            at,
            json.dumps(labels),
        ),
    )


@pytest.fixture
def seed(postgres: RoottrailPostgres) -> Iterator[Seed]:
    base = datetime(2098, 1, 1, tzinfo=UTC) + timedelta(days=uuid.uuid4().int % 10_000)
    s = Seed(base, uuid.uuid4(), "", uuid.uuid4(), "")
    s.key_a, s.key_b = f"inv-a-{s.service_a.hex[:8]}", f"inv-b-{s.service_b.hex[:8]}"
    m = timedelta(minutes=1)
    with postgres.connect(DbRole.APP) as conn:
        _service(conn, s.service_a, s.key_a, "team-a")
        _service(conn, s.service_b, s.key_b, "team-b")
        s.ids["completed"] = _investigation(conn, s.service_a, base, "COMPLETED", outcome="RCA")
        _rca(conn, s.ids["completed"], s.key_a, base)
        _alert(conn, s.ids["completed"], s.service_a, base)
        s.ids["running"] = _investigation(conn, s.service_a, base + m, "RUNNING")
        s.ids["capped"] = _investigation(
            conn, s.service_a, base + 2 * m, "NOT_INVESTIGATED", reason="CAPPED", started=False
        )
        s.ids["purged"] = _investigation(conn, s.service_a, base + 3 * m, "PURGED", outcome="RCA")
        _rca(conn, s.ids["purged"], s.key_a, base + 3 * m)  # left-over rows stay hidden
        s.ids["other"] = _investigation(
            conn, s.service_b, base + 4 * m, "COMPLETED", outcome="INSUFFICIENT_EVIDENCE"
        )
    yield s
    # The shared database: a RUNNING row without a lease would fill the global concurrency cap.
    park(postgres, s.ids["running"])


async def _write_trace(
    engine: AsyncEngine, investigation_id: uuid.UUID, count: int, *, at: datetime | None = None
) -> None:
    store = TraceStepStore(REDACTOR) if at is None else TraceStepStore(REDACTOR, now=lambda: at)
    sessions = async_sessionmaker[AsyncSession](engine, expire_on_commit=False)
    async with sessions() as session, session.begin():
        for n in range(count):
            await store.append(
                session,
                TraceStepDraft(
                    investigation_id=investigation_id,
                    phase=TracePhase.GATHER,
                    type=TraceStepType.TOOL_CALL,
                    actor="executor",
                    content={"n": n, "query": f"aws_access_key_id={CANARY}"},
                    tokens_in=10 + n,
                    tokens_out=n,
                    tool_calls=1,
                    duration_ms=100 + n,
                ),
            )


async def _write_evidence(engine: AsyncEngine, investigation_id: uuid.UUID) -> None:
    sessions = async_sessionmaker[AsyncSession](engine, expire_on_commit=False)
    now = datetime.now(UTC)
    async with sessions() as session, session.begin():
        await EvidenceItemStore().append(
            session,
            EvidenceItemRow(
                id=uuid.uuid4(),
                investigation_id=investigation_id,
                label="E1",
                source_kind=SourceKind.LOGS,
                query=dict(REDACTOR.redact_json({"q": f"key {CANARY}"}, "evidence.query").value),
                time_from=now - timedelta(minutes=30),
                time_to=now,
                status=EvidenceStatus.OK,
                result_summary=REDACTOR.redact_text(f"NPE with {CANARY}", "evidence").value,
                result_body=None,
                source_link="http://logs/q",
                redaction_counts={"AWS_ACCESS_KEY": 1},
                created_at=now,
            ),
        )


@dataclass
class Client:
    http: httpx.AsyncClient
    store: InMemorySessionStore

    async def login(self, *groups: str) -> None:
        created = await self.store.create_session(
            Identity(subject="vic", display_name="Vic", groups=tuple(groups)), None
        )
        self.http.cookies.set(PLAIN_COOKIES.session, created.session_id)


@pytest.fixture
async def client(app_engine: AsyncEngine) -> AsyncIterator[Client]:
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
        ),
        health=HealthRegistry(),
        investigation_endpoints=build_investigation_endpoints(app_engine),
    )
    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=create_app(resources)), base_url="http://rt.test"
    ) as http:
        yield Client(http, store)


def _ids(response: httpx.Response) -> list[str]:
    assert response.status_code == 200, response.text
    return [item["id"] for item in response.json()["items"]]


async def test_list_filters_and_keyset_pages(client: Client, seed: Seed) -> None:
    await client.login("security")  # AUDITOR: every service
    ids = seed.ids
    everything = await client.http.get("/api/v1/investigations", params=seed.window)
    expected = [str(ids[k]) for k in ("other", "purged", "capped", "running", "completed")]
    assert _ids(everything) == expected, "newest first"
    assert everything.json()["nextCursor"] is None

    by_key = {item["id"]: item for item in everything.json()["items"]}
    completed = by_key[str(ids["completed"])]
    assert completed["service"] == seed.key_a
    assert completed["status"] == "COMPLETED"
    assert completed["outcome"] == "RCA"
    assert completed["topHypothesis"] == "Deploy v2 introduced a null pointer"
    assert completed["confidence"] == pytest.approx(0.82)
    assert completed["confidenceBand"] == "HIGH"
    assert completed["grade"] == "UNGRADED"
    assert completed["primaryAlert"] == "CheckoutErrors"
    assert completed["alertCount"] == 1
    assert completed["deliveryStatus"] == "DELIVERED"
    assert completed["timeToRcaSeconds"] == 240
    assert completed["verificationStatus"] == "VERIFIED"
    assert completed["notInvestigatedReason"] is None
    capped = by_key[str(ids["capped"])]
    assert capped["status"] == "NOT_INVESTIGATED"
    assert capped["notInvestigatedReason"] == "CAPPED"
    # Never started: listed at the time its alert group opened.
    started = datetime.fromisoformat(capped["startedAt"])
    assert started == seed.base + timedelta(minutes=2)
    assert capped["completedAt"] is None
    assert by_key[str(ids["running"])]["deliveryStatus"] == "NOT_STARTED"
    assert datetime.fromisoformat(completed["completedAt"]) == seed.base + timedelta(minutes=3)
    assert completed["purgedAt"] is None
    purged = by_key[str(ids["purged"])]
    assert purged["status"] == "PURGED"
    assert purged.get("topHypothesis") is None, "a tombstone carries no RCA content"
    assert purged["outcome"] == "RCA"
    assert datetime.fromisoformat(purged["purgedAt"]) == seed.base + timedelta(minutes=3, days=366)

    def get(**params: Any) -> Any:
        return client.http.get("/api/v1/investigations", params={**seed.window, **params})

    assert _ids(await get(service=seed.key_a)) == expected[1:]
    assert _ids(await get(service=[seed.key_a, seed.key_b])) == expected
    assert _ids(await get(status="NOT_INVESTIGATED")) == [str(ids["capped"])]
    assert _ids(await get(status=["RUNNING", "PURGED"])) == [
        str(ids["purged"]),
        str(ids["running"]),
    ]
    assert _ids(await get(outcome="RCA")) == [str(ids["purged"]), str(ids["completed"])]
    assert _ids(await get(grade="UNGRADED")) == [i for i in expected if i != str(ids["purged"])]
    assert _ids(await get(grade="CORRECT")) == []
    narrow = {
        "from": (seed.base + timedelta(minutes=1)).isoformat(),
        "to": (seed.base + timedelta(minutes=3)).isoformat(),
    }
    narrowed = await client.http.get("/api/v1/investigations", params=narrow)
    assert _ids(narrowed) == [str(ids["capped"]), str(ids["running"])], "from incl., to excl."

    seen: list[str] = []
    cursor: str | None = None
    for _ in range(5):
        page = await get(limit=2, **({"cursor": cursor} if cursor else {}))
        seen.extend(_ids(page))
        cursor = page.json()["nextCursor"]
        if cursor is None:
            break
    assert seen == expected

    assert (await get(cursor="not-a-cursor")).status_code == 400
    assert (await get(limit=0)).status_code == 400
    assert (await get(status="NOPE")).status_code == 400


async def test_viewer_sees_only_own_services(client: Client, seed: Seed) -> None:
    await client.login("team-a")
    listed = _ids(await client.http.get("/api/v1/investigations", params=seed.window))
    assert str(seed.ids["other"]) not in listed
    assert len(listed) == 4
    other = seed.ids["other"]
    for path in ("", "/trace", "/evidence/E1"):
        hidden = await client.http.get(f"/api/v1/investigations/{other}{path}")
        assert hidden.status_code == 404, path
    for path in ("", "/trace", "/evidence/E1"):
        unknown = await client.http.get(f"/api/v1/investigations/{uuid.uuid4()}{path}")
        assert unknown.status_code == 404, path
    assert (await client.http.get(f"/api/v1/investigations/{seed.ids['completed']}")).is_success
    assert (await client.http.get("/api/v1/investigations")).status_code == 200
    await client.login()  # no role: nothing
    nothing = await client.http.get("/api/v1/investigations", params=seed.window)
    assert nothing.status_code in (200, 403)
    if nothing.status_code == 200:
        assert nothing.json()["items"] == []


async def test_detail_trace_and_evidence(
    client: Client, seed: Seed, app_engine: AsyncEngine
) -> None:
    investigation_id = seed.ids["completed"]
    await _write_trace(app_engine, investigation_id, 4)
    await _write_evidence(app_engine, investigation_id)
    await client.login("team-a")
    bodies: list[str] = []

    detail = await client.http.get(f"/api/v1/investigations/{investigation_id}")
    assert detail.status_code == 200, detail.text
    bodies.append(detail.text)
    body = detail.json()
    assert body["id"] == str(investigation_id)
    assert body["rca"]["version"] == 1
    [hypothesis] = body["rca"]["hypotheses"]
    assert hypothesis["claim"] == "Deploy v2 introduced a null pointer"
    assert hypothesis["verifierVerdict"] == "SUPPORTED"
    assert hypothesis["citations"][0] == {
        "evidenceLabel": "E1",
        "role": "SUPPORTS",
        "sourceLink": "http://logs/q",
    }
    assert "sourceLink" not in hypothesis["citations"][1], "no link is omitted, not null"
    assert body["rca"]["manualNextSteps"] == ["check the deploy"]
    assert body["limitations"] == [
        {"source": "logs", "problem": "timeout", "impact": "no log evidence"}
    ]
    assert body["budget"]["used"]["tokens"] == 1000
    assert body["budget"]["used"]["toolCalls"] == 2
    assert body["budget"]["limits"]["tokens"] == 30000
    assert body["budget"]["limits"]["wallClockMs"] == 900_000
    assert body["postingMode"] == "SHADOW"
    [delivery] = body["deliveries"]
    assert delivery["status"] == "DELIVERED"
    assert delivery["channel"] == "MATTERMOST"
    [alert] = body["alerts"]
    assert alert["name"] == "CheckoutErrors"

    trace = await client.http.get(f"/api/v1/investigations/{investigation_id}/trace")
    assert trace.status_code == 200, trace.text
    bodies.append(trace.text)
    page = trace.json()
    assert [s["seq"] for s in page["steps"]] == [1, 2, 3, 4]
    assert page["chainVerified"] is True
    assert page["nextAfterSeq"] is None
    step = page["steps"][2]
    assert step["tokensIn"] == 12
    assert step["tokensOut"] == 2
    assert step["toolCalls"] == 1
    assert step["durationMs"] == 102
    assert step["type"] == "TOOL_CALL"
    assert step["phase"] == "GATHER"
    assert len(step["hash"]) == 64

    first = await client.http.get(
        f"/api/v1/investigations/{investigation_id}/trace", params={"limit": 2}
    )
    assert [s["seq"] for s in first.json()["steps"]] == [1, 2]
    assert first.json()["nextAfterSeq"] == 2
    assert first.json()["chainVerified"] is True
    second = await client.http.get(
        f"/api/v1/investigations/{investigation_id}/trace", params={"afterSeq": 2, "limit": 2}
    )
    assert [s["seq"] for s in second.json()["steps"]] == [3, 4]
    assert second.json()["chainVerified"] is True
    assert second.json()["nextAfterSeq"] is None

    evidence = await client.http.get(f"/api/v1/investigations/{investigation_id}/evidence/E1")
    assert evidence.status_code == 200, evidence.text
    bodies.append(evidence.text)
    item = evidence.json()
    assert item["label"] == "E1"
    assert item["sourceKind"] == "LOGS"
    assert item["status"] == "OK"
    assert item["sourceLink"] == "http://logs/q"
    assert item["redactionCounts"] == {"AWS_ACCESS_KEY": 1}
    assert "q" in item["query"]
    missing = await client.http.get(f"/api/v1/investigations/{investigation_id}/evidence/E9")
    assert missing.status_code == 404
    bad_label = await client.http.get(f"/api/v1/investigations/{investigation_id}/evidence/X1")
    assert bad_label.status_code == 400

    listed = await client.http.get("/api/v1/investigations", params=seed.window)
    bodies.append(listed.text)
    for text in bodies:
        assert CANARY not in text


async def test_purged_investigation_is_a_tombstone(client: Client, seed: Seed) -> None:
    await client.login("team-a")
    purged = seed.ids["purged"]
    detail = await client.http.get(f"/api/v1/investigations/{purged}")
    assert detail.status_code == 200, detail.text
    body = detail.json()
    assert body["status"] == "PURGED"
    assert body["service"] == seed.key_a
    assert body["outcome"] == "RCA"
    assert body["purgedAt"] is not None
    assert body["completedAt"] is not None
    for content in ("rca", "alerts", "deliveries", "limitations", "budget"):
        assert content not in body, content
    assert body.get("topHypothesis") is None
    for path in ("/trace", "/evidence/E1"):
        gone = await client.http.get(f"/api/v1/investigations/{purged}{path}")
        assert gone.status_code == 410, path
        assert gone.headers["content-type"].startswith("application/problem+json")


async def test_chain_breaks_after_retention_drop(
    client: Client, seed: Seed, app_engine: AsyncEngine, postgres: RoottrailPostgres
) -> None:
    """Steps 1-2 sit in a partition older than the retention floor; the retention role drops it.
    The remaining steps 3-4 no longer verify, on the first page and on a later page whose
    anchor (step 2, just before `afterSeq`) is gone."""
    investigation_id = seed.ids["running"]
    old = datetime.now(UTC) - timedelta(days=800)
    with postgres.connect(DbRole.RETENTION) as conn:
        conn.execute(
            "SELECT roottrail.ensure_partitions('trace_step', %s, %s)",
            (old - timedelta(days=1), old + timedelta(days=8)),
        )
    await _write_trace(app_engine, investigation_id, 2, at=old)
    await _write_trace(app_engine, investigation_id, 2)
    await client.login("team-a")
    url = f"/api/v1/investigations/{investigation_id}/trace"

    intact = (await client.http.get(url)).json()
    assert [s["seq"] for s in intact["steps"]] == [1, 2, 3, 4]
    assert intact["chainVerified"] is True
    boundary = (await client.http.get(url, params={"afterSeq": 2})).json()
    assert [s["seq"] for s in boundary["steps"]] == [3, 4]
    assert boundary["chainVerified"] is True

    with postgres.connect(DbRole.RETENTION) as conn:
        conn.execute(
            "SELECT * FROM roottrail.drop_partitions_before('trace_step', %s)",
            (old + timedelta(days=15),),
        )

    broken = (await client.http.get(url)).json()
    assert [s["seq"] for s in broken["steps"]] == [3, 4]
    assert broken["chainVerified"] is False
    later = (await client.http.get(url, params={"afterSeq": 2})).json()
    assert [s["seq"] for s in later["steps"]] == [3, 4]
    assert later["chainVerified"] is False, "the link to the step before afterSeq is checked"
    tail = (await client.http.get(url, params={"afterSeq": 3})).json()
    assert [s["seq"] for s in tail["steps"]] == [4]
    assert tail["chainVerified"] is True, "steps 3-4 are intact among themselves"


def _grade(conn: Any, investigation_id: uuid.UUID, at: datetime, verdict: str | None) -> None:
    conn.execute(
        "INSERT INTO roottrail.grade (id, investigation_id, verdict, actual_root_cause, "
        "usefulness, grader, channel, created_at) VALUES (%s, %s, %s, %s, %s, 'alice', 'WEB', %s)",
        (
            uuid.uuid4(),
            investigation_id,
            verdict,
            None if verdict in {None, "CORRECT"} else "the real cause",
            "USEFUL" if verdict is None else None,
            at,
        ),
    )


async def test_list_and_detail_show_the_latest_verdict(
    client: Client, seed: Seed, postgres: RoottrailPostgres
) -> None:
    """T139: `grade` is the latest verdict (usefulness-only rows skipped), `UNGRADED` without
    one; the filter matches it; a tombstone shows no grade even with left-over grade rows."""
    ids = seed.ids
    m = timedelta(minutes=1)
    with postgres.connect(DbRole.APP) as conn:
        _grade(conn, ids["completed"], seed.base + 10 * m, "CORRECT")
        _grade(conn, ids["completed"], seed.base + 11 * m, "WRONG")
        _grade(conn, ids["completed"], seed.base + 12 * m, None)  # usefulness-only
        _grade(conn, ids["other"], seed.base + 10 * m, "PARTIALLY_CORRECT")
        _grade(conn, ids["purged"], seed.base + 10 * m, "WRONG")
    await client.login("security")

    def get(**params: Any) -> Any:
        return client.http.get("/api/v1/investigations", params={**seed.window, **params})

    items = {i["id"]: i for i in (await get()).json()["items"]}
    assert items[str(ids["completed"])]["grade"] == "WRONG"
    assert items[str(ids["other"])]["grade"] == "PARTIALLY_CORRECT"
    assert items[str(ids["running"])]["grade"] == "UNGRADED"
    assert "grade" not in items[str(ids["purged"])]
    assert _ids(await get(grade="WRONG")) == [str(ids["completed"])]
    assert _ids(await get(grade="CORRECT")) == []
    assert _ids(await get(grade=["PARTIALLY_CORRECT", "UNGRADED"])) == [
        str(ids["other"]),
        str(ids["capped"]),
        str(ids["running"]),
    ]
    detail = (await client.http.get(f"/api/v1/investigations/{ids['completed']}")).json()
    assert detail["grade"] == "WRONG"
    assert detail["gradable"] is False  # AUDITOR never grades
    tombstone = (await client.http.get(f"/api/v1/investigations/{ids['purged']}")).json()
    assert "grade" not in tombstone
    assert tombstone["gradable"] is False

    await client.login("team-a")
    detail = (await client.http.get(f"/api/v1/investigations/{ids['completed']}")).json()
    assert detail["gradable"] is True
    running = (await client.http.get(f"/api/v1/investigations/{ids['running']}")).json()
    assert running["gradable"] is False
