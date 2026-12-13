"""T149: posting modes (FR-020, FR-022, US4-1, US4-2).

SHADOW posts only to the shadow channel and ASSIST only to the incident channel; the mode is read
when each RCA version is delivered (not when the investigation started); ASSIST is rejected without
an incident channel; every change writes `POSTING_MODE_CHANGED` with the mode before and after.
The gate is lowered (`lenient_gate_api`: one graded shadow-mode RCA) so the switch is applied.
"""

import uuid
from typing import Any

import psycopg.rows
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.persistence.delivery_store import SqlDeliveryAttemptStore
from roottrail_app.persistence.repositories import SqlInvestigationRepository
from roottrail_delivery.delivery_service import DeliveryService
from roottrail_delivery.spi import ChannelRef, DeliveryReceipt, RcaMessage, UserRef
from roottrail_delivery.testing.contract import sample_message
from roottrail_domain.clock import SystemClock
from roottrail_domain.model import PostingMode

SHADOW_CHANNEL = "shadowchannel0000000000000"  # conftest.py SHADOW_CHANNEL
INCIDENT_CHANNEL = "incidentchannel00000000000"  # conftest.py INCIDENT_CHANNEL

GateApi = Any  # the `lenient_gate_api` fixture of conftest.py

pytestmark = pytest.mark.integration


class RecordingChat:
    platform = "mattermost"

    def __init__(self) -> None:
        self.posts: list[tuple[str, uuid.UUID]] = []
        self.updates: list[str] = []

    async def post(self, channel: ChannelRef, message: RcaMessage) -> DeliveryReceipt:
        assert channel.investigation_id is not None
        self.posts.append((channel.id, channel.investigation_id))
        return DeliveryReceipt(
            platform="mattermost", channel=channel, post_id=f"post{len(self.posts)}"
        )

    async def update(self, original: DeliveryReceipt, message: RcaMessage) -> DeliveryReceipt:
        self.updates.append(original.channel.id)
        return original

    async def reply(self, root: DeliveryReceipt, markdown: str) -> DeliveryReceipt:
        raise AssertionError("no replies expected")

    async def send_direct(self, user: UserRef, markdown: str) -> None:
        raise AssertionError("no direct messages expected")


class StaticMessages:
    async def load(
        self, investigation_id: uuid.UUID, rca_version: int, mode: PostingMode
    ) -> RcaMessage:
        return sample_message(investigation_id=investigation_id, mode=mode)


def delivery(api: GateApi, engine: AsyncEngine, chat: RecordingChat) -> DeliveryService:
    return DeliveryService(
        chat,
        SqlDeliveryAttemptStore(engine),
        StaticMessages(),
        SqlInvestigationRepository(engine),
        api.catalog,
        SystemClock(),
    )


def attempts(api: GateApi, investigation_id: uuid.UUID) -> list[tuple[int, str, str, str]]:
    with api.postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(
            "SELECT rca_version, channel_ref, posting_mode_at_delivery, status "
            "FROM roottrail.delivery_attempt WHERE investigation_id = %s "
            "ORDER BY rca_version, attempt_no",
            (investigation_id,),
        )
        return [
            (r["rca_version"], r["channel_ref"], r["posting_mode_at_delivery"], r["status"])
            for r in cur.fetchall()
        ]


def new_investigation(api: GateApi, service_id: str) -> uuid.UUID:
    investigation_id: uuid.UUID = api.new_investigation(service_id)
    return investigation_id


async def test_each_rca_goes_only_to_the_channel_of_the_mode_at_delivery(
    lenient_gate_api: GateApi, app_engine: AsyncEngine
) -> None:
    api = lenient_gate_api
    service = await api.onboard()
    chat = RecordingChat()
    publisher = delivery(api, app_engine, chat)

    # SHADOW: the shadow channel only.
    first = new_investigation(api, service["id"])
    await publisher.publish(first, 1)
    assert chat.posts == [(SHADOW_CHANNEL, first)]
    assert attempts(api, first) == [(1, SHADOW_CHANNEL, "SHADOW", "DELIVERED")]

    # The gate (lowered) is met by one graded shadow-mode RCA; the operator switches to ASSIST.
    api.seed_graded(service["id"], correct=1)
    await api.login("ops", "team-a")
    assert (await api.switch(service["key"], "ASSIST", "Gate met")).status_code == 200

    # The mode is read at delivery time: the amendment of the investigation that started in
    # SHADOW goes to the incident channel (a new post there, nothing updated in shadow).
    await publisher.amend(first, 2)
    assert chat.posts[1:] == [(INCIDENT_CHANNEL, first)]
    assert chat.updates == []
    assert attempts(api, first)[1:] == [(2, INCIDENT_CHANNEL, "ASSIST", "DELIVERED")]
    second = new_investigation(api, service["id"])
    await publisher.publish(second, 1)
    assert chat.posts[2:] == [(INCIDENT_CHANNEL, second)]
    assert attempts(api, second) == [(1, INCIDENT_CHANNEL, "ASSIST", "DELIVERED")]

    # Back to SHADOW: the next RCA goes to the shadow channel only.
    assert (await api.switch(service["key"], "SHADOW", "Review")).status_code == 200
    third = new_investigation(api, service["id"])
    await publisher.publish(third, 1)
    assert chat.posts[3:] == [(SHADOW_CHANNEL, third)]
    assert attempts(api, third) == [(1, SHADOW_CHANNEL, "SHADOW", "DELIVERED")]

    changes = api.audit(service["id"], "POSTING_MODE_CHANGED")
    assert [
        (c["before"]["posting_mode"], c["after"]["posting_mode"], c["actor"]) for c in changes
    ] == [
        ("SHADOW", "ASSIST", "alice"),
        ("ASSIST", "SHADOW", "alice"),
    ]
    assert [c["after"]["reason"] for c in changes] == ["Gate met", "Review"]


async def test_assist_is_rejected_without_an_incident_channel(lenient_gate_api: GateApi) -> None:
    api = lenient_gate_api
    service = await api.onboard(incident=None)
    api.seed_graded(service["id"], correct=1)
    await api.login("ops", "team-a")

    response = await api.switch(service["key"], "ASSIST", "Gate met")

    assert response.status_code == 422, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    assert "incident channel" in response.json()["detail"]
    assert api.mode(service["id"]) == "SHADOW"
    assert not api.audit(service["id"], "POSTING_MODE_CHANGED", "POSTING_MODE_CHANGE_REFUSED")


async def test_system_revert_to_shadow(lenient_gate_api: GateApi) -> None:
    """The system path the waiver expiry task (T150b) uses: actor `system`, no gate."""
    api = lenient_gate_api
    service = await api.onboard()
    api.seed_graded(service["id"], correct=1)
    await api.login("ops", "team-a")
    assert (await api.switch(service["key"], "ASSIST", "Gate met")).status_code == 200

    record = await api.posting_modes.revert_to_shadow(
        uuid.UUID(service["id"]), "ASSIST_GATE_WAIVER_EXPIRED"
    )

    assert record is not None
    assert record.definition.posting_mode is PostingMode.SHADOW
    again = await api.posting_modes.revert_to_shadow(
        uuid.UUID(service["id"]), "ASSIST_GATE_WAIVER_EXPIRED"
    )
    assert again is None, "already SHADOW: nothing changes"
    last = api.audit(service["id"], "POSTING_MODE_CHANGED")[-1]
    assert last["actor"] == "system"
    assert last["actor_role"] is None
    assert last["before"]["posting_mode"] == "ASSIST"
    assert last["after"]["posting_mode"] == "SHADOW"
    assert last["after"]["reason"] == "ASSIST_GATE_WAIVER_EXPIRED"
    assert last["after"]["basis"] == "WAIVER_EXPIRED"
