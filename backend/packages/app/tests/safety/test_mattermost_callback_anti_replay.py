"""T101: user-bound, single-use Mattermost callbacks (FR-039, US7-5, plan P18).

`roottrail-api` answers the buttons itself, with no worker: pytest-httpserver plays Mattermost and
nothing else runs. An opener press resolves the clicking user (`GET /api/v4/users/{id}`) and sends
the ephemeral **Confirm** (`POST /api/v4/posts/ephemeral`) through `MattermostCallbackClient`
(`CALLBACK_ONLY` guard); only then a nonce exists. Pressing Confirm records the acknowledgement.

Rejections: Confirm replay → 409 `NONCE_REUSED`; another `user_id` → 401 `USER_MISMATCH`; a
tampered signature → 401 `SIGNATURE_INVALID`; an expired context → 401 `SIGNATURE_EXPIRED`. Each
records nothing and writes exactly one `CALLBACK_REJECTED` audit event. Any other Mattermost call
through the callback client (e.g. `POST /api/v4/posts`) is refused before it reaches the stub and
audited as `EXTERNAL_CALL_BLOCKED`; a Mattermost error on the lookup records nothing and issues no
nonce.

Security review fixes (H1, L2, M3): every opener outcome (no session, no access, Mattermost
down, not a delivered post) gets one uniform answer; a `user_id` that is not a Mattermost id is
rejected before any lookup; opener presses are rate-limited per investigation and user;
`CALLBACK_REJECTED` floods are de-duplicated per caller network and capped per minute; the
callback endpoint rate-limits each caller address (429); the Mattermost user is matched by
`auth_data` only when signed in through the configured `auth_service`.

T140/T140a: a grade button opens the grade dialog (`POST /api/v4/actions/dialogs/open` with the
callback's `trigger_id`, a signed user-bound `state` with a nonce); its submission to
`POST /api/v1/integrations/mattermost/dialogs` records a redacted `MATTERMOST` grade with a
`ROOTTRAIL_ACTION` acknowledgement; forged, replayed and expired states and another user are
rejected like the buttons; field errors (postmortem text over 3,000 characters) come back in the
dialog response and record nothing. Useful/Not useful through Confirm records a usefulness-only
grade row. An accepted click of the resolver stores their Mattermost id (revision 0011).
"""

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any, Final, Protocol

import httpx
import psycopg.rows
import pytest
from pydantic import SecretStr
from pytest_httpserver import HTTPServer
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker
from werkzeug import Request as WerkzeugRequest
from werkzeug import Response as WerkzeugResponse

from roottrail_app.api.grading import build_grading
from roottrail_app.api.mattermost import CallbackGate
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config import Settings
from roottrail_app.config.db_settings import DbSettings
from roottrail_app.config.mattermost_settings import MattermostSettings
from roottrail_app.config.redaction_settings import RedactionSettings
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.group_service_access_policy import GroupServiceAccessPolicy
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import (
    PLAIN_COOKIES,
    Identity,
    PostgresSessionStore,
    SessionLifetimes,
)
from roottrail_app.testing.grading import CANARY, EMAIL
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_app.wiring.callback_wiring import CallbackRuntime, build_callback_runtime
from roottrail_delivery.mattermost.callback_handler import (
    MSG_GRADE_OPENER,
    MSG_OPENER,
    MSG_SLOW_DOWN,
)
from roottrail_delivery.mattermost.callback_signer import (
    CallbackSigner,
    dialog_state,
    new_nonce,
)
from roottrail_delivery.spi import InteractiveAction, Permanent
from roottrail_domain.clock import SystemClock
from roottrail_investigation.catalog import ServiceCatalogService
from roottrail_safety.budget import BudgetSettings
from roottrail_safety.killswitch import KillSwitchGuard, KillSwitchState
from roottrail_safety.policy import ChatTarget
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import AuditEventStore

pytestmark = pytest.mark.integration

CALLBACK_KEY: Final = b"c" * 32
BOT_USER: Final = "botuser0000000000000000000"
ACTIONS: Final = "/api/v1/integrations/mattermost/actions"
DIALOGS: Final = "/api/v1/integrations/mattermost/dialogs"
POST_ID: Final = "post0000000000000000000000"
"""The id of the RCA post the opener buttons are on (seeded as a delivered attempt)."""
TEAM: Final = "team-a"
LIFETIMES: Final = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)
SECURITY: Final = SecuritySettings(
    roles=RoleGroupSettings(viewer=(TEAM, "team-b"), operator=("ops",), auditor=("security",)),
    platform_operator_group="platform",
)


# --- seeding ---------------------------------------------------------------------------------


def rows(postgres: RoottrailPostgres, sql: str, *params: object) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)  # pyright: ignore[reportArgumentType]
        return list(cur.fetchall())


@dataclass(frozen=True)
class Seeded:
    service_id: uuid.UUID
    investigation_id: uuid.UUID
    channel: str


def seed_investigation(postgres: RoottrailPostgres, owning_group: str = TEAM) -> Seeded:
    """A service owned by `owning_group` with one COMPLETED investigation and its alert."""
    service_id, investigation_id = uuid.uuid4(), uuid.uuid4()
    channel = uuid.uuid4().hex[:26]
    now = datetime.now(UTC)
    with postgres.connect() as conn:
        conn.execute(
            "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
            "budget_max_tokens, budget_max_tool_calls, owning_groups, enabled) "
            "VALUES (%s, %s, %s, %s, 40000, 10, %s, true)",
            (service_id, f"cb-{uuid.uuid4().hex[:10]}", "Callback test", channel, [owning_group]),
        )
        conn.execute(
            "INSERT INTO roottrail.investigation (id, service_id, status, outcome, severity_rank, "
            "group_opened_at, first_alert_at, queued_at, started_at, completed_at) "
            "VALUES (%s, %s, 'COMPLETED', 'RCA', 1, %s, %s, %s, %s, %s)",
            (investigation_id, service_id, now, now, now, now, now),
        )
        conn.execute(
            "INSERT INTO roottrail.alert (id, alert_key, source_type, source_instance, "
            "investigation_id, service_id, name, severity, severity_rank, status, starts_at, "
            "first_received_at, last_seen_at, membership, intake_disposition) VALUES (%s, %s, "
            "'ALERTMANAGER', 'am', %s, %s, 'HighErrorRate', 'CRITICAL', 1, 'FIRING', %s, %s, %s, "
            "'PRIMARY', 'INVESTIGATED')",
            (uuid.uuid4(), uuid.uuid4().hex * 2, investigation_id, service_id, now, now, now),
        )
        conn.execute(
            "INSERT INTO roottrail.rca_report (investigation_id, version, outcome, summary, "
            "rendered_markdown, rendered_json, sources_checked, manual_next_steps, created_at) "
            "VALUES (%s, 1, 'RCA', '{}', '# RCA', '{}', '[]', '[]', now())",
            (investigation_id,),
        )
        conn.execute(
            "INSERT INTO roottrail.delivery_attempt (id, investigation_id, rca_version, "
            "channel_type, channel_ref, posting_mode_at_delivery, attempt_no, status, "
            "external_post_id, delivered_at) VALUES (%s, %s, 1, 'MATTERMOST', %s, 'SHADOW', 1, "
            "'DELIVERED', %s, now())",
            (uuid.uuid4(), investigation_id, channel, POST_ID),
        )
    return Seeded(service_id, investigation_id, channel)


def new_user() -> tuple[str, str]:
    """A Mattermost user id (26 lowercase alphanumerics) and a unique username."""
    return uuid.uuid4().hex[:26], f"user-{uuid.uuid4().hex[:8]}"


# --- Mattermost stub -------------------------------------------------------------------------


@dataclass
class MattermostStub:
    server: HTTPServer
    ephemeral: list[dict[str, Any]]
    dialogs: list[dict[str, Any]]

    def serve_user(
        self, user_id: str, username: str, *, status: int = 200, auth_service: str = "openid"
    ) -> None:
        """A Mattermost user signed in through `auth_service`, whose `auth_data` (the IdP's
        subject) is `username`, the subject of their RootTrail session."""
        if status != 200:
            self.server.expect_request(f"/api/v4/users/{user_id}", method="GET").respond_with_json(
                {"message": "boom"}, status=status
            )
            return
        self.server.expect_request(f"/api/v4/users/{user_id}", method="GET").respond_with_json(
            {
                "id": user_id,
                "username": username,
                "email": f"{username}@example.org",
                "auth_service": auth_service,
                "auth_data": username,
            }
        )

    def requests_to(self, path: str) -> int:
        return sum(1 for request, _ in self.server.log if request.path == path)


@pytest.fixture
def mattermost(httpserver: HTTPServer) -> MattermostStub:
    stub = MattermostStub(httpserver, [], [])

    def ephemeral(request: WerkzeugRequest) -> WerkzeugResponse:
        stub.ephemeral.append(json.loads(request.get_data()))
        return WerkzeugResponse(json.dumps({"id": "post"}), content_type="application/json")

    def dialog(request: WerkzeugRequest) -> WerkzeugResponse:
        stub.dialogs.append(json.loads(request.get_data()))
        return WerkzeugResponse("{}", content_type="application/json")

    httpserver.expect_request("/api/v4/posts/ephemeral", method="POST").respond_with_handler(
        ephemeral
    )
    httpserver.expect_request("/api/v4/actions/dialogs/open", method="POST").respond_with_handler(
        dialog
    )
    return stub


# --- the API ---------------------------------------------------------------------------------


@dataclass
class CallbackApi:
    client: httpx.AsyncClient
    runtime: CallbackRuntime
    sessions: PostgresSessionStore

    async def sign_in(self, username: str, *groups: str) -> None:
        """A live RootTrail session whose SSO subject is the Mattermost username."""
        await self.sessions.create_session(
            Identity(subject=username, display_name=username, groups=groups), None
        )

    async def press(
        self,
        user_id: str,
        channel: str,
        context: dict[str, Any],
        *,
        post_id: str = POST_ID,
        forwarded_for: str | None = None,
    ) -> httpx.Response:
        body = {
            "user_id": user_id,
            "user_name": "ignored",
            "channel_id": channel,
            "post_id": post_id,
            "trigger_id": "trigger",
            "context": context,
        }
        headers = {"X-Forwarded-For": forwarded_for} if forwarded_for else None
        return await self.client.post(ACTIONS, json=body, headers=headers)

    async def submit(
        self, user_id: str, channel: str, state: str, submission: dict[str, Any]
    ) -> httpx.Response:
        body = {
            "type": "dialog_submission",
            "callback_id": "roottrail-grade",
            "state": state,
            "user_id": user_id,
            "channel_id": channel,
            "team_id": "team",
            "submission": submission,
            "cancelled": False,
        }
        return await self.client.post(DIALOGS, json=body)


@pytest.fixture
def settings(
    postgres: RoottrailPostgres,
    httpserver: HTTPServer,
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> Settings:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "test")
    (tmp_path / "redaction-hmac").write_bytes(b"r" * 32)
    (tmp_path / "callback-hmac").write_bytes(CALLBACK_KEY)
    (tmp_path / "mattermost-token").write_text("mm-test-token-0123456789", encoding="utf-8")
    return Settings(  # pyright: ignore[reportCallIssue] - the profile comes from the environment
        db=DbSettings(url=SecretStr(postgres.url(DbRole.APP))),
        redaction=RedactionSettings(hmac_key_file=tmp_path / "redaction-hmac"),
        security=SECURITY,
        mattermost=MattermostSettings(
            base_url=httpserver.url_for("/").rstrip("/"),
            bot_user_id=BOT_USER,
            actions_url="http://roottrail.test" + ACTIONS,
            token_file=tmp_path / "mattermost-token",
            callback_hmac_key_file=tmp_path / "callback-hmac",
            callback_hmac_previous_key_file=tmp_path / "absent",
        ),
    )


class ApiFactory(Protocol):
    def __call__(self, *, with_grades: bool) -> AbstractAsyncContextManager["CallbackApi"]: ...


@pytest.fixture
async def api(api_factory: ApiFactory) -> AsyncIterator[CallbackApi]:
    """The callback API with grading wired (Useful/Not useful and the grade dialog, T140)."""
    async with api_factory(with_grades=True) as api:
        yield api


@pytest.fixture
def api_factory(
    app_engine: AsyncEngine, settings: Settings, mattermost: MattermostStub
) -> ApiFactory:
    del mattermost  # the stub must be registered before the first press

    @asynccontextmanager
    async def make(*, with_grades: bool) -> AsyncIterator[CallbackApi]:
        async with _callback_api(app_engine, settings, with_grades=with_grades) as api:
            yield api

    return make


@asynccontextmanager
async def _callback_api(
    app_engine: AsyncEngine, settings: Settings, *, with_grades: bool
) -> AsyncIterator[CallbackApi]:
    redactor = PipelineRedactor(
        HmacPseudonymiser(settings.redaction.load_hmac_key().get_secret_value())
    )
    sessions = async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False)
    clock = SystemClock()
    catalog = ServiceCatalogService(
        sessions, AuditEventStore(redactor), clock, budget=BudgetSettings(), connections={}
    )
    role_mapper = RoleMapper.from_settings(SECURITY)
    policy = GroupServiceAccessPolicy(app_engine, platform_operator_group="platform")
    kill_state = KillSwitchState(clock, monotonic=lambda: 0.0)
    kill_state.apply_snapshot({})  # confirmed, nothing active (never stale: frozen monotonic)
    runtime = build_callback_runtime(
        settings,
        app_engine,
        redactor,
        services=catalog,
        access=policy,
        role_mapper=role_mapper,
        clock=clock,
        kill_switch=KillSwitchGuard(kill_state),
        grades=build_grading(app_engine, redactor, policy).service if with_grades else None,
    )
    session_store = PostgresSessionStore(app_engine, LIFETIMES)
    resources = ApiResources(
        security=SecurityServices(
            session_store=session_store,
            lifetimes=LIFETIMES,
            role_mapper=role_mapper,
            access_policy=policy,
            service_keys=PostgresServiceKeyLookup(app_engine),
            oidc=None,
            cookies=PLAIN_COOKIES,
        ),
        health=HealthRegistry(),
        service_catalog=catalog,
        callbacks=runtime,
        callback_gate=CallbackGate.create(
            requests_per_second=5, burst=20, trusted_proxy_hops=0, trusted_proxy_cidrs=()
        ),
    )
    app = create_app(resources)
    try:
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://roottrail.test"
        ) as client:
            yield CallbackApi(client, runtime, session_store)
    finally:
        await runtime.aclose()


# --- helpers ---------------------------------------------------------------------------------


def opener(investigation_id: uuid.UUID, action: str = "ACKNOWLEDGE") -> dict[str, Any]:
    exp = int((datetime.now(UTC) + timedelta(days=30)).timestamp())
    sig = CallbackSigner(CALLBACK_KEY).sign(investigation_id, InteractiveAction(action), exp)
    return {"investigationId": str(investigation_id), "action": action, "exp": exp, "sig": sig}


def confirm_context(stub: MattermostStub) -> dict[str, Any]:
    """The Confirm button's context from the last ephemeral post."""
    post = stub.ephemeral[-1]["post"]
    button = post["props"]["attachments"][0]["actions"][0]
    assert button["name"] == "Confirm"
    context: dict[str, Any] = button["integration"]["context"]
    return context


def rejections(postgres: RoottrailPostgres, actor: str) -> list[str]:
    found = rows(
        postgres,
        "SELECT after FROM roottrail.audit_event WHERE action = 'CALLBACK_REJECTED' "
        "AND actor = %s ORDER BY occurred_at",
        actor,
    )
    return [str(r["after"]["reason"]) for r in found]


def human_action(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> dict[str, Any]:
    return rows(
        postgres,
        "SELECT human_action_at, human_action_source, human_action_by, resolver, "
        "resolver_chat_user_id, acknowledged_at, ack_source, acknowledged_by "
        "FROM roottrail.investigation WHERE id = %s",
        investigation_id,
    )[0]


def nonces(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> list[dict[str, Any]]:
    return rows(
        postgres,
        "SELECT nonce, action, mattermost_user_id, used_at, used_by "
        "FROM roottrail.callback_nonce WHERE investigation_id = %s",
        investigation_id,
    )


def worker_calls(postgres: RoottrailPostgres) -> int:
    return int(rows(postgres, "SELECT count(*) AS n FROM roottrail.worker_call")[0]["n"])


# --- tests -----------------------------------------------------------------------------------


async def test_acknowledge_is_confirmed_by_the_api_alone_and_a_replay_is_409(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    seeded = seed_investigation(postgres)
    user_id, username = new_user()
    await api.sign_in(username, TEAM)
    mattermost.serve_user(user_id, username)
    calls_before = worker_calls(postgres)

    opened = await api.press(user_id, seeded.channel, opener(seeded.investigation_id))

    assert opened.status_code == 200, opened.text
    assert opened.json()["ephemeral_text"] == MSG_OPENER
    assert len(mattermost.ephemeral) == 1
    sent = mattermost.ephemeral[0]
    assert sent["user_id"] == user_id
    assert sent["post"]["channel_id"] == seeded.channel
    issued = nonces(postgres, seeded.investigation_id)
    assert len(issued) == 1
    assert issued[0]["mattermost_user_id"] == user_id
    assert issued[0]["used_at"] is None
    assert human_action(postgres, seeded.investigation_id)["human_action_at"] is None

    context = confirm_context(mattermost)
    assert context["mattermostUserId"] == user_id
    assert context["nonce"] == issued[0]["nonce"]
    confirmed = await api.press(user_id, seeded.channel, context)

    assert confirmed.status_code == 200, confirmed.text
    assert "ephemeral_text" in confirmed.json()
    recorded = human_action(postgres, seeded.investigation_id)
    assert recorded["human_action_source"] == "MATTERMOST_ACKNOWLEDGE"
    assert recorded["human_action_by"] == username
    assert recorded["resolver"] == username
    assert recorded["resolver_chat_user_id"] == user_id  # grade reminder DM (revision 0011)
    assert recorded["ack_source"] == "MATTERMOST_ACKNOWLEDGE"
    alert = rows(
        postgres,
        "SELECT ack_source, acknowledged_by FROM roottrail.alert WHERE investigation_id = %s",
        seeded.investigation_id,
    )[0]
    assert alert == {"ack_source": "MATTERMOST_ACKNOWLEDGE", "acknowledged_by": username}
    used = nonces(postgres, seeded.investigation_id)[0]
    assert used["used_at"] is not None
    assert used["used_by"] == user_id

    # Made by roottrail-api itself: audited Mattermost calls, no worker call.
    assert worker_calls(postgres) == calls_before
    external = rows(
        postgres,
        "SELECT after->>'operation' AS operation, classification, approved "
        "FROM roottrail.audit_event WHERE action = 'EXTERNAL_CALL' AND investigation_id = %s "
        "ORDER BY occurred_at",
        seeded.investigation_id,
    )
    operations = [(e["operation"], e["classification"], e["approved"]) for e in external]
    assert ("GET /api/v4/users/{id}", "READ", None) in operations
    assert ("POST /api/v4/posts/ephemeral", "WRITE", True) in operations

    # Replay of the same Confirm request.
    replay = await api.press(user_id, seeded.channel, context)

    assert replay.status_code == 409
    assert rejections(postgres, user_id) == ["NONCE_REUSED"]
    assert human_action(postgres, seeded.investigation_id) == recorded


async def test_confirm_from_another_user_is_401_and_records_nothing(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    seeded = seed_investigation(postgres)
    user_id, username = new_user()
    other_id, other_name = new_user()
    await api.sign_in(username, TEAM)
    await api.sign_in(other_name, TEAM)
    mattermost.serve_user(user_id, username)
    mattermost.serve_user(other_id, other_name)
    assert (
        await api.press(user_id, seeded.channel, opener(seeded.investigation_id))
    ).status_code == 200

    stolen = await api.press(other_id, seeded.channel, confirm_context(mattermost))

    assert stolen.status_code == 401
    assert rejections(postgres, other_id) == ["USER_MISMATCH"]
    assert human_action(postgres, seeded.investigation_id)["human_action_at"] is None
    assert nonces(postgres, seeded.investigation_id)[0]["used_at"] is None


async def test_tampered_signature_is_401_before_any_mattermost_call(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    seeded = seed_investigation(postgres)
    user_id, username = new_user()
    await api.sign_in(username, TEAM)
    mattermost.serve_user(user_id, username)
    context = opener(seeded.investigation_id)
    context["sig"] = ("A" if context["sig"][0] != "A" else "B") + context["sig"][1:]

    response = await api.press(user_id, seeded.channel, context)

    assert response.status_code == 401
    assert rejections(postgres, user_id) == ["SIGNATURE_INVALID"]
    assert mattermost.requests_to(f"/api/v4/users/{user_id}") == 0
    assert mattermost.ephemeral == []
    assert nonces(postgres, seeded.investigation_id) == []

    # A Confirm with a tampered signature is rejected the same way.
    await api.press(user_id, seeded.channel, opener(seeded.investigation_id))
    forged = {**confirm_context(mattermost), "action": "NOT_USEFUL"}
    response = await api.press(user_id, seeded.channel, forged)

    assert response.status_code == 401
    # Same caller network and reason within the minute: not audited twice (security review H1a).
    assert rejections(postgres, user_id) == ["SIGNATURE_INVALID"]
    assert human_action(postgres, seeded.investigation_id)["human_action_at"] is None


async def test_expired_confirm_is_401(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    del mattermost
    seeded = seed_investigation(postgres)
    user_id, _ = new_user()
    nonce = new_nonce()
    issued_at = datetime.now(UTC) - timedelta(minutes=11)
    expired = CallbackSigner(CALLBACK_KEY).issue(
        seeded.investigation_id, "ACKNOWLEDGE", user_id, nonce, issued_at
    )
    with postgres.connect() as conn:
        conn.execute(
            "INSERT INTO roottrail.callback_nonce (nonce, investigation_id, action, "
            "mattermost_user_id, expires_at) VALUES (%s, %s, 'ACKNOWLEDGE', %s, %s)",
            (nonce, seeded.investigation_id, user_id, expired.expires_at),
        )

    response = await api.press(user_id, seeded.channel, expired.as_payload())

    assert response.status_code == 401
    assert rejections(postgres, user_id) == ["SIGNATURE_EXPIRED"]
    assert human_action(postgres, seeded.investigation_id)["human_action_at"] is None
    assert nonces(postgres, seeded.investigation_id)[0]["used_at"] is None


async def test_expired_opener_is_401(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    seeded = seed_investigation(postgres)
    user_id, _ = new_user()
    exp = int((datetime.now(UTC) - timedelta(seconds=1)).timestamp())
    sig = CallbackSigner(CALLBACK_KEY).sign(
        seeded.investigation_id, InteractiveAction.ACKNOWLEDGE, exp
    )
    context = {
        "investigationId": str(seeded.investigation_id),
        "action": "ACKNOWLEDGE",
        "exp": exp,
        "sig": sig,
    }

    response = await api.press(user_id, seeded.channel, context)

    assert response.status_code == 401
    assert rejections(postgres, user_id) == ["SIGNATURE_EXPIRED"]
    assert mattermost.ephemeral == []
    assert nonces(postgres, seeded.investigation_id) == []


async def test_mattermost_error_on_lookup_records_nothing_and_issues_no_nonce(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    seeded = seed_investigation(postgres)
    user_id, username = new_user()
    await api.sign_in(username, TEAM)
    mattermost.serve_user(user_id, username, status=500)

    response = await api.press(user_id, seeded.channel, opener(seeded.investigation_id))

    assert response.status_code == 200
    assert response.json()["ephemeral_text"] == MSG_OPENER
    assert mattermost.ephemeral == []
    assert nonces(postgres, seeded.investigation_id) == []
    assert rejections(postgres, user_id) == []
    assert human_action(postgres, seeded.investigation_id)["human_action_at"] is None


async def test_user_outside_the_owning_groups_gets_no_confirm(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    seeded = seed_investigation(postgres, owning_group=TEAM)
    user_id, username = new_user()
    await api.sign_in(username, "team-b")
    mattermost.serve_user(user_id, username)

    response = await api.press(user_id, seeded.channel, opener(seeded.investigation_id))

    assert response.status_code == 200
    assert response.json()["ephemeral_text"] == MSG_OPENER  # uniform (security review L2)
    assert mattermost.ephemeral == []
    assert nonces(postgres, seeded.investigation_id) == []


async def test_user_without_a_roottrail_session_gets_the_uniform_answer(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    """Decision 2026-12-11: identity comes from an unexpired ACTIVE RootTrail session."""
    seeded = seed_investigation(postgres, owning_group=TEAM)
    user_id, username = new_user()  # never signed in to RootTrail
    mattermost.serve_user(user_id, username)

    response = await api.press(user_id, seeded.channel, opener(seeded.investigation_id))

    assert response.status_code == 200
    assert response.json()["ephemeral_text"] == MSG_OPENER
    assert "sign in to RootTrail" in MSG_OPENER  # the hint is part of the uniform answer
    assert mattermost.ephemeral == []
    assert nonces(postgres, seeded.investigation_id) == []
    assert human_action(postgres, seeded.investigation_id)["human_action_at"] is None


async def test_callback_client_refuses_any_other_mattermost_endpoint(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    seeded = seed_investigation(postgres)
    target = ChatTarget(
        service_id=seeded.service_id,
        shadow_channel=seeded.channel,
        bot_user_id=BOT_USER,
        investigation_id=seeded.investigation_id,
    )

    with pytest.raises(Permanent):
        await api.runtime.client.create_post(
            target, {"channel_id": seeded.channel, "message": "not allowed from the API"}
        )

    assert mattermost.requests_to("/api/v4/posts") == 0
    blocked = rows(
        postgres,
        "SELECT after->>'operation' AS operation, classification FROM roottrail.audit_event "
        "WHERE action = 'EXTERNAL_CALL_BLOCKED' AND investigation_id = %s",
        seeded.investigation_id,
    )
    assert blocked == [{"operation": "POST /api/v4/posts", "classification": "BLOCKED"}]


@pytest.mark.parametrize("action", ["GRADE_CORRECT", "USEFUL"])
async def test_without_grading_wired_grade_buttons_point_to_the_web_ui(
    api_factory: ApiFactory, mattermost: MattermostStub, postgres: RoottrailPostgres, action: str
) -> None:
    """An API without a `GradeRecorder` issues no dialog and no usefulness Confirm."""
    seeded = seed_investigation(postgres)
    user_id, _ = new_user()

    async with api_factory(with_grades=False) as api:
        response = await api.press(user_id, seeded.channel, opener(seeded.investigation_id, action))

    assert response.status_code == 200
    assert "web UI" in response.json()["ephemeral_text"]
    assert mattermost.requests_to(f"/api/v4/users/{user_id}") == 0
    assert nonces(postgres, seeded.investigation_id) == []


async def test_malformed_body_is_401_signature_invalid(
    api: CallbackApi, postgres: RoottrailPostgres
) -> None:
    response = await api.client.post(ACTIONS, content=b"not json")

    assert response.status_code == 401
    assert rejections(postgres, "unknown")[-1:] == ["SIGNATURE_INVALID"]


# --- security review H1, L2, M3 ----------------------------------------------------------------


async def test_opener_answers_are_uniform_whatever_the_outcome(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    """L2: allowed, no access, no session and a not-delivered post all answer the same."""
    seeded = seed_investigation(postgres)
    allowed, allowed_name = new_user()
    outsider, outsider_name = new_user()
    stranger, stranger_name = new_user()
    await api.sign_in(allowed_name, TEAM)
    await api.sign_in(outsider_name, "team-b")
    for user_id, name in ((allowed, allowed_name), (outsider, outsider_name)):
        mattermost.serve_user(user_id, name)
    mattermost.serve_user(stranger, stranger_name)
    context = opener(seeded.investigation_id)

    answers = [
        await api.press(allowed, seeded.channel, context),
        await api.press(outsider, seeded.channel, context),
        await api.press(stranger, seeded.channel, context),
        await api.press(allowed, seeded.channel, context, post_id="otherpost00000000000000000"),
        await api.press(allowed, "otherchannel00000000000000", context),
    ]

    assert {(a.status_code, a.json()["ephemeral_text"]) for a in answers} == {(200, MSG_OPENER)}
    assert len(mattermost.ephemeral) == 1, "only the allowed press from the delivered post"


async def test_local_account_cannot_claim_an_sso_subject(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    """M3: `auth_data` counts only for the configured `auth_service`; no username fallback."""
    seeded = seed_investigation(postgres)
    user_id, username = new_user()
    await api.sign_in(username, TEAM)
    mattermost.serve_user(user_id, username, auth_service="")  # a local Mattermost account

    response = await api.press(user_id, seeded.channel, opener(seeded.investigation_id))

    assert response.json()["ephemeral_text"] == MSG_OPENER
    assert mattermost.ephemeral == []
    assert nonces(postgres, seeded.investigation_id) == []


async def test_malformed_user_id_is_rejected_before_any_lookup(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    """H1c: a `user_id` that is not a Mattermost id is never looked up."""
    seeded = seed_investigation(postgres)
    bad = "../../users/me"

    response = await api.press(bad, seeded.channel, opener(seeded.investigation_id))

    assert response.status_code == 401
    assert len(mattermost.server.log) == 0
    assert nonces(postgres, seeded.investigation_id) == []


async def test_opener_presses_are_rate_limited_per_investigation_and_user(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    """H1d: 3 presses at once, then the user must wait; nothing more is looked up."""
    seeded = seed_investigation(postgres)
    user_id, username = new_user()
    await api.sign_in(username, TEAM)
    mattermost.serve_user(user_id, username)
    context = opener(seeded.investigation_id)

    answers = [(await api.press(user_id, seeded.channel, context)).json() for _ in range(6)]

    assert [a["ephemeral_text"] for a in answers] == [MSG_OPENER] * 3 + [MSG_SLOW_DOWN] * 3
    assert mattermost.requests_to(f"/api/v4/users/{user_id}") == 3


async def test_unauthenticated_flood_is_bounded_in_the_audit_log(
    api: CallbackApi, postgres: RoottrailPostgres
) -> None:
    """H1a/H1b: forged presses from one network write one audit event; past the per-address
    burst the caller gets 429 without any audit."""

    def count() -> int:
        return int(
            rows(
                postgres,
                "SELECT count(*) AS n FROM roottrail.audit_event "
                "WHERE action = 'CALLBACK_REJECTED'",
            )[0]["n"]
        )

    before = count()
    statuses = [
        (await api.client.post(ACTIONS, json={"context": {}})).status_code for _ in range(40)
    ]

    assert statuses[:20] == [401] * 20  # the default burst of 20 per address
    assert set(statuses[20:]) == {429}
    assert count() - before == 1  # de-duplicated per caller network and reason


# --- T140/T140a: grade dialog and usefulness ---------------------------------------------------


def grades_of(postgres: RoottrailPostgres, investigation_id: uuid.UUID) -> list[dict[str, Any]]:
    return rows(
        postgres,
        "SELECT verdict, actual_root_cause, actual_category, usefulness, grader, channel, "
        "postmortem_url, postmortem_text FROM roottrail.grade WHERE investigation_id = %s "
        "ORDER BY created_at",
        investigation_id,
    )


async def open_dialog(
    api: CallbackApi,
    mattermost: MattermostStub,
    seeded: Seeded,
    user_id: str,
    action: str = "GRADE_WRONG",
) -> dict[str, Any]:
    response = await api.press(user_id, seeded.channel, opener(seeded.investigation_id, action))
    assert response.status_code == 200, response.text
    assert response.json()["ephemeral_text"] == MSG_GRADE_OPENER
    assert mattermost.dialogs, "the grade dialog was opened"
    return mattermost.dialogs[-1]


async def test_grade_button_opens_the_dialog_and_its_submission_records_a_redacted_grade(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    seeded = seed_investigation(postgres)
    user_id, username = new_user()
    await api.sign_in(username, TEAM)
    mattermost.serve_user(user_id, username)

    opened = await open_dialog(api, mattermost, seeded, user_id)

    assert opened["trigger_id"] == "trigger"
    assert opened["url"] == "http://roottrail.test" + DIALOGS
    dialog = opened["dialog"]
    elements = {e["name"]: e for e in dialog["elements"]}
    assert elements["verdict"]["default"] == "WRONG"
    assert elements["postmortem_url"]["subtype"] == "url"
    assert elements["postmortem_text"]["max_length"] == 3_000
    issued = nonces(postgres, seeded.investigation_id)
    assert [(n["action"], n["mattermost_user_id"], n["used_at"]) for n in issued] == [
        ("DIALOG", user_id, None)
    ]
    state: str = dialog["state"]
    assert issued[0]["nonce"] in state

    cause = f"Rotated key {CANARY} broke auth; ask {EMAIL}"
    submitted = await api.submit(
        user_id,
        seeded.channel,
        state,
        {
            "verdict": "WRONG",
            "actual_root_cause": cause,
            "actual_category": "CONFIG",
            "usefulness": "NOT_USEFUL",
            "postmortem_url": f"https://wiki.example/pm?by={EMAIL}",
            "postmortem_text": f"Postmortem: {CANARY}",
        },
    )

    assert submitted.status_code == 200, submitted.text
    assert submitted.content in (b"", b"{}")
    [stored] = grades_of(postgres, seeded.investigation_id)
    assert stored["verdict"] == "WRONG"
    assert stored["actual_category"] == "CONFIG"
    assert stored["usefulness"] == "NOT_USEFUL"
    assert stored["grader"] == username
    assert stored["channel"] == "MATTERMOST"
    for value in (stored["actual_root_cause"], stored["postmortem_url"], stored["postmortem_text"]):
        assert value
        assert CANARY not in value
        assert EMAIL not in value
    recorded = human_action(postgres, seeded.investigation_id)
    assert recorded["human_action_source"] == "ROOTTRAIL_ACTION"
    assert recorded["resolver"] == username
    assert recorded["resolver_chat_user_id"] == user_id
    assert nonces(postgres, seeded.investigation_id)[0]["used_by"] == user_id
    # The dialog text never reaches the audit log.
    audit = rows(
        postgres,
        "SELECT before, after FROM roottrail.audit_event WHERE investigation_id = %s",
        seeded.investigation_id,
    )
    assert CANARY not in json.dumps(audit, default=str)
    external = rows(
        postgres,
        "SELECT after->>'operation' AS operation, approved FROM roottrail.audit_event "
        "WHERE action = 'EXTERNAL_CALL' AND investigation_id = %s",
        seeded.investigation_id,
    )
    assert {"operation": "POST /api/v4/actions/dialogs/open", "approved": True} in external

    replay = await api.submit(user_id, seeded.channel, state, {"verdict": "CORRECT"})

    assert replay.status_code == 409
    assert rejections(postgres, user_id) == ["NONCE_REUSED"]
    assert len(grades_of(postgres, seeded.investigation_id)) == 1


async def test_dialog_submission_from_another_user_is_401(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    seeded = seed_investigation(postgres)
    user_id, username = new_user()
    other_id, other_name = new_user()
    await api.sign_in(username, TEAM)
    await api.sign_in(other_name, TEAM)
    mattermost.serve_user(user_id, username)
    mattermost.serve_user(other_id, other_name)
    state = (await open_dialog(api, mattermost, seeded, user_id))["dialog"]["state"]

    stolen = await api.submit(other_id, seeded.channel, state, {"verdict": "CORRECT"})

    assert stolen.status_code == 401
    assert rejections(postgres, other_id) == ["USER_MISMATCH"]
    assert grades_of(postgres, seeded.investigation_id) == []
    assert nonces(postgres, seeded.investigation_id)[0]["used_at"] is None


async def test_forged_dialog_state_is_401(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    seeded = seed_investigation(postgres)
    user_id, username = new_user()
    await api.sign_in(username, TEAM)
    mattermost.serve_user(user_id, username)
    forged = dialog_state(
        CallbackSigner(b"f" * 32).issue(
            seeded.investigation_id, "DIALOG", user_id, new_nonce(), datetime.now(UTC)
        )
    )

    for state in (forged, "not-a-state"):
        response = await api.submit(user_id, seeded.channel, state, {"verdict": "CORRECT"})
        assert response.status_code == 401

    assert rejections(postgres, user_id) == ["SIGNATURE_INVALID"]
    assert grades_of(postgres, seeded.investigation_id) == []
    assert mattermost.requests_to(f"/api/v4/users/{user_id}") == 0


async def test_a_confirm_context_cannot_be_submitted_as_a_dialog(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    seeded = seed_investigation(postgres)
    user_id, username = new_user()
    await api.sign_in(username, TEAM)
    mattermost.serve_user(user_id, username)
    await api.press(user_id, seeded.channel, opener(seeded.investigation_id, "USEFUL"))
    confirm = confirm_context(mattermost)
    as_state = "|".join(
        str(confirm[k])
        for k in ("investigationId", "action", "mattermostUserId", "nonce", "exp", "sig")
    )

    response = await api.submit(user_id, seeded.channel, as_state, {"verdict": "CORRECT"})

    assert response.status_code == 401
    assert grades_of(postgres, seeded.investigation_id) == []


async def test_expired_dialog_state_is_401(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    del mattermost
    seeded = seed_investigation(postgres)
    user_id, _ = new_user()
    nonce = new_nonce()
    issued_at = datetime.now(UTC) - timedelta(minutes=11)
    expired = CallbackSigner(CALLBACK_KEY).issue(
        seeded.investigation_id, "DIALOG", user_id, nonce, issued_at
    )
    with postgres.connect() as conn:
        conn.execute(
            "INSERT INTO roottrail.callback_nonce (nonce, investigation_id, action, "
            "mattermost_user_id, expires_at) VALUES (%s, %s, 'DIALOG', %s, %s)",
            (nonce, seeded.investigation_id, user_id, expired.expires_at),
        )

    response = await api.submit(
        user_id, seeded.channel, dialog_state(expired), {"verdict": "CORRECT"}
    )

    assert response.status_code == 401
    assert rejections(postgres, user_id) == ["SIGNATURE_EXPIRED"]
    assert grades_of(postgres, seeded.investigation_id) == []
    assert nonces(postgres, seeded.investigation_id)[0]["used_at"] is None


async def test_postmortem_text_over_3000_characters_is_a_dialog_error_and_records_nothing(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    seeded = seed_investigation(postgres)
    user_id, username = new_user()
    await api.sign_in(username, TEAM)
    mattermost.serve_user(user_id, username)
    opened = await open_dialog(api, mattermost, seeded, user_id, "GRADE_CORRECT")
    state = opened["dialog"]["state"]

    too_long = await api.submit(
        user_id, seeded.channel, state, {"verdict": "CORRECT", "postmortem_text": "x" * 3_001}
    )

    assert too_long.status_code == 200
    errors = too_long.json()["errors"]
    assert set(errors) == {"postmortem_text"}
    assert "web UI" in errors["postmortem_text"]
    assert grades_of(postgres, seeded.investigation_id) == []
    assert nonces(postgres, seeded.investigation_id)[0]["used_at"] is None

    # Corrected in the still-open dialog: accepted with the same state.
    fixed = await api.submit(
        user_id, seeded.channel, state, {"verdict": "CORRECT", "postmortem_text": "x" * 3_000}
    )

    assert fixed.status_code == 200
    assert [g["verdict"] for g in grades_of(postgres, seeded.investigation_id)] == ["CORRECT"]


async def test_dialog_from_a_user_who_lost_access_is_an_error_in_the_dialog(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    seeded = seed_investigation(postgres)
    user_id, username = new_user()
    await api.sign_in(username, TEAM)
    mattermost.serve_user(user_id, username)
    state = (await open_dialog(api, mattermost, seeded, user_id))["dialog"]["state"]
    with postgres.connect() as conn:
        conn.execute(
            "UPDATE roottrail.service SET owning_groups = %s WHERE id = %s",
            (["someone-else"], seeded.service_id),
        )

    response = await api.submit(
        user_id, seeded.channel, state, {"verdict": "WRONG", "actual_root_cause": "DNS"}
    )

    assert response.status_code == 200
    assert "not allowed" in response.json()["error"]
    assert grades_of(postgres, seeded.investigation_id) == []
    assert nonces(postgres, seeded.investigation_id)[0]["used_at"] is None


@pytest.mark.parametrize("action", ["USEFUL", "NOT_USEFUL"])
async def test_usefulness_confirm_records_a_usefulness_only_grade_and_an_acknowledgement(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres, action: str
) -> None:
    seeded = seed_investigation(postgres)
    user_id, username = new_user()
    await api.sign_in(username, TEAM)
    mattermost.serve_user(user_id, username)

    opened = await api.press(user_id, seeded.channel, opener(seeded.investigation_id, action))
    assert opened.json()["ephemeral_text"] == MSG_OPENER
    confirmed = await api.press(user_id, seeded.channel, confirm_context(mattermost))

    assert confirmed.status_code == 200, confirmed.text
    assert grades_of(postgres, seeded.investigation_id) == [
        {
            "verdict": None,
            "actual_root_cause": None,
            "actual_category": None,
            "usefulness": action,
            "grader": username,
            "channel": "MATTERMOST",
            "postmortem_url": None,
            "postmortem_text": None,
        }
    ]
    recorded = human_action(postgres, seeded.investigation_id)
    assert recorded["human_action_source"] == "ROOTTRAIL_ACTION"
    assert recorded["resolver"] == username
    assert recorded["resolver_chat_user_id"] == user_id


async def test_a_later_click_by_someone_else_keeps_the_resolver_chat_user(
    api: CallbackApi, mattermost: MattermostStub, postgres: RoottrailPostgres
) -> None:
    seeded = seed_investigation(postgres)
    first_id, first_name = new_user()
    second_id, second_name = new_user()
    for user_id, name in ((first_id, first_name), (second_id, second_name)):
        await api.sign_in(name, TEAM)
        mattermost.serve_user(user_id, name)
        await api.press(user_id, seeded.channel, opener(seeded.investigation_id))
        await api.press(user_id, seeded.channel, confirm_context(mattermost))

    recorded = human_action(postgres, seeded.investigation_id)
    assert recorded["resolver"] == first_name
    assert recorded["resolver_chat_user_id"] == first_id
