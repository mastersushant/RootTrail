"""T093: `POST /api/v1/investigations/{id}/delivery/retry` (FR-023).

OPERATOR only (403 otherwise); 404 for an unknown investigation; 409 when there is nothing to
re-deliver (no attempt yet, already delivered); 202 enqueues a `PENDING` attempt due now that the
worker's `DeliveryService.retry_due` posts, replacing the scheduled automatic retry.
"""

import uuid
from datetime import UTC, datetime, timedelta
from typing import Any, Final

import psycopg.rows
import pytest

from roottrail_app.testing.postgres import RoottrailPostgres

pytestmark = pytest.mark.integration

ApiClient = Any  # the `api` fixture of conftest.py (test modules cannot import it)

AM_TOKEN: Final = "am-token-0123456789"  # noqa: S105 - test-only, as in conftest.py
AM_URL: Final = "/api/v1/intake/alertmanager?source=local-alertmanager"


def rows(postgres: RoottrailPostgres, sql: str, *params: object) -> list[dict[str, Any]]:
    with postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(sql, params)  # pyright: ignore[reportArgumentType]
        return list(cur.fetchall())


async def queued_investigation(api: ApiClient) -> str:
    """Onboard a service and fire one alert at it; returns the QUEUED investigation id."""
    service = f"retry-{uuid.uuid4().hex[:10]}"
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
    now = datetime.now(UTC)
    alert = {
        "status": "firing",
        "labels": {"alertname": "RetryTest", "service": service, "severity": "critical"},
        "annotations": {"summary": "retry test"},
        "startsAt": (now - timedelta(minutes=5)).isoformat(),
        "endsAt": "0001-01-01T00:00:00Z",
        "fingerprint": uuid.uuid4().hex[:16],
    }
    webhook = {"version": "4", "status": "firing", "alerts": [alert]}
    response = await api.client.post(
        AM_URL, json=webhook, headers={"Authorization": f"Bearer {AM_TOKEN}"}
    )
    assert response.status_code == 202, response.text
    return str(response.json()["alerts"][0]["investigationId"])


def add_attempt(postgres: RoottrailPostgres, investigation_id: str, status: str) -> None:
    now = datetime.now(UTC)
    next_at = now + timedelta(minutes=5) if status == "FAILED" else None
    delivered = status == "DELIVERED"
    with postgres.connect() as conn:
        conn.execute(
            "INSERT INTO roottrail.rca_report (investigation_id, version, outcome, summary, "
            "rendered_markdown, rendered_json, sources_checked, manual_next_steps, created_at) "
            "VALUES (%s, 1, 'RCA', '{}', '# RCA', '{}', '[]', '[]', now()) "
            "ON CONFLICT DO NOTHING",
            (investigation_id,),
        )
        conn.execute(
            "INSERT INTO roottrail.delivery_attempt (id, investigation_id, rca_version, "
            "channel_type, channel_ref, posting_mode_at_delivery, attempt_no, status, error, "
            "next_attempt_at, external_post_id, delivered_at, created_at) VALUES (%s, %s, 1, "
            "'MATTERMOST', 'shadowchannel0000000000000', 'SHADOW', 3, %s, %s, %s, %s, %s, "
            "clock_timestamp())",
            (
                uuid.uuid4(),
                investigation_id,
                status,
                None if delivered else "boom",
                next_at,
                "post0000000000000000000001" if delivered else None,
                now if delivered else None,
            ),
        )


def retry_url(investigation_id: str) -> str:
    return f"/api/v1/investigations/{investigation_id}/delivery/retry"


async def test_unknown_investigation_is_404(api: ApiClient) -> None:
    await api.login("ops")
    response = await api.client.post(retry_url(str(uuid.uuid4())), headers=api.csrf)
    assert response.status_code == 404
    assert response.headers["content-type"].startswith("application/problem+json")


async def test_viewer_is_forbidden(api: ApiClient) -> None:
    await api.login("team-a")
    response = await api.client.post(retry_url(str(uuid.uuid4())), headers=api.csrf)
    assert response.status_code == 403


async def test_nothing_to_redeliver_is_409(api: ApiClient, postgres: RoottrailPostgres) -> None:
    investigation_id = await queued_investigation(api)
    response = await api.client.post(retry_url(investigation_id), headers=api.csrf)
    assert response.status_code == 409, response.text

    add_attempt(postgres, investigation_id, "DELIVERED")
    response = await api.client.post(retry_url(investigation_id), headers=api.csrf)
    assert response.status_code == 409, response.text


async def test_failed_delivery_is_requeued(api: ApiClient, postgres: RoottrailPostgres) -> None:
    investigation_id = await queued_investigation(api)
    add_attempt(postgres, investigation_id, "FAILED")

    response = await api.client.post(retry_url(investigation_id), headers=api.csrf)

    assert response.status_code == 202, response.text
    attempts = rows(
        postgres,
        "SELECT status, attempt_no, next_attempt_at FROM roottrail.delivery_attempt "
        "WHERE investigation_id = %s ORDER BY created_at",
        investigation_id,
    )
    assert [a["status"] for a in attempts] == ["FAILED", "PENDING"]
    assert attempts[0]["next_attempt_at"] is None  # the automatic retry is replaced
    assert attempts[1]["next_attempt_at"] is not None
    assert attempts[1]["attempt_no"] > attempts[0]["attempt_no"]
    # A second request while the re-delivery is pending is a conflict (one try at a time).
    again = await api.client.post(retry_url(investigation_id), headers=api.csrf)
    assert again.status_code == 409
