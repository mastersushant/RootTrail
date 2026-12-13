"""T149a: the SHADOW -> ASSIST accuracy gate (FR-044, FR-022, US4-3, US4-4).

`PUT /services/{key}/posting-mode {mode: ASSIST}` is refused (409 with `assistGate`, mode unchanged,
one `POSTING_MODE_CHANGE_REFUSED`) below 0.50 top-1 accuracy over 20 graded shadow-mode RCAs, and
applied (`POSTING_MODE_CHANGED` with reason and gate figures) at or above. ASSIST -> SHADOW is
always applied; the reason is required; non-owning operators get 404, auditors 403.
"""

import uuid
from datetime import UTC, datetime
from decimal import Decimal
from typing import Any

import pytest

from roottrail_app.api_main import build_resources
from roottrail_app.config import Settings
from roottrail_app.config.safety_config_validator import SafetyConfigError
from roottrail_knowledge.kpi import KpiQueries

GateApi = Any  # the `gate_api` fixture of conftest.py (test modules cannot import it)

pytestmark = pytest.mark.integration

REASON = "Shadow RCAs good enough for the pilot"


def expected_gate(top1: float | None, graded: int) -> dict[str, Any]:
    return {
        "met": top1 is not None and graded >= 20 and top1 >= 0.5,
        "top1Accuracy": top1,
        "gradedCount": graded,
        "requiredTop1Accuracy": 0.5,
        "requiredGraded": 20,
        "lookbackDays": 90,
        "waiverActive": False,
        "waiver": None,
    }


def without_time(gate: dict[str, Any]) -> dict[str, Any]:
    assert datetime.fromisoformat(gate["computedAt"]).tzinfo is not None
    return {k: v for k, v in gate.items() if k != "computedAt"}


async def assert_refused(
    gate_api: GateApi, service: dict[str, Any], top1: float | None, graded: int
) -> None:
    await gate_api.login("ops", "team-a")
    response = await gate_api.switch(service["key"], "ASSIST", REASON)

    assert response.status_code == 409, response.text
    assert response.headers["content-type"].startswith("application/problem+json")
    problem = response.json()
    assert without_time(problem["assistGate"]) == expected_gate(top1, graded)
    assert gate_api.mode(service["id"]) == "SHADOW"
    (refusal,) = gate_api.audit(service["id"], "POSTING_MODE_CHANGE_REFUSED")
    assert refusal["actor"] == "alice"
    assert refusal["actor_role"] == "OPERATOR"
    assert refusal["after"]["posting_mode"] == "ASSIST"
    assert refusal["after"]["reason"] == REASON
    assert refusal["after"]["gate"]["graded_count"] == graded
    assert refusal["after"]["gate"]["required_graded"] == 20
    assert not gate_api.audit(service["id"], "POSTING_MODE_CHANGED")


async def test_19_graded_is_refused(gate_api: GateApi) -> None:
    service = await gate_api.onboard()
    gate_api.seed_graded(service["id"], correct=19)
    await assert_refused(gate_api, service, 1.0, 19)


async def test_20_graded_at_45_percent_is_refused(gate_api: GateApi) -> None:
    service = await gate_api.onboard()
    gate_api.seed_graded(service["id"], correct=9, incorrect=11)
    await assert_refused(gate_api, service, 0.45, 20)


async def test_unverified_and_assist_mode_rcas_do_not_count(gate_api: GateApi) -> None:
    service = await gate_api.onboard()
    gate_api.seed_graded(service["id"], correct=15)
    gate_api.seed_graded(service["id"], correct=0, unverified=10)
    gate_api.seed_graded(service["id"], correct=10, mode="ASSIST")
    await assert_refused(gate_api, service, 1.0, 15)


async def test_gate_met_applies_assist_with_reason_and_figures(gate_api: GateApi) -> None:
    service = await gate_api.onboard()
    gate_api.seed_graded(service["id"], correct=10, incorrect=10)
    await gate_api.login("ops", "team-a")

    response = await gate_api.switch(service["key"], "ASSIST", REASON)

    assert response.status_code == 200, response.text
    body = response.json()
    assert body["postingMode"] == "ASSIST"
    assert body["version"] == service["version"] + 1
    assert response.headers["etag"] == f'"{body["version"]}"'
    assert gate_api.mode(service["id"]) == "ASSIST"
    (event,) = gate_api.audit(service["id"], "POSTING_MODE_CHANGED")
    assert event["actor"] == "alice"
    assert event["actor_role"] == "OPERATOR"
    assert event["before"]["posting_mode"] == "SHADOW"
    after = event["after"]
    assert after["posting_mode"] == "ASSIST"
    assert after["reason"] == REASON
    assert after["basis"] == "GATE"
    assert after.get("waiver_id") is None
    assert after["gate"]["graded_count"] == 20
    assert Decimal(str(after["gate"]["top1_accuracy"])) == Decimal("0.5")
    assert Decimal(str(after["gate"]["required_top1_accuracy"])) == Decimal("0.5")
    assert after["gate"]["lookback_days"] == 90
    assert not gate_api.audit(service["id"], "POSTING_MODE_CHANGE_REFUSED")


@pytest.mark.parametrize("reason", [None, "", "  ", "ok"])
async def test_a_reason_is_required(gate_api: GateApi, reason: str | None) -> None:
    service = await gate_api.onboard()
    gate_api.seed_graded(service["id"], correct=20)
    await gate_api.login("ops", "team-a")

    response = await gate_api.switch(service["key"], "ASSIST", reason)

    assert response.status_code == 422, response.text
    assert gate_api.mode(service["id"]) == "SHADOW"
    assert not gate_api.audit(service["id"], "POSTING_MODE_CHANGED", "POSTING_MODE_CHANGE_REFUSED")


async def test_assist_to_shadow_is_always_applied(gate_api: GateApi) -> None:
    service = await gate_api.onboard()
    ids = gate_api.seed_graded(service["id"], correct=20)
    await gate_api.login("ops", "team-a")
    assert (await gate_api.switch(service["key"], "ASSIST", REASON)).status_code == 200
    # Accuracy falls to 0 %: the newer verdicts replace the earlier ones.
    with gate_api.postgres.connect() as conn:
        conn.execute(
            "INSERT INTO roottrail.grade (id, investigation_id, verdict, actual_root_cause, "
            "grader, channel, created_at) SELECT gen_random_uuid(), i, 'WRONG', 'other', "
            "'grader', 'WEB', now() FROM unnest(%s::uuid[]) AS i",
            (ids,),
        )

    response = await gate_api.switch(service["key"], "SHADOW", "Back to shadow for review")

    assert response.status_code == 200, response.text
    assert response.json()["postingMode"] == "SHADOW"
    changes = gate_api.audit(service["id"], "POSTING_MODE_CHANGED")
    assert [(c["before"]["posting_mode"], c["after"]["posting_mode"]) for c in changes] == [
        ("SHADOW", "ASSIST"),
        ("ASSIST", "SHADOW"),
    ]
    assert changes[1]["after"]["reason"] == "Back to shadow for review"
    assert changes[1]["after"]["basis"] == "OPERATOR"
    gate = (await gate_api.client.get(f"/api/v1/services/{service['key']}/assist-gate")).json()
    assert gate["top1Accuracy"] == 0.0
    assert gate["met"] is False


async def test_requesting_the_current_mode_changes_nothing(gate_api: GateApi) -> None:
    service = await gate_api.onboard()
    await gate_api.login("ops", "team-a")

    response = await gate_api.switch(service["key"], "SHADOW", REASON)

    assert response.status_code == 200
    assert response.json()["version"] == service["version"]
    assert not gate_api.audit(service["id"], "POSTING_MODE_CHANGED")


async def test_assist_gate_endpoint_matches_the_kpi_figures(
    gate_api: GateApi, app_engine: Any
) -> None:
    service = await gate_api.onboard()
    gate_api.seed_graded(service["id"], correct=7, incorrect=5)
    await gate_api.login("team-a", subject="viewer")

    response = await gate_api.client.get(f"/api/v1/services/{service['key']}/assist-gate")

    assert response.status_code == 200, response.text
    kpi = await KpiQueries(app_engine).shadow_accuracy(
        uuid.UUID(service["id"]), 90, datetime.now(UTC)
    )
    assert kpi.top1_accuracy is not None
    assert without_time(response.json()) == expected_gate(float(kpi.top1_accuracy), 12)
    assert kpi.graded_count == 12


async def test_assist_gate_without_grades(gate_api: GateApi) -> None:
    service = await gate_api.onboard()
    await gate_api.login("security", subject="auditor")

    response = await gate_api.client.get(f"/api/v1/services/{service['key']}/assist-gate")

    assert response.status_code == 200
    assert without_time(response.json()) == expected_gate(None, 0)


async def test_access(gate_api: GateApi) -> None:
    service = await gate_api.onboard()
    gate_api.seed_graded(service["id"], correct=20)
    key = service["key"]

    await gate_api.login("ops", "team-b", subject="bob")
    assert (await gate_api.switch(key, "ASSIST", REASON)).status_code == 404
    assert (await gate_api.client.get(f"/api/v1/services/{key}/assist-gate")).status_code == 404
    await gate_api.login("security", subject="carol")
    assert (await gate_api.switch(key, "ASSIST", REASON)).status_code == 403
    await gate_api.login("team-a", subject="dave")
    assert (await gate_api.switch(key, "ASSIST", REASON)).status_code == 403
    await gate_api.login("ops", "team-a")
    unknown = await gate_api.switch("pm-does-not-exist", "ASSIST", REASON)
    assert unknown.status_code == 404
    response = await gate_api.client.put(
        f"/api/v1/services/{key}/posting-mode", json={"mode": "ASSIST", "reason": REASON}
    )
    assert response.status_code == 403, "state-changing calls need the CSRF header"
    assert gate_api.mode(service["id"]) == "SHADOW"
    assert not gate_api.audit(service["id"], "POSTING_MODE_CHANGED", "POSTING_MODE_CHANGE_REFUSED")


async def test_an_unknown_mode_is_a_bad_request(gate_api: GateApi) -> None:
    service = await gate_api.onboard()
    await gate_api.login("ops", "team-a")
    assert (await gate_api.switch(service["key"], "AUTONOMOUS", REASON)).status_code == 400


@pytest.mark.parametrize(
    ("gate", "message"),
    [
        ({"min_top1_accuracy": "0.49"}, "min-top1-accuracy"),
        ({"min_graded": 19}, "min-graded"),
    ],
)
def test_startup_rejects_a_lowered_gate_in_pilot(gate: dict[str, Any], message: str) -> None:
    settings = Settings.model_validate(
        {
            "ROOTTRAIL_PROFILE": "pilot",
            "security": {"platform_operator_group": "platform-sre"},
            "intake": {"trusted_proxy_cidrs": ["10.42.0.0/16"]},
            "posting_mode": {"assist_gate": gate},
        }
    )
    with pytest.raises(SafetyConfigError, match=message):
        build_resources(settings)


@pytest.mark.parametrize("profile", ["local", "test"])
def test_dev_profiles_may_lower_the_gate(profile: str) -> None:
    from roottrail_app.config.safety_config_validator import SafetyConfigValidator

    settings = Settings.model_validate(
        {
            "ROOTTRAIL_PROFILE": profile,
            "posting_mode": {"assist_gate": {"min_top1_accuracy": "0.1", "min_graded": 1}},
        }
    )
    assert SafetyConfigValidator(settings).violations() == []
