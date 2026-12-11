"""Optional Mattermost smoke test (T067a, marker ``mattermost_smoke``; excluded from ``check``).

Runs ``MattermostChatDelivery`` against the real server API (``TestImages.MATTERMOST`` = the local
stack's 10.5.1, on a throwaway PostgreSQL) instead of the respx stub: the bot posts an RCA with
opener buttons, amends it, replies in the thread, sends a DM, and opens a dialog with a real
``trigger_id`` obtained by pressing one of the posted buttons. Never touches the local stack.

    uv run python -m pytest -m mattermost_smoke backend/packages/delivery   (needs Docker)
"""

import asyncio
import json
import socket
import time
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from typing import Any, Final, cast

import httpx
import pytest
from pytest_httpserver import HTTPServer
from testcontainers.community.postgres import PostgresContainer
from testcontainers.core.container import DockerContainer
from testcontainers.core.network import Network
from werkzeug import Request, Response

from roottrail_app.testing.images import TestImages
from roottrail_delivery.mattermost import (
    HmacOpenerSigner,
    MattermostChatDelivery,
    MattermostClient,
)
from roottrail_delivery.spi import ChannelRef, UserRef
from roottrail_delivery.testing.contract import sample_message
from roottrail_delivery.testing.fakes import StaticServiceCatalog
from roottrail_domain.clock import SystemClock
from roottrail_domain.model import AuditAction, BudgetLimits, ServiceSnapshot
from roottrail_safety.killswitch import KillSwitchGuard, KillSwitchState
from roottrail_safety.policy import ChatTarget, ChatWriteGuard, ChatWriteProfile
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import InMemoryTraceWriter

pytestmark = pytest.mark.mattermost_smoke

_DB_PASSWORD: Final = "smoke-only-mm"  # noqa: S105 - throwaway container
_ADMIN: Final = "smokeadmin"
_ADMIN_PASSWORD: Final = "Smoke-only-Passw0rd!"  # noqa: S105 - throwaway container
_START_TIMEOUT_S: Final = 240.0


@dataclass(frozen=True)
class MattermostServer:
    base_url: str
    admin_token: str
    admin_id: str
    bot_id: str
    bot_token: str
    channel_id: str


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("0.0.0.0", 0))  # noqa: S104 - reachable from the Mattermost container
        return int(s.getsockname()[1])


@pytest.fixture
def callback_server() -> Iterator[HTTPServer]:
    """The RootTrail callback endpoint, on all interfaces so the container reaches it."""
    server = HTTPServer(host="0.0.0.0", port=_free_port())  # noqa: S104 - see docstring
    server.start()
    try:
        yield server
    finally:
        server.clear()
        if server.is_running():
            server.stop()


def _wait_ready(base_url: str) -> None:
    deadline = time.monotonic() + _START_TIMEOUT_S
    while time.monotonic() < deadline:
        try:
            if httpx.get(f"{base_url}/api/v4/system/ping", timeout=5).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(3)
    pytest.fail("Mattermost did not become ready")


def _api(base_url: str, token: str, method: str, path: str, body: object = None) -> Any:
    response = httpx.request(
        method,
        f"{base_url}/api/v4{path}",
        headers={"Authorization": f"Bearer {token}"},
        json=body,
        timeout=30,
    )
    assert response.status_code < 300, f"{method} {path}: {response.status_code}"
    return response.json() if response.content else None


@pytest.fixture(scope="module")
def mattermost() -> Iterator[MattermostServer]:
    with Network() as network:
        postgres = (
            PostgresContainer(
                TestImages.PGVECTOR,
                username="mmuser",
                password=_DB_PASSWORD,
                dbname="mattermost",
                driver=None,
            )
            .with_network(network)
            .with_network_aliases("db")
        )
        with postgres:
            server = (
                DockerContainer(TestImages.MATTERMOST)
                .with_network(network)
                .with_exposed_ports(8065)
                .with_env("MM_SQLSETTINGS_DRIVERNAME", "postgres")
                .with_env(
                    "MM_SQLSETTINGS_DATASOURCE",
                    f"postgres://mmuser:{_DB_PASSWORD}@db:5432/mattermost?sslmode=disable",
                )
                .with_env("MM_SERVICESETTINGS_ENABLEBOTACCOUNTCREATION", "true")
                .with_env("MM_SERVICESETTINGS_ENABLEUSERACCESSTOKENS", "true")
                .with_env("MM_SERVICESETTINGS_ENABLELOCALMODE", "true")
                .with_env(
                    "MM_SERVICESETTINGS_ALLOWEDUNTRUSTEDINTERNALCONNECTIONS",
                    "host.docker.internal",
                )
                .with_env("MM_LOGSETTINGS_ENABLEDIAGNOSTICS", "false")
                .with_env("MM_EMAILSETTINGS_SENDEMAILNOTIFICATIONS", "false")
                .with_kwargs(extra_hosts={"host.docker.internal": "host-gateway"})
            )
            with server:
                base_url = (
                    f"http://{server.get_container_host_ip()}:{server.get_exposed_port(8065)}"
                )
                _wait_ready(base_url)
                yield _bootstrap(server, base_url)


def _bootstrap(server: DockerContainer, base_url: str) -> MattermostServer:
    created = server.exec(
        [
            "mmctl",
            "--local",
            "user",
            "create",
            "--email",
            "smoke@example.test",
            "--username",
            _ADMIN,
            "--password",
            _ADMIN_PASSWORD,
            "--system-admin",
            "--email-verified",
        ]
    )
    assert created.exit_code == 0, "mmctl user create failed"
    login = httpx.post(
        f"{base_url}/api/v4/users/login",
        json={"login_id": _ADMIN, "password": _ADMIN_PASSWORD},
        timeout=30,
    )
    assert login.status_code == 200
    admin_token = login.headers["Token"]
    admin_id = login.json()["id"]
    team = _api(
        base_url,
        admin_token,
        "POST",
        "/teams",
        {"name": "smoke", "display_name": "Smoke", "type": "I"},
    )
    channel = _api(
        base_url,
        admin_token,
        "POST",
        "/channels",
        {"team_id": team["id"], "name": "rt-shadow", "display_name": "RT Shadow", "type": "P"},
    )
    bot = _api(
        base_url,
        admin_token,
        "POST",
        "/bots",
        {"username": "roottrail-bot", "display_name": "RootTrail"},
    )
    bot_id = bot["user_id"]
    _api(
        base_url,
        admin_token,
        "POST",
        f"/teams/{team['id']}/members",
        {"team_id": team["id"], "user_id": bot_id},
    )
    _api(base_url, admin_token, "POST", f"/channels/{channel['id']}/members", {"user_id": bot_id})
    token = _api(base_url, admin_token, "POST", f"/users/{bot_id}/tokens", {"description": "smoke"})
    return MattermostServer(
        base_url=base_url,
        admin_token=admin_token,
        admin_id=admin_id,
        bot_id=bot_id,
        bot_token=token["token"],
        channel_id=channel["id"],
    )


async def test_bot_posts_replies_and_opens_a_dialog(
    mattermost: MattermostServer, callback_server: HTTPServer
) -> None:
    port = callback_server.port
    actions_url = f"http://host.docker.internal:{port}/api/v1/integrations/mattermost/actions"
    dialogs_url = f"http://host.docker.internal:{port}/api/v1/integrations/mattermost/dialogs"
    triggers: list[dict[str, Any]] = []

    def on_action(request: Request) -> Response:
        triggers.append(cast("dict[str, Any]", json.loads(request.data)))
        return Response(json.dumps({}), content_type="application/json")

    callback_server.expect_request("/api/v1/integrations/mattermost/actions").respond_with_handler(
        on_action
    )

    service_id = uuid.uuid4()
    investigation_id = uuid.uuid4()
    clock = SystemClock()
    kill_switch = KillSwitchState(clock)
    kill_switch.apply_snapshot({})
    writer = InMemoryTraceWriter(PipelineRedactor(HmacPseudonymiser(b"c" * 32)), now=clock.now)
    guard = ChatWriteGuard(
        ChatWriteProfile.FULL,
        KillSwitchGuard(kill_switch),
        writer,
        dialog_callback_urls=[dialogs_url],
    )
    client = MattermostClient(mattermost.base_url, mattermost.bot_token, guard)
    service = ServiceSnapshot(
        id=service_id,
        key="checkout",
        display_name="Checkout",
        shadow_channel_ref=mattermost.channel_id,
        budget=BudgetLimits(wall_clock_s=600, max_tokens=100_000, max_tool_calls=40, max_rounds=4),
    )
    delivery = MattermostChatDelivery(
        client,
        StaticServiceCatalog([service]),
        bot_user_id=mattermost.bot_id,
        actions_url=actions_url,
        signer=HmacOpenerSigner(b"k" * 32),
        clock=clock,
    )
    channel = ChannelRef(
        id=mattermost.channel_id, service_id=service_id, investigation_id=investigation_id
    )
    try:
        receipt = await delivery.post(channel, sample_message(investigation_id=investigation_id))
        await delivery.update(
            receipt,
            sample_message(investigation_id=investigation_id, limitations=("amended",)),
        )
        reply = await delivery.reply(receipt, "Smoke: auto-resolved")
        await delivery.send_direct(
            UserRef(id=mattermost.admin_id, service_id=service_id), "Smoke: please grade"
        )

        posted = _api(
            mattermost.base_url, mattermost.admin_token, "GET", f"/posts/{receipt.post_id}"
        )
        assert "[SHADOW]" in posted["message"]
        assert "amended" in posted["message"]
        assert posted["user_id"] == mattermost.bot_id
        thread = _api(mattermost.base_url, mattermost.admin_token, "GET", f"/posts/{reply.post_id}")
        assert thread["root_id"] == receipt.post_id

        # Press "Correct" as the admin: Mattermost calls the integration with a trigger_id.
        actions = posted["props"]["attachments"][0]["actions"]
        correct = next(a for a in actions if a["name"] == "Correct")
        _api(
            mattermost.base_url,
            mattermost.admin_token,
            "POST",
            f"/posts/{receipt.post_id}/actions/{correct['id']}",
            {},
        )
        for _ in range(50):
            if triggers:
                break
            await asyncio.sleep(0.1)
        assert triggers, "Mattermost did not call the action integration"
        callback = triggers[0]
        assert callback["context"]["action"] == "GRADE_CORRECT"
        assert set(callback["context"]) == {"investigationId", "action", "exp", "sig"}

        target = ChatTarget(
            service_id=service_id,
            shadow_channel=mattermost.channel_id,
            bot_user_id=mattermost.bot_id,
            investigation_id=investigation_id,
        )
        await client.open_dialog(
            target,
            {
                "trigger_id": callback["trigger_id"],
                "url": dialogs_url,
                "dialog": {
                    "callback_id": "grade",
                    "title": "Grade RCA",
                    "elements": [
                        {
                            "display_name": "Actual root cause",
                            "name": "cause",
                            "type": "textarea",
                            "optional": True,
                        }
                    ],
                    "state": "smoke",
                },
            },
        )
        user = await client.get_user(target, mattermost.admin_id)
        assert user["username"] == _ADMIN
        calls = [e for e in writer.audit_events if e.action is AuditAction.EXTERNAL_CALL]
        assert len(calls) == 7  # post, patch, reply, direct, DM post, dialog, user lookup
        assert all(mattermost.bot_token not in json.dumps(e.model_dump(mode="json")) for e in calls)
    finally:
        await client.aclose()
