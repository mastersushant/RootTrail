"""T074 / T073: `/api/v1/services` against Postgres (FR-034, FR-040; audit before/after)."""

import uuid
from typing import Any

import httpx
import psycopg.rows
import pytest

from roottrail_app.testing.postgres import RoottrailPostgres

ApiClient = Any  # the `api` fixture of conftest.py (test modules cannot import it)

pytestmark = pytest.mark.integration


def service_body(key: str, **changes: Any) -> dict[str, Any]:
    body: dict[str, Any] = {
        "key": key,
        "displayName": "Podinfo demo",
        "postingMode": "SHADOW",
        "shadowChannel": "shadowchannel0000000000000",
        "dataSources": [
            {
                "kind": "METRICS",
                "connectorType": "prometheus",
                "connectionRef": "prom",
                "scope": {
                    "required_matchers": [{"label": "namespace", "op": "=", "value": "demo"}]
                },
            },
            {
                "kind": "LOGS",
                "connectorType": "elasticsearch",
                "connectionRef": "logs",
                "scope": {"index_patterns": ["podinfo-logs-*"]},
                "linkTemplate": "https://kibana.internal/app/discover",
            },
        ],
        "routingRules": [
            {"priority": 10, "matchers": [{"label": "service", "op": "=", "value": key}]}
        ],
        "budget": {"maxTokens": 60000, "maxToolCalls": 20},
        "owningGroups": ["team-a"],
        "enabled": True,
    }
    body.update(changes)
    return body


def new_key() -> str:
    return f"svc-{uuid.uuid4().hex[:10]}"


async def create(api: ApiClient, body: dict[str, Any]) -> httpx.Response:
    return await api.client.post("/api/v1/services", json=body, headers=api.csrf)


def audit_rows(postgres: RoottrailPostgres, service_id: str) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(
            "SELECT action, actor, actor_role, before, after FROM roottrail.audit_event "
            "WHERE target_type = 'service' AND target_id = %s ORDER BY occurred_at",
            (service_id,),
        )
        return list(cur.fetchall())


async def test_platform_operator_onboards_a_service(
    api: ApiClient, postgres: RoottrailPostgres
) -> None:
    await api.login("ops", "platform")
    key = new_key()
    created = await create(api, service_body(key))

    assert created.status_code == 201, created.text
    service = created.json()
    assert service["key"] == key
    assert service["version"] == 0
    assert service["postingMode"] == "SHADOW"
    assert service["killSwitchActive"] is False
    assert service["budget"] == {
        "wallClockSeconds": 480,
        "maxTokens": 60000,
        "maxToolCalls": 20,
        "maxRounds": 3,
    }
    assert service["confidenceThreshold"] == 0.5
    assert service["dataSources"][1]["linkTemplate"] == "https://kibana.internal/app/discover"
    assert created.headers["etag"] == '"0"'

    read = await api.client.get(f"/api/v1/services/{key}")
    assert read.status_code == 200
    assert read.json() == service
    listed = await api.client.get("/api/v1/services")
    assert key in [s["key"] for s in listed.json()]

    (event,) = audit_rows(postgres, service["id"])
    assert event["action"] == "SERVICE_CREATED"
    assert event["actor"] == "alice"
    assert event["actor_role"] == "OPERATOR"
    assert event["before"] is None
    assert event["after"]["key"] == key
    assert event["after"]["data_sources"][0]["connection_ref"] == "prom"


async def test_creating_needs_operator_and_platform_group(api: ApiClient) -> None:
    await api.login("ops")
    assert (await create(api, service_body(new_key()))).status_code == 403
    await api.login("team-a", "platform")
    assert (await create(api, service_body(new_key()))).status_code == 403


async def test_unauthenticated_and_csrf(api: ApiClient) -> None:
    assert (await api.client.get("/api/v1/services")).status_code == 401
    await api.login("ops", "platform")
    response = await api.client.post("/api/v1/services", json=service_body(new_key()))
    assert response.status_code == 403, "state-changing calls need the CSRF header"


async def test_rule_violations_are_422_without_echoing_values(api: ApiClient) -> None:
    await api.login("ops", "platform")
    body = service_body(
        new_key(),
        budget={"maxTokens": 1000, "maxToolCalls": 20},
        displayName="",
        postingMode="ASSIST",
    )
    body["dataSources"][0]["connectionRef"] = "secret-connection-name"
    response = await create(api, body)

    assert response.status_code == 422
    assert response.headers["content-type"].startswith("application/problem+json")
    problems = response.json()["errors"]
    assert any("maxTokens must be at least 30000" in p for p in problems)
    assert any("displayName is required" in p for p in problems)
    assert any("postingMode must be SHADOW" in p for p in problems)
    assert any("names no configured connection" in p for p in problems)
    assert "secret-connection-name" not in response.text


async def test_enabled_needs_metrics_logs_and_owner(api: ApiClient) -> None:
    await api.login("ops", "platform")
    body = service_body(new_key(), owningGroups=[])
    body["dataSources"] = body["dataSources"][:1]
    response = await create(api, body)
    assert response.status_code == 422
    problems = response.json()["errors"]
    assert any("one METRICS and one LOGS" in p for p in problems)
    assert any("owning group" in p for p in problems)

    draft = service_body(new_key(), owningGroups=[], enabled=False)
    draft["dataSources"] = []
    assert (await create(api, draft)).status_code == 201


async def test_malformed_bodies_are_400(api: ApiClient) -> None:
    await api.login("ops", "platform")
    bad = await api.client.post(
        "/api/v1/services",
        content=b"{not json",
        headers={**api.csrf, "content-type": "application/json"},
    )
    assert bad.status_code == 400
    wrong_type = service_body(new_key(), enabled="maybe")
    assert (await create(api, wrong_type)).status_code == 400
    bad_regex = service_body(new_key())
    bad_regex["routingRules"][0]["matchers"][0] = {"label": "x", "op": "=~", "value": "("}
    response = await create(api, bad_regex)
    assert response.status_code == 422
    assert response.json()["errors"] == [
        "routingRules: a matcher value is too long or not a valid regex"
    ]


async def test_duplicate_key_is_422(api: ApiClient) -> None:
    await api.login("ops", "platform")
    key = new_key()
    assert (await create(api, service_body(key))).status_code == 201
    again = await create(api, service_body(key))
    assert again.status_code == 422
    assert again.json()["errors"] == ["key is already used by another service"]


async def test_update_with_optimistic_lock_and_audit(
    api: ApiClient, postgres: RoottrailPostgres
) -> None:
    await api.login("ops", "platform")
    key = new_key()
    created = (await create(api, service_body(key))).json()

    changed = service_body(key, displayName="Podinfo v2", maxInvestigationsPerHour=5)
    changed["routingRules"].append(
        {
            "priority": 20,
            "sourceType": "GRAFANA",
            "matchers": [{"label": "app", "op": "=~", "value": "pod.*"}],
        }
    )
    updated = await api.client.put(
        f"/api/v1/services/{key}", json=changed, headers={**api.csrf, "If-Match": '"0"'}
    )
    assert updated.status_code == 200, updated.text
    service = updated.json()
    assert service["version"] == 1
    assert service["displayName"] == "Podinfo v2"
    assert service["maxInvestigationsPerHour"] == 5
    assert service["routingRules"][1]["sourceType"] == "GRAFANA"

    stale = await api.client.put(
        f"/api/v1/services/{key}", json=changed, headers={**api.csrf, "If-Match": '"0"'}
    )
    assert stale.status_code == 412

    events = audit_rows(postgres, created["id"])
    assert [e["action"] for e in events] == ["SERVICE_CREATED", "SERVICE_UPDATED"]
    assert events[1]["before"]["display_name"] == "Podinfo demo"
    assert events[1]["after"]["display_name"] == "Podinfo v2"
    assert events[1]["before"]["version"] == 0
    assert events[1]["after"]["version"] == 1


async def test_update_rules(api: ApiClient) -> None:
    await api.login("ops", "platform")
    key = new_key()
    await create(api, service_body(key))
    headers = {**api.csrf, "If-Match": "0"}

    mode = await api.client.put(
        f"/api/v1/services/{key}", json=service_body(key, postingMode="ASSIST"), headers=headers
    )
    assert mode.status_code == 422
    renamed = await api.client.put(
        f"/api/v1/services/{key}", json=service_body("other-key"), headers=headers
    )
    assert renamed.status_code == 422
    missing = await api.client.put(
        f"/api/v1/services/{new_key()}", json=service_body(key), headers=headers
    )
    assert missing.status_code == 404
    no_if_match = await api.client.put(
        f"/api/v1/services/{key}", json=service_body(key), headers=api.csrf
    )
    assert no_if_match.status_code == 400

    await api.login("team-a")
    viewer = await api.client.put(
        f"/api/v1/services/{key}", json=service_body(key), headers={**api.csrf, "If-Match": "0"}
    )
    assert viewer.status_code == 403
    assert (await api.client.get(f"/api/v1/services/{key}")).status_code == 200


async def test_unknown_service_is_404(api: ApiClient) -> None:
    await api.login("team-a")
    assert (await api.client.get(f"/api/v1/services/{new_key()}")).status_code == 404
    assert (await api.client.get("/api/v1/services/Not_A_Key")).status_code == 400


async def test_restricted_fields_need_the_platform_group(api: ApiClient) -> None:
    """Security review H1: routing, data sources, owning groups, the budget and the hourly cap
    (decided 2026-12-12) and, with an empty `owner-changeable-service-fields` (this fixture), the
    channels too."""
    await api.login("ops", "platform")
    key = new_key()
    await create(api, service_body(key))

    await api.login("ops", "team-a")
    allowed = await api.client.put(
        f"/api/v1/services/{key}",
        json=service_body(key, displayName="Renamed", correlationWindowSeconds=300),
        headers={**api.csrf, "If-Match": "0"},
    )
    assert allowed.status_code == 200, allowed.text
    assert allowed.json()["version"] == 1

    hijack_rule = [{"priority": 0, "matchers": [{"label": "severity", "op": "=", "value": "x"}]}]
    wide_logs = service_body(key)["dataSources"]
    wide_logs[1]["scope"] = {"index_patterns": ["*"]}
    attempts = {
        "routingRules": service_body(key, routingRules=hijack_rule),
        "dataSources": service_body(key, dataSources=wide_logs),
        "shadowChannel": service_body(key, shadowChannel="attackerchannel00000000000"),
        "incidentChannel": service_body(key, incidentChannel="attackerchannel00000000000"),
        "owningGroups": service_body(key, owningGroups=["team-a", "attackers"]),
        "budget": service_body(key, budget={"maxTokens": 60000, "maxToolCalls": 10}),
        "maxInvestigationsPerHour": service_body(key, maxInvestigationsPerHour=5),
    }
    for field, body in attempts.items():
        refused = await api.client.put(
            f"/api/v1/services/{key}", json=body, headers={**api.csrf, "If-Match": "1"}
        )
        assert refused.status_code == 403, (field, refused.text)
        problem = refused.json()
        assert problem["type"].endswith("restricted-change")
        assert problem["fields"] == [field]
    current = (await api.client.get(f"/api/v1/services/{key}")).json()
    assert current["version"] == 1
    assert [r["priority"] for r in current["routingRules"]] == [10]
    assert current["shadowChannel"] == "shadowchannel0000000000000"
    assert current["dataSources"][1]["scope"] == {"index_patterns": ["podinfo-logs-*"]}
    assert current["owningGroups"] == ["team-a"]

    await api.login("ops", "platform")
    applied = await api.client.put(
        f"/api/v1/services/{key}",
        json=service_body(key, routingRules=hijack_rule),
        headers={**api.csrf, "If-Match": "1"},
    )
    assert applied.status_code == 200, applied.text


async def test_routing_priority_range_and_match_all_rules_are_422(api: ApiClient) -> None:
    await api.login("ops", "platform")
    too_high = [{"priority": 10_001, "matchers": [{"label": "service", "op": "=", "value": "a"}]}]
    match_all = [
        {
            "priority": 500,
            "matchers": [
                {"label": "service", "op": "=~", "value": ".*"},
                {"label": "team", "op": "!=", "value": "x"},
            ],
        }
    ]
    for rules, fragment in ((too_high, "0-10000"), (match_all, "matches every alert")):
        response = await create(api, service_body(new_key(), routingRules=rules))
        assert response.status_code == 422, response.text
        assert any(fragment in e for e in response.json()["errors"])
