"""T078 / T077: the intake webhooks against Postgres (FR-001..FR-004, R4).

Token per `roottrail.alert-sources.<name>` (401 otherwise), 202 after recording, dedup of
Alertmanager re-sends (one row, `notification_count` + 1, never a second investigation), grouping
of one notification's new alerts into one `QUEUED` investigation, `NOT_ONBOARDED` for unrouted
alerts, 400/413 for malformed or oversized bodies with nothing recorded.
"""

import asyncio
import copy
import hashlib
import json
import uuid
from pathlib import Path
from typing import Any, Final

import psycopg.rows
import pytest

from roottrail_app.api.intake import MAX_BODY_BYTES
from roottrail_app.testing.postgres import RoottrailPostgres

pytestmark = pytest.mark.integration

ApiClient = Any  # the `api` fixture of conftest.py (test modules cannot import it)

AM_TOKEN: Final = "am-token-0123456789"  # noqa: S105 - test-only, as in conftest.py
GRAFANA_TOKEN: Final = "grafana-token-0123456789"  # noqa: S105
PAYLOADS: Final = (
    Path(__file__).resolve().parents[4] / "investigation" / "tests" / "intake" / "payloads"
)
AM_URL: Final = "/api/v1/intake/alertmanager?source=local-alertmanager"


def payload(name: str, service: str) -> dict[str, Any]:
    """A fixture payload whose alerts carry `service=<service>` and unique fingerprints."""
    body: dict[str, Any] = json.loads((PAYLOADS / name).read_text(encoding="utf-8"))
    for alert in body["alerts"]:
        alert["labels"]["service"] = service
        if "fingerprint" in alert:
            unique = f"{service}-{alert['fingerprint']}".encode()
            alert["fingerprint"] = hashlib.sha256(unique).hexdigest()[:16]
    return body


def bearer(token: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {token}"}


async def onboard(api: ApiClient, service: str) -> str:
    await api.login("ops", "platform")
    body = {
        "key": service,
        "displayName": service,
        "postingMode": "SHADOW",
        "shadowChannel": "shadowchannel0000000000000",
        "dataSources": [
            {
                "kind": "METRICS",
                "connectorType": "prometheus",
                "connectionRef": "prom",
                "scope": {"required_matchers": [{"label": "service", "op": "=", "value": service}]},
            },
            {
                "kind": "LOGS",
                "connectorType": "elasticsearch",
                "connectionRef": "logs",
                "scope": {"index_patterns": ["logs-*"]},
            },
        ],
        "routingRules": [
            {"priority": 1, "matchers": [{"label": "service", "op": "=", "value": service}]}
        ],
        "budget": {"maxTokens": 40000, "maxToolCalls": 10},
        "owningGroups": ["team-a"],
        "enabled": True,
    }
    response = await api.client.post("/api/v1/services", json=body, headers=api.csrf)
    assert response.status_code == 201, response.text
    return str(response.json()["id"])


def rows(postgres: RoottrailPostgres, sql: str, *params: object) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)  # pyright: ignore[reportArgumentType]
        return list(cur.fetchall())


def new_service() -> str:
    return f"intake-{uuid.uuid4().hex[:10]}"


async def test_alertmanager_notification_is_recorded_and_enqueued(
    api: ApiClient, postgres: RoottrailPostgres
) -> None:
    service = new_service()
    service_id = await onboard(api, service)

    response = await api.client.post(
        AM_URL, json=payload("alertmanager_firing.json", service), headers=bearer(AM_TOKEN)
    )

    assert response.status_code == 202, response.text
    results = response.json()["alerts"]
    assert [r["disposition"] for r in results] == ["INVESTIGATED", "INVESTIGATED"]
    investigation_id = results[0]["investigationId"]
    assert results[1]["investigationId"] == investigation_id

    (investigation,) = rows(
        postgres,
        "SELECT status, severity_rank, first_alert_at, queued_at, service_id "
        "FROM roottrail.investigation WHERE id = %s",
        investigation_id,
    )
    assert investigation["status"] == "QUEUED"
    assert investigation["severity_rank"] == 1
    assert investigation["queued_at"] is not None
    assert str(investigation["service_id"]) == service_id
    alerts = rows(
        postgres,
        "SELECT name, membership, intake_disposition, source_instance, annotations, "
        "notification_count, severity FROM roottrail.alert WHERE investigation_id = %s "
        "ORDER BY membership DESC",
        investigation_id,
    )
    assert [a["membership"] for a in alerts] == ["PRIMARY", "CORRELATED"]
    assert {a["source_instance"] for a in alerts} == {"local-alertmanager"}
    assert all(a["notification_count"] == 1 for a in alerts)
    # Annotations are stored redacted: the e-mail address never reaches the database.
    assert "oncall-lead@example.com" not in json.dumps([a["annotations"] for a in alerts])


async def test_resends_update_the_alert_and_never_open_more_work(
    api: ApiClient, postgres: RoottrailPostgres
) -> None:
    service = new_service()
    await onboard(api, service)
    body = payload("alertmanager_firing.json", service)

    first = (await api.client.post(AM_URL, json=body, headers=bearer(AM_TOKEN))).json()["alerts"]
    for _ in range(4):
        again = await api.client.post(AM_URL, json=body, headers=bearer(AM_TOKEN))
        assert again.status_code == 202
        assert [r["disposition"] for r in again.json()["alerts"]] == ["DEDUPLICATED"] * 2
        assert [r["alertId"] for r in again.json()["alerts"]] == [r["alertId"] for r in first]

    alerts = rows(
        postgres,
        "SELECT a.notification_count, a.status FROM roottrail.alert a "
        "JOIN roottrail.service s ON s.id = a.service_id WHERE s.key = %s",
        service,
    )
    assert len(alerts) == 2
    assert {a["notification_count"] for a in alerts} == {5}
    investigations = rows(
        postgres,
        "SELECT i.id FROM roottrail.investigation i JOIN roottrail.service s "
        "ON s.id = i.service_id WHERE s.key = %s",
        service,
    )
    assert len(investigations) == 1

    resolved = payload("alertmanager_resolved.json", service)
    done = await api.client.post(AM_URL, json=resolved, headers=bearer(AM_TOKEN))
    assert done.json()["alerts"][0]["disposition"] == "DEDUPLICATED"
    (error_rate,) = rows(
        postgres,
        "SELECT status, ends_at, notification_count FROM roottrail.alert WHERE id = %s",
        first[0]["alertId"],
    )
    assert error_rate["status"] == "RESOLVED"
    assert error_rate["ends_at"] is not None
    assert error_rate["notification_count"] == 5


async def test_firing_again_after_the_dedup_scope_opens_a_new_investigation(
    api: ApiClient, postgres: RoottrailPostgres
) -> None:
    """A resolve updates the alert; once its investigation ended more than the correlation
    window ago (T158), the next firing is a recurrence: a new alert and a new investigation."""
    service = new_service()
    await onboard(api, service)
    firing = payload("alertmanager_firing.json", service)
    resolved = payload("alertmanager_resolved.json", service)

    first = (await api.client.post(AM_URL, json=firing, headers=bearer(AM_TOKEN))).json()
    for _ in range(2):  # a re-sent resolve stays deduplicated
        done = await api.client.post(AM_URL, json=resolved, headers=bearer(AM_TOKEN))
        assert done.json()["alerts"][0]["disposition"] == "DEDUPLICATED"
    rows(
        postgres,
        "UPDATE roottrail.investigation SET status = 'COMPLETED', outcome = 'RCA', "
        "completed_at = now() - interval '1 hour', group_opened_at = now() - interval '2 hours' "
        "WHERE id = %s RETURNING id",
        first["alerts"][0]["investigationId"],
    )
    again = (await api.client.post(AM_URL, json=firing, headers=bearer(AM_TOKEN))).json()

    first_ids = {r["alertId"] for r in first["alerts"]}
    resolved_key = again["alerts"][0]
    assert resolved_key["disposition"] == "INVESTIGATED"
    assert resolved_key["alertId"] not in first_ids
    assert resolved_key["investigationId"] != first["alerts"][0]["investigationId"]
    investigations = rows(
        postgres,
        "SELECT i.id FROM roottrail.investigation i JOIN roottrail.service s "
        "ON s.id = i.service_id WHERE s.key = %s",
        service,
    )
    assert len(investigations) == 2


async def test_unrouted_alerts_are_not_onboarded(
    api: ApiClient, postgres: RoottrailPostgres
) -> None:
    service = new_service()  # never onboarded
    response = await api.client.post(
        "/api/v1/intake/grafana?source=grafana-main",
        json=payload("grafana_firing.json", service),
        headers=bearer(GRAFANA_TOKEN),
    )
    assert response.status_code == 202
    results = response.json()["alerts"]
    assert [r["disposition"] for r in results] == ["NOT_ONBOARDED", "NOT_ONBOARDED"]
    assert all(r["investigationId"] is None for r in results)
    stored = rows(
        postgres,
        "SELECT service_id, investigation_id, source_type FROM roottrail.alert WHERE id = %s",
        results[0]["alertId"],
    )
    assert stored == [{"service_id": None, "investigation_id": None, "source_type": "GRAFANA"}]


async def test_source_flood_guard_rate_limits_new_investigations(
    api: ApiClient, postgres: RoottrailPostgres
) -> None:
    """Security review M3: `capped-alertmanager` may open 2 investigations per rolling hour."""
    capped_url = "/api/v1/intake/alertmanager?source=capped-alertmanager"
    dispositions: list[str] = []
    for _ in range(3):
        service = new_service()
        await onboard(api, service)
        response = await api.client.post(
            capped_url,
            json=payload("alertmanager_firing.json", service),
            headers=bearer(AM_TOKEN),
        )
        assert response.status_code == 202, response.text
        dispositions.extend(r["disposition"] for r in response.json()["alerts"])
    # Both alerts of a notification join the group its first alert opened.
    assert dispositions == ["INVESTIGATED"] * 4 + ["RATE_LIMITED"] * 2

    limited = rows(
        postgres,
        "SELECT service_id, investigation_id, membership FROM roottrail.alert "
        "WHERE source_instance = 'capped-alertmanager' AND intake_disposition = 'RATE_LIMITED'",
    )
    assert len(limited) == 2
    assert all(r["service_id"] is not None and r["investigation_id"] is None for r in limited)
    (event,) = rows(
        postgres,
        "SELECT actor, target_type, after FROM roottrail.audit_event "
        "WHERE action = 'ALERT_SOURCE_RATE_LIMITED' AND actor = 'capped-alertmanager'",
    )
    assert event["actor"] == "capped-alertmanager"
    assert event["after"]["rate_limited_alerts"] == 2
    assert event["after"]["limit_per_hour"] == 2


async def test_stopped_and_capped_groups_do_not_use_up_the_flood_guard(
    api: ApiClient, postgres: RoottrailPostgres
) -> None:
    """`stopped-alertmanager` may open 1 investigation per hour; groups recorded as STOPPED (kill
    switch) or CAPPED (per-service cap) run no investigation and do not count."""
    source = "stopped-alertmanager"
    blocked_service = await onboard(api, new_service())
    with postgres.connect() as conn:
        for reason in ("STOPPED", "CAPPED"):
            investigation_id = uuid.uuid4()
            conn.execute(
                "INSERT INTO roottrail.investigation (id, service_id, status, "
                "not_investigated_reason, severity_rank, group_opened_at, first_alert_at) "
                "VALUES (%s, %s, 'NOT_INVESTIGATED', %s, 1, now(), now())",
                (investigation_id, blocked_service, reason),
            )
            conn.execute(
                "INSERT INTO roottrail.alert (id, alert_key, source_type, source_instance, "
                "investigation_id, service_id, name, severity, severity_rank, status, starts_at, "
                "first_received_at, last_seen_at, membership, intake_disposition) VALUES (%s, "
                "%s, 'ALERTMANAGER', %s, %s, %s, 'A', 'CRITICAL', 1, 'FIRING', now(), now(), "
                "now(), 'PRIMARY', %s)",
                (
                    uuid.uuid4(),
                    uuid.uuid4().hex * 2,
                    source,
                    investigation_id,
                    blocked_service,
                    reason,
                ),
            )

    dispositions: list[str] = []
    for _ in range(2):
        service = new_service()
        await onboard(api, service)
        response = await api.client.post(
            f"/api/v1/intake/alertmanager?source={source}",
            json=payload("alertmanager_firing.json", service),
            headers=bearer(AM_TOKEN),
        )
        assert response.status_code == 202, response.text
        dispositions.extend(r["disposition"] for r in response.json()["alerts"])
    assert dispositions == ["INVESTIGATED"] * 2 + ["RATE_LIMITED"] * 2


@pytest.mark.parametrize(
    ("url", "headers"),
    [
        (AM_URL, {}),
        (AM_URL, bearer("wrong-token")),
        (AM_URL, {"Authorization": f"Basic {AM_TOKEN}"}),
        ("/api/v1/intake/alertmanager?source=unknown-source", bearer(AM_TOKEN)),
        # A source may only use the endpoint of its own type.
        ("/api/v1/intake/grafana?source=local-alertmanager", bearer(AM_TOKEN)),
        ("/api/v1/intake/alertmanager?source=grafana-main", bearer(GRAFANA_TOKEN)),
    ],
)
async def test_authentication_failures_are_401(
    api: ApiClient, url: str, headers: dict[str, str]
) -> None:
    response = await api.client.post(
        url, json=payload("alertmanager_resolved.json", new_service()), headers=headers
    )
    assert response.status_code == 401
    assert response.headers["www-authenticate"] == "Bearer"
    assert response.headers["content-type"].startswith("application/problem+json")


async def test_source_query_is_required(api: ApiClient) -> None:
    response = await api.client.post(
        "/api/v1/intake/alertmanager", json={}, headers=bearer(AM_TOKEN)
    )
    assert response.status_code == 400


async def test_source_names_are_normalised(api: ApiClient) -> None:
    response = await api.client.post(
        "/api/v1/intake/alertmanager?source=Local_Alertmanager",
        json=payload("alertmanager_resolved.json", new_service()),
        headers=bearer(AM_TOKEN),
    )
    assert response.status_code == 202


async def test_malformed_payload_is_400_and_records_nothing(
    api: ApiClient, postgres: RoottrailPostgres
) -> None:
    service = new_service()
    body = payload("alertmanager_firing.json", service)
    broken = copy.deepcopy(body)
    broken["alerts"][1]["labels"] = "not-an-object"
    response = await api.client.post(AM_URL, json=broken, headers=bearer(AM_TOKEN))
    assert response.status_code == 400
    assert "not-an-object" not in response.text

    not_json = await api.client.post(
        AM_URL,
        content=b"{",
        headers={**bearer(AM_TOKEN), "content-type": "application/json"},
    )
    assert not_json.status_code == 400
    assert (
        rows(
            postgres,
            "SELECT 1 FROM roottrail.alert WHERE labels ->> 'service' = %s",
            service,
        )
        == []
    )


async def test_oversized_body_is_413(api: ApiClient) -> None:
    response = await api.client.post(
        AM_URL,
        content=b" " * (MAX_BODY_BYTES + 1),
        headers={**bearer(AM_TOKEN), "content-type": "application/json"},
    )
    assert response.status_code == 413


async def test_concurrent_deliveries_of_a_new_alert_record_it_once(
    api: ApiClient, postgres: RoottrailPostgres
) -> None:
    service = new_service()
    await onboard(api, service)
    body = payload("alertmanager_firing.json", service)

    responses = await asyncio.gather(
        *(api.client.post(AM_URL, json=body, headers=bearer(AM_TOKEN)) for _ in range(6))
    )

    assert {r.status_code for r in responses} == {202}
    dispositions = sorted(r.json()["alerts"][0]["disposition"] for r in responses)
    assert dispositions == ["DEDUPLICATED"] * 5 + ["INVESTIGATED"]
    alerts = rows(
        postgres,
        "SELECT a.notification_count FROM roottrail.alert a "
        "JOIN roottrail.service s ON s.id = a.service_id WHERE s.key = %s",
        service,
    )
    assert sorted(a["notification_count"] for a in alerts) == [6, 6]
    investigations = rows(
        postgres,
        "SELECT 1 FROM roottrail.investigation i JOIN roottrail.service s "
        "ON s.id = i.service_id WHERE s.key = %s",
        service,
    )
    assert len(investigations) == 1
