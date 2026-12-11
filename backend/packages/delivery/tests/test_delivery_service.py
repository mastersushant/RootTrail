"""DeliveryService (T093, FR-022, FR-023): attempt rows, backoff, give-up, amend/reply, posting
mode at delivery time and operator re-delivery."""

import asyncio
import uuid
from datetime import UTC, datetime, timedelta
from typing import TYPE_CHECKING

import pytest

from roottrail_delivery.delivery_service import (
    MAX_ATTEMPTS,
    DeliveryService,
    RedeliveryRequests,
    backoff,
    series_position,
)
from roottrail_delivery.spi import (
    ChannelRef,
    DeliveryReceipt,
    Permanent,
    RcaMessage,
    Retryable,
    UserRef,
)
from roottrail_delivery.testing.contract import sample_message
from roottrail_delivery.testing.fakes import InMemoryDeliveryAttemptStore, StaticServiceCatalog
from roottrail_domain.clock import FixedClock
from roottrail_domain.model import (
    BudgetLimits,
    DeliveryStatus,
    HumanActionSource,
    InvestigationStatus,
    InvestigationSummary,
    PostingMode,
    ServiceSnapshot,
)

if TYPE_CHECKING:
    from roottrail_domain.ports import RcaPublisher

NOW = datetime(2026, 12, 10, 12, 0, tzinfo=UTC)
SERVICE_ID = uuid.UUID(int=7)
INV = uuid.UUID(int=42)
SHADOW = "s" * 26
INCIDENT = "i" * 26


def _service(
    mode: PostingMode = PostingMode.SHADOW, incident: str | None = INCIDENT
) -> ServiceSnapshot:
    return ServiceSnapshot(
        id=SERVICE_ID,
        key="checkout",
        display_name="Checkout",
        posting_mode=mode,
        shadow_channel_ref=SHADOW,
        incident_channel_ref=incident,
        budget=BudgetLimits(wall_clock_s=600, max_tokens=100_000, max_tool_calls=40, max_rounds=4),
    )


class FakeChat:
    platform = "mattermost"

    def __init__(self) -> None:
        self.outcomes: list[Exception | None] = []
        self.calls: list[tuple[str, object, object]] = []
        self.counter = 0

    def _next(self) -> None:
        if self.outcomes:
            outcome = self.outcomes.pop(0)
            if outcome is not None:
                raise outcome

    async def post(self, channel: ChannelRef, message: RcaMessage) -> DeliveryReceipt:
        self.calls.append(("post", channel, message))
        self._next()
        self.counter += 1
        return DeliveryReceipt(
            platform="mattermost", channel=channel, post_id=f"post{self.counter}"
        )

    async def update(self, original: DeliveryReceipt, message: RcaMessage) -> DeliveryReceipt:
        self.calls.append(("update", original, message))
        self._next()
        return original

    async def reply(self, root: DeliveryReceipt, markdown: str) -> DeliveryReceipt:
        self.calls.append(("reply", root, markdown))
        self._next()
        return DeliveryReceipt(
            platform="mattermost", channel=root.channel, post_id="r", root_id=root.post_id
        )

    async def send_direct(self, user: UserRef, markdown: str) -> None:
        self.calls.append(("direct", user, markdown))


class FakeInvestigations:
    async def get(self, investigation_id: uuid.UUID) -> InvestigationSummary | None:
        if investigation_id != INV:
            return None
        return InvestigationSummary(
            id=INV,
            service_id=SERVICE_ID,
            status=InvestigationStatus.REPORTING,
            severity_rank=1,
            group_opened_at=NOW,
            first_alert_at=NOW,
        )

    async def transition(
        self,
        investigation_id: uuid.UUID,
        expected: InvestigationStatus,
        target: InvestigationStatus,
        at: datetime,
    ) -> bool:
        del investigation_id, expected, target, at
        return True


class FakeMessages:
    def __init__(self) -> None:
        self.versions = {1, 2}
        self.fail: Exception | None = None

    async def load(
        self, investigation_id: uuid.UUID, rca_version: int, mode: PostingMode
    ) -> RcaMessage:
        if self.fail is not None:
            raise self.fail
        if rca_version not in self.versions:
            raise LookupError(rca_version)
        return sample_message(
            investigation_id=investigation_id, mode=mode, next_steps=(f"v{rca_version}",)
        )


class FakeAcks:
    def __init__(self) -> None:
        self.records: list[tuple[uuid.UUID, HumanActionSource, str, datetime]] = []

    async def record(
        self, investigation_id: uuid.UUID, source: HumanActionSource, actor: str, at: datetime
    ) -> bool:
        self.records.append((investigation_id, source, actor, at))
        return len(self.records) == 1


class World:
    def __init__(self, service: ServiceSnapshot | None = None) -> None:
        self.clock = FixedClock(NOW)
        self.chat = FakeChat()
        self.store = InMemoryDeliveryAttemptStore()
        self.messages = FakeMessages()
        self.catalog = StaticServiceCatalog([service or _service()])
        self.service = DeliveryService(
            self.chat, self.store, self.messages, FakeInvestigations(), self.catalog, self.clock
        )
        self.acks = FakeAcks()
        self.redelivery = RedeliveryRequests(self.store, self.clock, self.acks)

    def statuses(self) -> list[tuple[int, DeliveryStatus]]:
        return [(r.attempt_no, r.status) for r in self.store.rows]


@pytest.fixture
def world() -> World:
    return World()


def test_delivery_service_is_an_rca_publisher(world: World) -> None:
    publisher: RcaPublisher = world.service
    assert publisher is world.service


def test_backoff_schedule() -> None:
    delays = [backoff(p).total_seconds() for p in range(1, MAX_ATTEMPTS)]
    assert delays[:6] == [5, 10, 20, 40, 80, 160]
    assert all(d == 300 for d in delays[6:])
    assert [series_position(n) for n in (1, 12, 13, 24, 25)] == [1, 12, 1, 12, 1]


async def test_publish_posts_to_the_shadow_channel_and_records_delivered(world: World) -> None:
    await world.service.publish(INV, 1)
    (kind, channel, message) = world.chat.calls[0]
    assert kind == "post"
    assert isinstance(channel, ChannelRef)
    assert channel.id == SHADOW
    assert isinstance(message, RcaMessage)
    assert message.mode is PostingMode.SHADOW
    (row,) = world.store.rows
    assert row.status is DeliveryStatus.DELIVERED
    assert row.attempt_no == 1
    assert row.external_post_id == "post1"
    assert row.delivered_at == NOW
    assert row.next_attempt_at is None
    assert row.posting_mode_at_delivery is PostingMode.SHADOW


async def test_assist_mode_posts_to_the_incident_channel() -> None:
    world = World(_service(PostingMode.ASSIST))
    await world.service.publish(INV, 1)
    channel = world.chat.calls[0][1]
    assert isinstance(channel, ChannelRef)
    assert channel.id == INCIDENT
    assert world.store.rows[0].posting_mode_at_delivery is PostingMode.ASSIST


async def test_assist_without_incident_channel_gives_up() -> None:
    world = World(_service(PostingMode.ASSIST, incident=None))
    await world.service.publish(INV, 1)
    assert world.statuses() == [(1, DeliveryStatus.GAVE_UP)]
    assert not world.chat.calls


async def test_retryable_failures_back_off_then_deliver(world: World) -> None:
    world.chat.outcomes = [Retryable("503"), Retryable("429", retry_after=60), None]
    await world.service.publish(INV, 1)
    first = world.store.rows[0]
    assert first.status is DeliveryStatus.FAILED
    assert first.next_attempt_at == NOW + timedelta(seconds=5)
    assert first.error == "503"

    assert await world.service.retry_due() == 0  # not yet due
    world.clock.advance(timedelta(seconds=5))
    assert await world.service.retry_due() == 1
    second = world.store.rows[1]
    assert second.attempt_no == 2
    assert second.status is DeliveryStatus.FAILED
    assert second.next_attempt_at == world.clock.now() + timedelta(seconds=60)  # Retry-After wins
    assert world.store.rows[0].next_attempt_at is None  # claimed

    world.clock.advance(timedelta(seconds=60))
    assert await world.service.retry_due() == 1
    assert world.statuses() == [
        (1, DeliveryStatus.FAILED),
        (2, DeliveryStatus.FAILED),
        (3, DeliveryStatus.DELIVERED),
    ]


async def test_gives_up_after_twelve_tries(world: World) -> None:
    world.chat.outcomes = [Retryable("503")] * MAX_ATTEMPTS
    await world.service.publish(INV, 1)
    for _ in range(MAX_ATTEMPTS - 1):
        world.clock.advance(timedelta(minutes=5))
        assert await world.service.retry_due() == 1
    assert len(world.store.rows) == MAX_ATTEMPTS
    assert world.store.rows[-1].status is DeliveryStatus.GAVE_UP
    assert world.store.rows[-1].next_attempt_at is None
    world.clock.advance(timedelta(hours=1))
    assert await world.service.retry_due() == 0


async def test_permanent_failure_gives_up_immediately(world: World) -> None:
    world.chat.outcomes = [Permanent("mattermost: POST /api/v4/posts failed (403)")]
    await world.service.publish(INV, 1)
    assert world.statuses() == [(1, DeliveryStatus.GAVE_UP)]
    assert world.store.rows[0].error == "mattermost: POST /api/v4/posts failed (403)"


async def test_missing_rca_version_gives_up(world: World) -> None:
    await world.service.publish(INV, 9)
    assert world.statuses() == [(1, DeliveryStatus.GAVE_UP)]
    assert not world.chat.calls


async def test_unloadable_rca_is_retried(world: World) -> None:
    world.messages.fail = ConnectionError("db down")
    await world.service.publish(INV, 1)
    assert world.statuses() == [(1, DeliveryStatus.FAILED)]
    world.messages.fail = None
    world.clock.advance(timedelta(seconds=5))
    await world.service.retry_due()
    assert world.statuses()[-1] == (2, DeliveryStatus.DELIVERED)


async def test_amend_updates_the_delivered_post(world: World) -> None:
    await world.service.publish(INV, 1)
    await world.service.amend(INV, 2)
    kind, original, message = world.chat.calls[-1]
    assert kind == "update"
    assert isinstance(original, DeliveryReceipt)
    assert original.post_id == "post1"
    assert isinstance(message, RcaMessage)
    assert message.next_steps == ("v2",)
    latest = world.store.rows[-1]
    assert (latest.rca_version, latest.status, latest.external_post_id) == (
        2,
        DeliveryStatus.DELIVERED,
        "post1",
    )


async def test_amend_without_a_delivered_post_posts(world: World) -> None:
    await world.service.amend(INV, 2)
    assert world.chat.calls[0][0] == "post"


async def test_publish_twice_does_not_double_post(world: World) -> None:
    await world.service.publish(INV, 1)
    await world.service.publish(INV, 1)
    assert len(world.chat.calls) == 1


async def test_reply_goes_to_the_delivered_thread(world: World) -> None:
    await world.service.reply(INV, "nothing delivered yet")
    assert not world.chat.calls
    await world.service.publish(INV, 1)
    await world.service.reply(INV, "Auto-resolved")
    kind, root, text = world.chat.calls[-1]
    assert kind == "reply"
    assert isinstance(root, DeliveryReceipt)
    assert root.post_id == "post1"
    assert text == "Auto-resolved"


async def test_reply_failure_does_not_raise(world: World) -> None:
    await world.service.publish(INV, 1)
    world.chat.outcomes = [Retryable("503")]
    await world.service.reply(INV, "x")


async def test_cancellation_leaves_the_try_pending_and_retried_later(world: World) -> None:
    gate = asyncio.Event()

    async def slow_post(channel: ChannelRef, message: RcaMessage) -> DeliveryReceipt:
        await gate.wait()
        raise AssertionError

    world.chat.post = slow_post  # type: ignore[method-assign]
    task = asyncio.create_task(world.service.publish(INV, 1))
    await asyncio.sleep(0.05)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    (row,) = world.store.rows
    assert row.status is DeliveryStatus.PENDING
    assert row.delivered_at is None
    assert row.next_attempt_at is not None
    assert row.next_attempt_at > NOW


async def test_redelivery_after_give_up_starts_a_new_series(world: World) -> None:
    world.chat.outcomes = [Permanent("403")]
    await world.service.publish(INV, 1)
    assert await world.redelivery.request(INV, "alice") is True
    assert world.acks.records == [(INV, HumanActionSource.ROOTTRAIL_ACTION, "alice", NOW)]
    pending = world.store.rows[-1]
    assert (pending.attempt_no, pending.status, pending.next_attempt_at) == (
        13,
        DeliveryStatus.PENDING,
        NOW,
    )
    assert await world.service.retry_due() == 1
    assert world.statuses() == [(1, DeliveryStatus.GAVE_UP), (13, DeliveryStatus.DELIVERED)]


async def test_redelivery_replaces_a_scheduled_retry(world: World) -> None:
    world.chat.outcomes = [Retryable("503")]
    await world.service.publish(INV, 1)
    assert await world.redelivery.request(INV, "alice") is True
    assert world.store.rows[0].next_attempt_at is None
    world.clock.advance(timedelta(seconds=10))
    assert await world.service.retry_due() == 1
    assert world.statuses() == [(1, DeliveryStatus.FAILED), (13, DeliveryStatus.DELIVERED)]


@pytest.mark.parametrize("state", ["none", "delivered", "pending"])
async def test_redelivery_refused_when_nothing_to_do(world: World, state: str) -> None:
    if state == "delivered":
        await world.service.publish(INV, 1)
    if state == "pending":
        world.chat.outcomes = [Permanent("403")]
        await world.service.publish(INV, 1)
        await world.redelivery.request(INV, "alice")
    before = list(world.store.rows)
    assert await world.redelivery.request(INV, "bob") is False
    assert world.store.rows == before


async def test_unknown_investigation_is_skipped(world: World) -> None:
    await world.service.publish(uuid.UUID(int=1), 1)
    assert not world.store.rows
    assert not world.chat.calls
