"""T135: grade reminders (FR-029, research R13/R20).

One reminder 24 h after the investigation's alerts resolved while it is still ungraded: a direct
message to ``Investigation.resolver`` through ``ChatWriteGuard``'s resolver-DM rule, else a reply in
the RCA's own thread (the shadow channel; never the incident channel), and never twice. The job
runs over the real ``MattermostChatDelivery`` / ``MattermostClient`` / ``ChatWriteGuard`` against a
respx stub of Mattermost, and an in-memory ``GradeReminderStore`` (the SQL store is covered by the
app's integration tests).
"""

import json
import uuid
from collections.abc import Iterator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

import httpx
import pytest
import respx

from roottrail_delivery.mattermost import HmacOpenerSigner, MattermostChatDelivery, MattermostClient
from roottrail_delivery.mattermost.grade_reminder_job import (
    GradeReminderJob,
    MattermostUserIdDirectory,
    ReminderCandidate,
)
from roottrail_delivery.testing.fakes import StaticServiceCatalog
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import AuditAction, BudgetLimits, PostingMode, ServiceSnapshot
from roottrail_safety.killswitch import KillSwitchGuard, KillSwitchState, service_scope
from roottrail_safety.policy import ChatWriteGuard, ChatWriteProfile
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import InMemoryTraceWriter

BASE = "https://mm.example"
TOKEN = "tok-" + "z" * 22
NOW = datetime(2026, 12, 11, 12, 0, tzinfo=UTC)
SHADOW = "s" * 26
INCIDENT = "i" * 26
DM = "d" * 26
BOT = "b" * 26
RESOLVER = "r" * 26
ROOT_POST = "p" * 26
SERVICE_ID = uuid.UUID(int=7)
URL_TEMPLATE = "https://roottrail.example/investigations/{investigation_id}"


def _service(mode: PostingMode = PostingMode.SHADOW) -> ServiceSnapshot:
    return ServiceSnapshot(
        id=SERVICE_ID,
        key="checkout",
        display_name="Checkout",
        posting_mode=mode,
        shadow_channel_ref=SHADOW,
        incident_channel_ref=INCIDENT,
        budget=BudgetLimits(wall_clock_s=600, max_tokens=100_000, max_tool_calls=40, max_rounds=4),
    )


def _candidate(
    *,
    resolver: str | None = None,
    resolved_ago: timedelta = timedelta(hours=25),
    thread_channel: str | None = SHADOW,
    thread_post: str | None = ROOT_POST,
    chat_user: str | None = None,
) -> ReminderCandidate:
    return ReminderCandidate(
        investigation_id=uuid.uuid4(),
        service_id=SERVICE_ID,
        resolver=resolver,
        resolved_at=NOW - resolved_ago,
        thread_channel_ref=thread_channel,
        thread_post_id=thread_post,
        resolver_chat_user_id=chat_user,
    )


@dataclass
class FakeReminderStore:
    """``GradeReminderStore`` in memory: ``claim`` sets ``reminder_sent_at`` once."""

    candidates: list[ReminderCandidate] = field(default_factory=list[ReminderCandidate])
    sent_at: dict[uuid.UUID, datetime] = field(default_factory=dict[uuid.UUID, datetime])
    taken_elsewhere: set[uuid.UUID] = field(default_factory=set[uuid.UUID])
    released: list[uuid.UUID] = field(default_factory=list[uuid.UUID])

    async def due(
        self, now: datetime, delay: timedelta, lookback: timedelta, limit: int
    ) -> Sequence[ReminderCandidate]:
        return [
            c
            for c in self.candidates
            if c.investigation_id not in self.sent_at
            and now - lookback <= c.resolved_at <= now - delay
        ][:limit]

    async def claim(self, investigation_id: uuid.UUID, now: datetime) -> bool:
        if investigation_id in self.taken_elsewhere or investigation_id in self.sent_at:
            return False
        self.sent_at[investigation_id] = now
        return True

    async def release(self, investigation_id: uuid.UUID, claimed_at: datetime) -> None:
        if self.sent_at.get(investigation_id) == claimed_at:
            del self.sent_at[investigation_id]
            self.released.append(investigation_id)


@dataclass
class Mattermost:
    router: respx.MockRouter
    status: int = 201
    dm_status: int = 201
    calls: list[tuple[str, str, Any]] = field(default_factory=list[tuple[str, str, Any]])

    def __post_init__(self) -> None:
        self.router.route(method="POST", path="/api/v4/posts").mock(side_effect=self._post)
        self.router.route(method="POST", path="/api/v4/channels/direct").mock(
            side_effect=self._direct
        )

    def _record(self, request: httpx.Request) -> Any:
        body = json.loads(request.content) if request.content else None
        self.calls.append((request.method, request.url.path, body))
        return body

    async def _post(self, request: httpx.Request) -> httpx.Response:
        body = self._record(request)
        if self.status >= 300:
            return httpx.Response(self.status, json={"message": "nope"})
        return httpx.Response(201, json={"id": "n" * 26, "channel_id": body["channel_id"]})

    async def _direct(self, request: httpx.Request) -> httpx.Response:
        self._record(request)
        if self.dm_status >= 300:
            return httpx.Response(self.dm_status, json={"message": "nope"})
        return httpx.Response(201, json={"id": DM})

    def posts(self) -> list[dict[str, Any]]:
        return [b for _, p, b in self.calls if p == "/api/v4/posts"]


@dataclass
class Harness:
    job: GradeReminderJob
    store: FakeReminderStore
    mattermost: Mattermost
    writer: InMemoryTraceWriter
    kill_switch: KillSwitchState
    clock: FixedClock


@pytest.fixture
def router() -> Iterator[respx.MockRouter]:
    with respx.mock(base_url=BASE, assert_all_called=False) as mock:
        yield mock


def _harness(
    router: respx.MockRouter,
    candidates: Sequence[ReminderCandidate],
    *,
    mode: PostingMode = PostingMode.SHADOW,
) -> Harness:
    clock = FixedClock(NOW)
    kill_switch = KillSwitchState(clock)
    kill_switch.apply_snapshot({})
    writer = InMemoryTraceWriter(PipelineRedactor(HmacPseudonymiser(b"c" * 32)), now=clock.now)
    guard = ChatWriteGuard(ChatWriteProfile.FULL, KillSwitchGuard(kill_switch), writer)
    catalog = StaticServiceCatalog([_service(mode)])
    chat = MattermostChatDelivery(
        MattermostClient(BASE, TOKEN, guard),
        catalog,
        bot_user_id=BOT,
        actions_url="https://roottrail.example/api/v1/integrations/mattermost/actions",
        signer=HmacOpenerSigner(b"k" * 32),
        clock=clock,
    )
    store = FakeReminderStore(list(candidates))
    job = GradeReminderJob(
        chat,
        store,
        catalog,
        clock,
        investigation_url_template=URL_TEMPLATE,
        directory=MattermostUserIdDirectory(),
    )
    return Harness(job, store, Mattermost(router), writer, kill_switch, clock)


async def test_not_reminded_before_24_hours(router: respx.MockRouter) -> None:
    h = _harness(router, [_candidate(resolver=RESOLVER, resolved_ago=timedelta(hours=23))])
    assert await h.job.run_once() == 0
    assert h.mattermost.calls == []
    assert h.store.sent_at == {}


async def test_dm_to_the_resolver_through_the_guard(router: respx.MockRouter) -> None:
    candidate = _candidate(resolver=RESOLVER)
    h = _harness(router, [candidate])
    assert await h.job.run_once() == 1
    direct = [b for _, p, b in h.mattermost.calls if p == "/api/v4/channels/direct"]
    assert direct == [[BOT, RESOLVER]]
    posts = h.mattermost.posts()
    assert len(posts) == 1
    assert posts[0]["channel_id"] == DM
    assert "root_id" not in posts[0]
    assert URL_TEMPLATE.format(investigation_id=candidate.investigation_id) in posts[0]["message"]
    assert h.store.sent_at == {candidate.investigation_id: NOW}
    writes = [e for e in h.writer.audit_events if e.action is AuditAction.EXTERNAL_CALL]
    assert len(writes) == 2  # direct channel + post, both approved writes
    assert all(e.approved is True for e in writes)


async def test_without_resolver_a_reply_in_the_rca_shadow_thread(router: respx.MockRouter) -> None:
    candidate = _candidate(resolver=None)
    h = _harness(router, [candidate])
    assert await h.job.run_once() == 1
    posts = h.mattermost.posts()
    assert len(posts) == 1
    assert posts[0]["channel_id"] == SHADOW
    assert posts[0]["root_id"] == ROOT_POST
    assert not [c for c in h.mattermost.calls if c[1] == "/api/v4/channels/direct"]
    assert candidate.investigation_id in h.store.sent_at


async def test_an_sso_resolver_without_a_mattermost_id_gets_the_thread_reply(
    router: respx.MockRouter,
) -> None:
    h = _harness(router, [_candidate(resolver="alice@corp.example")])
    assert await h.job.run_once() == 1
    posts = h.mattermost.posts()
    assert [p["channel_id"] for p in posts] == [SHADOW]


async def test_never_the_incident_channel(router: respx.MockRouter) -> None:
    candidate = _candidate(resolver=None, thread_channel=INCIDENT)
    h = _harness(router, [candidate], mode=PostingMode.ASSIST)
    assert await h.job.run_once() == 0
    assert h.mattermost.calls == []
    # Nothing was sent, so the reminder is still owed (a resolver may be known later).
    assert h.store.sent_at == {}


async def test_no_delivered_thread_and_no_resolver_sends_nothing(router: respx.MockRouter) -> None:
    h = _harness(router, [_candidate(resolver=None, thread_channel=None, thread_post=None)])
    assert await h.job.run_once() == 0
    assert h.mattermost.calls == []
    assert h.store.sent_at == {}


async def test_never_twice(router: respx.MockRouter) -> None:
    candidate = _candidate(resolver=RESOLVER)
    h = _harness(router, [candidate])
    assert await h.job.run_once() == 1
    h.clock.advance(timedelta(hours=1))
    assert await h.job.run_once() == 0
    h.clock.advance(timedelta(hours=1))
    assert await h.job.run_once() == 0
    assert len(h.mattermost.posts()) == 1
    assert h.store.sent_at == {candidate.investigation_id: NOW}


async def test_claimed_by_another_replica_is_not_sent(router: respx.MockRouter) -> None:
    candidate = _candidate(resolver=RESOLVER)
    h = _harness(router, [candidate])
    h.store.taken_elsewhere.add(candidate.investigation_id)
    assert await h.job.run_once() == 0
    assert h.mattermost.calls == []


async def test_dm_refused_falls_back_to_the_thread(router: respx.MockRouter) -> None:
    h = _harness(router, [_candidate(resolver=RESOLVER)])
    h.mattermost.dm_status = 403
    assert await h.job.run_once() == 1
    assert [p["channel_id"] for p in h.mattermost.posts()] == [SHADOW]


async def test_failure_releases_the_claim_and_the_next_run_sends_once(
    router: respx.MockRouter,
) -> None:
    candidate = _candidate(resolver=None)
    h = _harness(router, [candidate])
    h.mattermost.status = 503
    assert await h.job.run_once() == 0
    assert h.store.sent_at == {}
    assert h.store.released == [candidate.investigation_id]
    h.mattermost.status = 201
    h.clock.advance(timedelta(hours=1))
    assert await h.job.run_once() == 1
    assert await h.job.run_once() == 0
    assert len([p for p in h.mattermost.posts() if p["channel_id"] == SHADOW]) == 2  # 1 failed


async def test_kill_switch_blocks_the_reminder(router: respx.MockRouter) -> None:
    h = _harness(router, [_candidate(resolver=RESOLVER)])
    h.kill_switch.apply_snapshot({service_scope(SERVICE_ID): True})
    assert await h.job.run_once() == 0
    assert h.mattermost.calls == []
    assert h.store.sent_at == {}
    blocked = [e for e in h.writer.audit_events if e.action is AuditAction.EXTERNAL_CALL_BLOCKED]
    assert blocked


async def test_tick_never_raises(router: respx.MockRouter) -> None:
    h = _harness(router, [])

    async def broken(*_: object) -> Sequence[ReminderCandidate]:
        raise RuntimeError("database down")

    h.store.due = broken  # type: ignore[method-assign]
    await h.job.tick()


async def test_mattermost_user_id_directory() -> None:
    directory = MattermostUserIdDirectory()
    assert await directory.mattermost_user_id(RESOLVER) == RESOLVER
    assert await directory.mattermost_user_id("alice@corp.example") is None
    assert await directory.mattermost_user_id("R" * 26) is None


async def test_sso_resolver_with_a_stored_mattermost_id_gets_the_dm(
    router: respx.MockRouter,
) -> None:
    """Revision 0011: the resolver's own accepted Mattermost click stored their user id."""
    candidate = _candidate(resolver="alice@corp.example", chat_user=RESOLVER)
    h = _harness(router, [candidate])

    assert await h.job.run_once() == 1

    direct = [b for _, p, b in h.mattermost.calls if p == "/api/v4/channels/direct"]
    assert direct == [[BOT, RESOLVER]]
    assert [p["channel_id"] for p in h.mattermost.posts()] == [DM]


async def test_a_malformed_stored_id_falls_back_to_the_thread_reply(
    router: respx.MockRouter,
) -> None:
    candidate = _candidate(resolver="alice@corp.example", chat_user="not-a-mattermost-id")
    h = _harness(router, [candidate])

    assert await h.job.run_once() == 1

    assert not [p for _, p, _ in h.mattermost.calls if p == "/api/v4/channels/direct"]
    assert h.mattermost.posts()[0]["root_id"] == ROOT_POST
