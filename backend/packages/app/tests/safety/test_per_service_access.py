"""T102: per-service access control (FR-040, FR-027, US7-6; research R14).

The API runs over a migrated Postgres with `GroupServiceAccessPolicy` (T108). Two services are
onboarded by a platform operator: A owned by `team-a`, B owned by `team-b`, each with one
investigation. A `team-a` viewer or operator sees only A (B answers 404, as an unknown id would);
an `AUDITOR` reads everything, audit events included, and changes nothing; global actions need
the platform-operator group. Endpoints that later tasks add (investigation detail, trace,
evidence, grades, posting mode, imports, kill switch) are checked once their route exists and are
skipped until then, so this module keeps guarding them as they land.
"""

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Final

import httpx
import pytest
from fastapi import FastAPI
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.acknowledge import build_acknowledge
from roottrail_app.api.audit import AuditEventQuery
from roottrail_app.api.delivery import build_redelivery
from roottrail_app.api.grading import build_grading
from roottrail_app.api.investigations import build_investigation_endpoints
from roottrail_app.api_main import ApiResources, create_app
from roottrail_app.config.security_settings import RoleGroupSettings, SecuritySettings
from roottrail_app.observability.health import HealthRegistry
from roottrail_app.security.csrf import CSRF_HEADER
from roottrail_app.security.dependencies import SecurityServices
from roottrail_app.security.group_service_access_policy import GroupServiceAccessPolicy
from roottrail_app.security.role_mapper import RoleMapper
from roottrail_app.security.service_keys import PostgresServiceKeyLookup
from roottrail_app.security.sessions import PLAIN_COOKIES, Identity, SessionLifetimes
from roottrail_app.testing.postgres import RoottrailPostgres
from roottrail_app.testing.sessions import InMemorySessionStore
from roottrail_domain.clock import SystemClock
from roottrail_investigation.catalog import ServiceCatalogService
from roottrail_safety.budget import BudgetSettings
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor
from roottrail_safety.trace import AuditEventStore

pytestmark = pytest.mark.integration

LIFETIMES: Final = SessionLifetimes(
    login_timeout=timedelta(minutes=10),
    idle_timeout=timedelta(minutes=30),
    absolute_timeout=timedelta(hours=8),
)
SECURITY: Final = SecuritySettings(
    roles=RoleGroupSettings(viewer=("team-a", "team-b"), operator=("ops",), auditor=("security",)),
    platform_operator_group="platform",
)
CONNECTIONS: Final = {"prom": "prometheus", "logs": "elasticsearch"}
PLATFORM: Final = ("ops", "platform")
TEAM_A_VIEWER: Final = ("team-a",)
TEAM_A_OPERATOR: Final = ("ops", "team-a")
AUDITOR: Final = ("security",)
AUDITING_TEAM_A_OPERATOR: Final = ("security", "ops", "team-a")


@dataclass
class Api:
    app: FastAPI
    client: httpx.AsyncClient
    store: InMemorySessionStore
    csrf: dict[str, str] = field(default_factory=dict[str, str])

    async def login(self, *groups: str) -> None:
        created = await self.store.create_session(
            Identity(subject="-".join(groups), display_name="User", groups=tuple(groups)), None
        )
        self.client.cookies.set(PLAIN_COOKIES.session, created.session_id)
        self.client.cookies.set(PLAIN_COOKIES.csrf, created.csrf_token)
        self.csrf = {CSRF_HEADER: created.csrf_token}

    def has_route(self, method: str, path: str) -> bool:
        # The OpenAPI paths, not `app.routes`: FastAPI wraps included routers (`_IncludedRouter`),
        # so a scan for top-level `APIRoute`s never finds them and silently skips the tests.
        paths: dict[str, dict[str, object]] = self.app.openapi().get("paths", {})
        return method.lower() in paths.get(path, {})


@dataclass(frozen=True)
class Seeded:
    key_a: str
    key_b: str
    service_a: str
    service_b: str
    investigation_a: str
    investigation_b: str


ApiFactory = Callable[..., Awaitable[Api]]
OWNER_CHANNELS: Final = frozenset({"ownerchannel00000000000000", "incidentchannel00000000000"})
"""`roottrail.security.owner-allowed-channel-ids` of these tests (security review L8)."""


@pytest.fixture
async def make_api(app_engine: AsyncEngine) -> AsyncIterator[ApiFactory]:
    clients: list[httpx.AsyncClient] = []

    async def build(
        owner_changeable: frozenset[str] = frozenset(),
        owner_channels: frozenset[str] = OWNER_CHANNELS,
    ) -> Api:
        redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
        sessions = async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False)
        clock = SystemClock()
        store = InMemorySessionStore(LIFETIMES)
        catalog = ServiceCatalogService(
            sessions,
            AuditEventStore(redactor),
            clock,
            budget=BudgetSettings(),
            connections=CONNECTIONS,
        )
        access = GroupServiceAccessPolicy(
            app_engine, platform_operator_group=SECURITY.platform_operator_group
        )
        resources = ApiResources(
            security=SecurityServices(
                session_store=store,
                lifetimes=LIFETIMES,
                role_mapper=RoleMapper.from_settings(SECURITY),
                access_policy=access,
                service_keys=PostgresServiceKeyLookup(app_engine),
                oidc=None,
                cookies=PLAIN_COOKIES,
                owner_changeable_fields=owner_changeable,
                owner_allowed_channels=owner_channels,
            ),
            health=HealthRegistry(),
            service_catalog=catalog,
            redelivery=build_redelivery(app_engine, clock),
            acknowledgement=build_acknowledge(app_engine, catalog, clock),
            audit_events=AuditEventQuery(app_engine),
            investigation_endpoints=build_investigation_endpoints(app_engine),
            grading_endpoint=build_grading(app_engine, redactor, access, clock=clock),
        )
        app = create_app(resources)
        client = httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://roottrail.test"
        )
        clients.append(client)
        return Api(app=app, client=client, store=store)

    yield build
    for client in clients:
        await client.aclose()


@pytest.fixture
async def api(make_api: ApiFactory) -> Api:
    """The default `owner-changeable-service-fields` (decided 2026-12-11: channels only)."""
    return await make_api(frozenset(SECURITY.owner_changeable_service_fields))


def service_body(key: str, owning_groups: list[str], **changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "key": key,
        "displayName": key,
        "postingMode": "SHADOW",
        "shadowChannel": "shadowchannel0000000000000",
        "dataSources": [
            {
                "kind": "METRICS",
                "connectorType": "prometheus",
                "connectionRef": "prom",
                "scope": {"required_matchers": [{"label": "service", "op": "=", "value": key}]},
            },
            {
                "kind": "LOGS",
                "connectorType": "elasticsearch",
                "connectionRef": "logs",
                "scope": {"index_patterns": ["logs-*"]},
            },
        ],
        "routingRules": [
            {"priority": 500, "matchers": [{"label": "service", "op": "=", "value": key}]}
        ],
        "budget": {"maxTokens": 40000, "maxToolCalls": 10},
        "owningGroups": owning_groups,
        "enabled": True,
    }
    body.update(changes)
    return body


def add_investigation(postgres: RoottrailPostgres, service_id: str) -> str:
    investigation_id = str(uuid.uuid4())
    with postgres.connect() as conn:
        conn.execute(
            "INSERT INTO roottrail.investigation (id, service_id, status, severity_rank, "
            "group_opened_at, first_alert_at) VALUES (%s, %s, 'RECEIVED', 3, now(), now())",
            (investigation_id, service_id),
        )
    return investigation_id


@pytest.fixture
async def seeded(api: Api, postgres: RoottrailPostgres) -> Seeded:
    await api.login(*PLATFORM)
    ids: dict[str, str] = {}
    keys: dict[str, str] = {}
    for name, group in (("a", "team-a"), ("b", "team-b")):
        key = f"acl-{name}-{uuid.uuid4().hex[:8]}"
        created = await api.client.post(
            "/api/v1/services", json=service_body(key, [group]), headers=api.csrf
        )
        assert created.status_code == 201, created.text
        keys[name], ids[name] = key, created.json()["id"]
    return Seeded(
        key_a=keys["a"],
        key_b=keys["b"],
        service_a=ids["a"],
        service_b=ids["b"],
        investigation_a=add_investigation(postgres, ids["a"]),
        investigation_b=add_investigation(postgres, ids["b"]),
    )


async def call(api: Api, method: str, path: str, **kwargs: Any) -> httpx.Response:
    headers = {**api.csrf, **kwargs.pop("headers", {})}
    return await api.client.request(method, path, headers=headers, **kwargs)


def skip_unless_route(api: Api, method: str, template: str) -> None:
    if not api.has_route(method, template):
        pytest.skip(f"{method} {template} is not implemented yet")


# --- global actions ----------------------------------------------------------------------------


async def test_operator_outside_platform_group_cannot_create_services(api: Api) -> None:
    await api.login(*TEAM_A_OPERATOR)
    key = f"acl-x-{uuid.uuid4().hex[:8]}"
    response = await call(api, "POST", "/api/v1/services", json=service_body(key, ["team-a"]))
    assert response.status_code == 403


async def test_operator_outside_platform_group_cannot_use_the_global_kill_switch(api: Api) -> None:
    skip_unless_route(api, "PUT", "/api/v1/kill-switch/global")
    await api.login(*TEAM_A_OPERATOR)
    response = await call(
        api, "PUT", "/api/v1/kill-switch/global", json={"active": True, "reason": "test"}
    )
    assert response.status_code == 403


async def test_operator_outside_platform_group_cannot_import(api: Api) -> None:
    skip_unless_route(api, "POST", "/api/v1/admin/imports")
    await api.login(*TEAM_A_OPERATOR)
    response = await call(
        api, "POST", "/api/v1/admin/imports", files={"bundle": ("b.zip", b"PK", "application/zip")}
    )
    assert response.status_code == 403


# --- group-scoped reads --------------------------------------------------------------------------


async def test_viewer_lists_and_reads_only_their_services(api: Api, seeded: Seeded) -> None:
    await api.login(*TEAM_A_VIEWER)

    listed = await api.client.get("/api/v1/services")
    assert listed.status_code == 200
    keys = {s["key"] for s in listed.json()}
    assert seeded.key_a in keys
    assert seeded.key_b not in keys
    me = await api.client.get("/api/v1/me")
    assert seeded.key_a in me.json()["services"]
    assert seeded.key_b not in me.json()["services"]

    assert (await api.client.get(f"/api/v1/services/{seeded.key_a}")).status_code == 200
    hidden = await api.client.get(f"/api/v1/services/{seeded.key_b}")
    unknown = await api.client.get("/api/v1/services/acl-does-not-exist")
    assert hidden.status_code == unknown.status_code == 404
    assert hidden.json()["detail"] == unknown.json()["detail"]


@pytest.mark.parametrize(
    ("method", "template", "suffix"),
    [
        ("GET", "/api/v1/investigations/{id}", ""),
        ("GET", "/api/v1/investigations/{id}/trace", "/trace"),
        ("GET", "/api/v1/investigations/{id}/evidence/{label}", "/evidence/E1"),
        ("POST", "/api/v1/investigations/{id}/grades", "/grades"),
    ],
)
async def test_viewer_gets_404_on_other_services_investigations(
    api: Api, seeded: Seeded, method: str, template: str, suffix: str
) -> None:
    skip_unless_route(api, method, template)
    await api.login(*TEAM_A_VIEWER)
    body = {"verdict": "CORRECT", "useful": True} if method == "POST" else None
    response = await call(
        api, method, f"/api/v1/investigations/{seeded.investigation_b}{suffix}", json=body
    )
    assert response.status_code == 404, response.text


async def test_operator_changes_only_their_services(api: Api, seeded: Seeded) -> None:
    await api.login(*TEAM_A_OPERATOR)

    other = await call(
        api,
        "PUT",
        f"/api/v1/services/{seeded.key_b}",
        json=service_body(seeded.key_b, ["team-b"], displayName="taken over"),
        headers={"If-Match": '"0"'},
    )
    assert other.status_code == 404

    hidden = await call(
        api, "POST", f"/api/v1/investigations/{seeded.investigation_b}/delivery/retry"
    )
    assert hidden.status_code == 404
    own = await call(api, "POST", f"/api/v1/investigations/{seeded.investigation_a}/delivery/retry")
    assert own.status_code == 409, "visible: nothing to re-deliver yet"

    renamed = await call(
        api,
        "PUT",
        f"/api/v1/services/{seeded.key_a}",
        json=service_body(seeded.key_a, ["team-a"], displayName="renamed"),
        headers={"If-Match": '"0"'},
    )
    assert renamed.status_code == 200, renamed.text
    assert renamed.json()["displayName"] == "renamed"


async def test_owners_change_their_channels_only(api: Api, seeded: Seeded) -> None:
    """Decided 2026-12-11 (research R14): an owning-group OPERATOR may change the shadow and
    incident channels of their own service; routing rules, data sources and owning groups stay
    with the platform-operator group (403 `restricted-change`)."""
    await api.login(*TEAM_A_OPERATOR)
    path = f"/api/v1/services/{seeded.key_a}"
    channels = {
        "shadowChannel": "ownerchannel00000000000000",
        "incidentChannel": "incidentchannel00000000000",
    }

    changed = await call(
        api,
        "PUT",
        path,
        json=service_body(seeded.key_a, ["team-a"], **channels),
        headers={"If-Match": '"0"'},
    )
    assert changed.status_code == 200, changed.text
    assert changed.json()["shadowChannel"] == channels["shadowChannel"]
    assert changed.json()["incidentChannel"] == channels["incidentChannel"]

    rules = [{"priority": 600, "matchers": [{"label": "service", "op": "=", "value": "other"}]}]
    sources = service_body(seeded.key_a, [])["dataSources"]
    sources[1]["scope"] = {"index_patterns": ["*"]}
    attempts = {
        "routingRules": {"routingRules": rules},
        "dataSources": {"dataSources": sources},
        "owningGroups": {"owningGroups": ["team-a", "team-b"]},
    }
    for name, change in attempts.items():
        refused = await call(
            api,
            "PUT",
            path,
            json=service_body(seeded.key_a, ["team-a"], **channels) | change,
            headers={"If-Match": '"1"'},
        )
        assert refused.status_code == 403, (name, refused.text)
        assert refused.json()["type"].endswith("restricted-change")
        assert refused.json()["fields"] == [name]


@pytest.mark.parametrize(
    ("change", "field_name"),
    [
        ({"budget": {"maxTokens": 60000, "maxToolCalls": 10}}, "budget"),
        ({"budget": {"maxTokens": 40000, "maxToolCalls": 10, "maxRounds": 2}}, "budget"),
        ({"maxInvestigationsPerHour": 50}, "maxInvestigationsPerHour"),
    ],
)
async def test_budget_and_hourly_cap_are_platform_operator_changes(
    api: Api, seeded: Seeded, change: dict[str, Any], field_name: str
) -> None:
    """Decided 2026-12-12 (research R14): the budget and the hourly investigation cap are
    restricted fields only the platform-operator group may change; owners keep the channels."""
    path = f"/api/v1/services/{seeded.key_a}"
    await api.login(*TEAM_A_OPERATOR)
    refused = await call(
        api,
        "PUT",
        path,
        json=service_body(seeded.key_a, ["team-a"], **change),
        headers={"If-Match": '"0"'},
    )
    assert refused.status_code == 403, refused.text
    assert refused.json()["type"].endswith("restricted-change")
    assert refused.json()["fields"] == [field_name]

    await api.login(*PLATFORM)
    applied = await call(
        api,
        "PUT",
        path,
        json=service_body(seeded.key_a, ["team-a"], **change),
        headers={"If-Match": '"0"'},
    )
    assert applied.status_code == 200, applied.text
    if field_name == "maxInvestigationsPerHour":
        assert applied.json()["maxInvestigationsPerHour"] == 50


async def test_empty_owner_changeable_fields_keep_channels_restricted(
    make_api: ApiFactory, seeded: Seeded
) -> None:
    api = await make_api(frozenset())
    await api.login(*TEAM_A_OPERATOR)
    channel = await call(
        api,
        "PUT",
        f"/api/v1/services/{seeded.key_a}",
        json=service_body(seeded.key_a, ["team-a"], shadowChannel="otherchannel00000000000000"),
        headers={"If-Match": '"0"'},
    )
    assert channel.status_code == 403
    assert channel.json()["fields"] == ["shadowChannel"]


async def test_owners_may_only_pick_allow_listed_channels(api: Api, seeded: Seeded) -> None:
    """Security review L8: a channel outside `owner-allowed-channel-ids` (e.g. of another team)
    stays a platform-operator change."""
    await api.login(*TEAM_A_OPERATOR)
    refused = await call(
        api,
        "PUT",
        f"/api/v1/services/{seeded.key_a}",
        json=service_body(seeded.key_a, ["team-a"], incidentChannel="foreignchannel000000000000"),
        headers={"If-Match": '"0"'},
    )
    assert refused.status_code == 403, refused.text
    assert refused.json()["fields"] == ["incidentChannel"]


def test_owner_changeable_fields_allow_channels_only() -> None:
    assert set(SecuritySettings().owner_changeable_service_fields) == {
        "shadowChannel",
        "incidentChannel",
    }
    for field_name in (
        "routingRules",
        "dataSources",
        "owningGroups",
        "budget",
        "maxInvestigationsPerHour",
    ):
        with pytest.raises(ValueError, match="allows only shadowChannel and incidentChannel"):
            SecuritySettings.model_validate({"owner_changeable_service_fields": [field_name]})


async def test_enabling_a_service_needs_an_owning_group(api: Api) -> None:
    await api.login(*PLATFORM)
    key = f"acl-n-{uuid.uuid4().hex[:8]}"
    response = await call(api, "POST", "/api/v1/services", json=service_body(key, []))
    assert response.status_code == 422
    assert "enabled needs at least one owning group" in response.json()["errors"]
    draft = await call(api, "POST", "/api/v1/services", json=service_body(key, [], enabled=False))
    assert draft.status_code == 201, "an owner-less service may exist while it is not enabled"


# --- auditor ------------------------------------------------------------------------------------


async def test_auditor_reads_everything(api: Api, seeded: Seeded) -> None:
    await api.login(*AUDITOR)
    keys = {s["key"] for s in (await api.client.get("/api/v1/services")).json()}
    assert {seeded.key_a, seeded.key_b} <= keys
    assert (await api.client.get(f"/api/v1/services/{seeded.key_b}")).status_code == 200

    events = await api.client.get("/api/v1/audit-events", params={"action": "SERVICE_CREATED"})
    assert events.status_code == 200, events.text
    targets = {e["targetId"] for e in events.json()["items"]}
    assert {seeded.service_a, seeded.service_b} <= targets


async def test_auditor_changes_nothing(api: Api, seeded: Seeded) -> None:
    await api.login(*AUDITOR)
    put = await call(
        api,
        "PUT",
        f"/api/v1/services/{seeded.key_a}",
        json=service_body(seeded.key_a, ["team-a"], displayName="audited"),
        headers={"If-Match": '"0"'},
    )
    assert put.status_code == 403
    retry = await call(
        api, "POST", f"/api/v1/investigations/{seeded.investigation_a}/delivery/retry"
    )
    assert retry.status_code == 403


async def test_auditor_who_is_also_an_operator_acts_only_on_own_services(
    api: Api, seeded: Seeded
) -> None:
    """AUDITOR reads every service, but acting (re-delivery, acknowledgement) still needs the
    OPERATOR/VIEWER rights of an owning group (`may_configure`, `may_grade`)."""
    await api.login(*AUDITING_TEAM_A_OPERATOR)
    other = f"/api/v1/investigations/{seeded.investigation_b}"
    own = f"/api/v1/investigations/{seeded.investigation_a}"

    assert (await api.client.get(f"/api/v1/services/{seeded.key_b}")).status_code == 200
    retry_other = await call(api, "POST", f"{other}/delivery/retry")
    assert retry_other.status_code == 403, retry_other.text
    ack_other = await call(api, "POST", f"{other}/acknowledge")
    assert ack_other.status_code == 403, ack_other.text

    retry_own = await call(api, "POST", f"{own}/delivery/retry")
    assert retry_own.status_code == 409, "allowed: nothing to re-deliver yet"
    ack_own = await call(api, "POST", f"{own}/acknowledge")
    assert ack_own.status_code == 204, ack_own.text


async def test_acknowledge_needs_a_grading_role_of_an_owning_group(
    api: Api, seeded: Seeded
) -> None:
    await api.login(*AUDITOR)
    path = f"/api/v1/investigations/{seeded.investigation_a}/acknowledge"
    assert (await call(api, "POST", path)).status_code == 403
    await api.login(*TEAM_A_VIEWER)
    hidden = f"/api/v1/investigations/{seeded.investigation_b}/acknowledge"
    assert (await call(api, "POST", hidden)).status_code == 404
    assert (await call(api, "POST", path)).status_code == 204
    api.client.cookies.clear()
    assert (await api.client.post(path)).status_code == 401


@pytest.mark.parametrize(
    ("method", "template"),
    [
        ("POST", "/api/v1/investigations/{id}/grades"),
        ("PUT", "/api/v1/services/{key}/posting-mode"),
        ("PUT", "/api/v1/services/{key}/kill-switch"),
        ("PUT", "/api/v1/kill-switch/global"),
    ],
)
async def test_auditor_cannot_grade_or_switch(
    api: Api, seeded: Seeded, method: str, template: str
) -> None:
    skip_unless_route(api, method, template)
    await api.login(*AUDITOR)
    path = template.replace("{id}", seeded.investigation_a).replace("{key}", seeded.key_a)
    body: dict[str, Any] = {
        "grades": {"verdict": "CORRECT", "useful": True},
        "posting-mode": {"postingMode": "ASSIST", "reason": "test"},
        "kill-switch": {"active": True, "reason": "test"},
        "global": {"active": True, "reason": "test"},
    }[path.rsplit("/", 1)[-1]]
    response = await call(api, method, path, json=body)
    assert response.status_code == 403, response.text


# --- audit events (T116) -----------------------------------------------------------------------


async def test_operator_reads_audit_events_of_own_services_only(api: Api, seeded: Seeded) -> None:
    await api.login(*TEAM_A_OPERATOR)
    response = await api.client.get(
        "/api/v1/audit-events", params={"action": ["SERVICE_CREATED", "SERVICE_UPDATED"]}
    )
    assert response.status_code == 200, response.text
    targets = {e["targetId"] for e in response.json()["items"]}
    assert seeded.service_a in targets
    assert seeded.service_b not in targets
    item = next(e for e in response.json()["items"] if e["targetId"] == seeded.service_a)
    assert item["action"] == "SERVICE_CREATED"
    assert item["targetType"] == "service"
    assert item["classification"] is None
    assert item["after"]["key"] == seeded.key_a


async def test_audit_events_need_operator_or_auditor(api: Api) -> None:
    await api.login(*TEAM_A_VIEWER)
    assert (await api.client.get("/api/v1/audit-events")).status_code == 403


async def test_audit_events_paginate_newest_first(api: Api, seeded: Seeded) -> None:
    del seeded
    await api.login(*AUDITOR)
    first = (await api.client.get("/api/v1/audit-events")).json()
    times = [e["occurredAt"] for e in first["items"]]
    assert times == sorted(times, reverse=True)
    if first["nextCursor"] is not None:
        second = await api.client.get(
            "/api/v1/audit-events", params={"cursor": first["nextCursor"]}
        )
        assert second.status_code == 200
        assert not {e["id"] for e in first["items"]} & {e["id"] for e in second.json()["items"]}
    bad = await api.client.get("/api/v1/audit-events", params={"cursor": "not-a-cursor"})
    assert bad.status_code == 400
