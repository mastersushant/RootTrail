"""T149b: the dual-approval assist-gate waiver (FR-045, US4-5, US4-6, US4-7, plan P14, P19).

For a service below the gate: approvals by the tech-lead and product-lead groups (two different
users, the caller's own subject and group) make a waiver `ACTIVE`, the operator's switch to ASSIST
is then applied with `basis=WAIVER`, and the worker's expiry task (run with a clock offset) expires
it and reverts the service to SHADOW unless the gate is met or a renewal is active; a half-approved
waiver is cancelled after the pending timeout. Uses the `gate_api` fixture of conftest.py (default
gate: 0.50 over 20 graded) with the waiver service added to its app.
"""

import uuid
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any, Final

import psycopg.rows
import pytest
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from roottrail_app.api.services import build_assist_gate_waivers
from roottrail_app.config import Settings
from roottrail_app.config.safety_config_validator import SafetyConfigValidator
from roottrail_app.jobs.assist_waiver_expiry import build_assist_waiver_expiry
from roottrail_domain.clock import OffsetClock
from roottrail_investigation.catalog.assist_waiver_expiry_task import ExpiryReport
from roottrail_safety.redaction import HmacPseudonymiser, PipelineRedactor

GateApi = Any  # the `gate_api` fixture of conftest.py (test modules cannot import it)

pytestmark = pytest.mark.integration

TECH: Final = "tech-lead"
PRODUCT: Final = "product-lead"
REASON: Final = "Low-volume service, reviewed RCAs by hand"
VALIDITY_DAYS: Final = 90
PENDING_DAYS: Final = 7


def waiver_settings(**gate: Any) -> Settings:
    return Settings.model_validate(
        {
            "ROOTTRAIL_PROFILE": "test",
            "benchmark": {"waiver": {"approver_groups": [TECH, PRODUCT]}},
            "posting_mode": {"assist_gate": gate},
        }
    )


@pytest.fixture
async def waiver_api(gate_api: GateApi, app_engine: AsyncEngine) -> GateApi:
    """`gate_api` with `POST .../waiver-approvals` and the stored waivers wired into its gate."""
    redactor = PipelineRedactor(HmacPseudonymiser(b"k" * 32))
    sessions = async_sessionmaker[AsyncSession](app_engine, expire_on_commit=False)
    app = gate_api.client._transport.app
    app.state.assist_gate_waivers = build_assist_gate_waivers(
        waiver_settings(), sessions, redactor, redactor, gate_api.posting_modes
    )
    app.state.security = _with_approvers(app.state.security)
    return gate_api


def _with_approvers(security: Any) -> Any:
    return replace(security, waiver_approver_groups=frozenset({TECH, PRODUCT}))


async def run_expiry(engine: AsyncEngine, offset: timedelta, **gate: Any) -> ExpiryReport:
    """The worker's expiry task with its clock (and gate) shifted by `offset`."""
    task = build_assist_waiver_expiry(
        waiver_settings(lookback_days=365, **gate),
        engine,
        PipelineRedactor(HmacPseudonymiser(b"k" * 32)),
        OffsetClock(offset),
    )
    return await task.run()


async def approve(api: GateApi, key: str, *groups: str, subject: str) -> Any:
    await api.login(*groups, subject=subject)
    return await api.client.post(
        f"/api/v1/services/{key}/assist-gate/waiver-approvals",
        json={"reason": REASON},
        headers=api.csrf,
    )


def waivers(api: GateApi, service_id: str) -> list[dict[str, Any]]:
    with api.postgres.connect() as conn, conn.cursor(row_factory=psycopg.rows.dict_row) as cur:
        cur.execute(
            "SELECT * FROM roottrail.assist_gate_waiver WHERE service_id = %s "
            "ORDER BY requested_at, id",
            (service_id,),
        )
        return list(cur.fetchall())


async def activate(api: GateApi, service: dict[str, Any]) -> dict[str, Any]:
    first = await approve(api, service["key"], TECH, subject=f"tina-{uuid.uuid4().hex[:6]}")
    assert first.status_code == 200, first.text
    second = await approve(api, service["key"], PRODUCT, subject=f"paul-{uuid.uuid4().hex[:6]}")
    assert second.status_code == 200, second.text
    return second.json()


async def switch_to_assist(api: GateApi, service: dict[str, Any]) -> Any:
    await api.login("ops", "team-a", subject="olga")
    return await api.switch(service["key"], "ASSIST", "Waiver approved for the pilot")


async def test_dual_approval_activates_a_waiver_that_allows_assist(waiver_api: GateApi) -> None:
    api = waiver_api
    service = await api.onboard()
    key, service_id = service["key"], service["id"]
    api.seed_graded(service_id, correct=1, incorrect=3)

    # Outside the approver groups: 403, nothing stored.
    assert (await approve(api, key, "ops", "team-a", subject="olga")).status_code == 403
    assert waivers(api, service_id) == []

    # First approval (tech lead): PENDING_APPROVAL with the caller's own subject and group.
    first = await approve(api, key, TECH, subject="tina")
    assert first.status_code == 200, first.text
    pending = first.json()
    assert pending["met"] is False
    assert pending["waiverActive"] is False
    assert pending["waiver"]["status"] == "PENDING_APPROVAL"
    assert [(a["subject"], a["group"]) for a in pending["waiver"]["approvals"]] == [("tina", TECH)]
    requested = datetime.fromisoformat(pending["waiver"]["requestedAt"])
    assert datetime.fromisoformat(pending["waiver"]["cancelsAt"]) == requested + timedelta(
        days=PENDING_DAYS
    )
    (row,) = waivers(api, service_id)
    assert row["status"] == "PENDING_APPROVAL"
    assert row["approvals"][0]["subject"] == "tina"
    assert row["approvals"][0]["group"] == TECH
    (approved,) = api.audit(service_id, "ASSIST_GATE_WAIVER_APPROVED")
    assert approved["actor"] == "tina"
    assert approved["after"]["activated"] is False
    assert approved["after"]["gate"]["graded_count"] == 4

    # Still below the gate without an ACTIVE waiver.
    assert (await switch_to_assist(api, service)).status_code == 409

    # The same user again, or a second tech lead: 409.
    assert (await approve(api, key, TECH, PRODUCT, subject="tina")).status_code == 409
    assert (await approve(api, key, TECH, subject="tom")).status_code == 409
    assert len(api.audit(service_id, "ASSIST_GATE_WAIVER_APPROVED")) == 1

    # Product lead, another user: ACTIVE until activation + validity-days, figures stored.
    second = await approve(api, key, PRODUCT, subject="paul")
    assert second.status_code == 200, second.text
    active = second.json()
    assert active["waiverActive"] is True
    waiver = active["waiver"]
    assert waiver["status"] == "ACTIVE"
    assert waiver["cancelsAt"] is None
    activated = datetime.fromisoformat(waiver["activatedAt"])
    assert datetime.fromisoformat(waiver["expiresAt"]) == activated + timedelta(days=VALIDITY_DAYS)
    assert waiver["gateFiguresAtActivation"]["gradedCount"] == 4
    assert waiver["gateFiguresAtActivation"]["top1Accuracy"] == 0.25
    (row,) = waivers(api, service_id)
    assert row["status"] == "ACTIVE"
    assert row["gate_figures"]["requiredGraded"] == 20
    last = api.audit(service_id, "ASSIST_GATE_WAIVER_APPROVED")[-1]
    assert (last["actor"], last["after"]["group"], last["after"]["activated"]) == (
        "paul",
        PRODUCT,
        True,
    )

    # The operator's switch now applies, with basis WAIVER, the waiver id and current figures.
    switched = await switch_to_assist(api, service)
    assert switched.status_code == 200, switched.text
    assert api.mode(service_id) == "ASSIST"
    change = api.audit(service_id, "POSTING_MODE_CHANGED")[-1]
    assert change["after"]["basis"] == "WAIVER"
    assert change["after"]["waiver_id"] == waiver["id"]
    assert change["after"]["gate"]["graded_count"] == 4

    # The gate stays visible with the live figures and the waiver; approvers may read any service.
    await api.login(TECH, subject="tina")
    gate = (await api.client.get(f"/api/v1/services/{key}/assist-gate")).json()
    assert (gate["met"], gate["waiverActive"], gate["gradedCount"]) == (False, True, 4)
    assert gate["top1Accuracy"] == 0.25
    assert gate["waiver"]["id"] == waiver["id"]
    await api.login("team-b", subject="vic")  # a viewer of another team still gets 404
    assert (await api.client.get(f"/api/v1/services/{key}/assist-gate")).status_code == 404


async def test_expiry_reverts_to_shadow_unless_the_gate_is_met(
    waiver_api: GateApi, app_engine: AsyncEngine
) -> None:
    api = waiver_api
    reverted, gate_met = await api.onboard(), await api.onboard()
    for service in (reverted, gate_met):
        waiver = (await activate(api, service))["waiver"]
        assert (await switch_to_assist(api, service)).status_code == 200
        service["waiver"] = waiver
    api.seed_graded(gate_met["id"], correct=1)  # meets the lenient gate of the run below

    report = await run_expiry(
        app_engine,
        timedelta(days=VALIDITY_DAYS, hours=1),
        min_top1_accuracy=Decimal("0.5"),
        min_graded=1,
    )

    assert report.expired[uuid.UUID(reverted["waiver"]["id"])] == "REVERTED_TO_SHADOW"
    assert report.expired[uuid.UUID(gate_met["waiver"]["id"])] == "GATE_MET"
    (row,) = waivers(api, reverted["id"])
    assert (row["status"], row["end_reason"]) == ("EXPIRED", "EXPIRED")
    (expired,) = api.audit(reverted["id"], "ASSIST_GATE_WAIVER_EXPIRED")
    assert expired["actor"] == "system"
    assert expired["after"]["outcome"] == "REVERTED_TO_SHADOW"
    assert api.mode(reverted["id"]) == "SHADOW"
    revert = api.audit(reverted["id"], "POSTING_MODE_CHANGED")[-1]
    assert revert["actor"] == "system"
    assert revert["before"]["posting_mode"] == "ASSIST"
    assert revert["after"]["posting_mode"] == "SHADOW"
    assert revert["after"]["reason"] == "ASSIST_GATE_WAIVER_EXPIRED"

    assert api.mode(gate_met["id"]) == "ASSIST"
    (kept,) = api.audit(gate_met["id"], "ASSIST_GATE_WAIVER_EXPIRED")
    assert kept["after"]["outcome"] == "GATE_MET"

    # Each waiver is handled once.
    again = await run_expiry(app_engine, timedelta(days=VALIDITY_DAYS, hours=1))
    assert uuid.UUID(reverted["waiver"]["id"]) not in again.expired


async def test_a_renewal_supersedes_the_active_waiver_and_keeps_assist(
    waiver_api: GateApi, app_engine: AsyncEngine
) -> None:
    api = waiver_api
    service = await api.onboard()
    old = (await activate(api, service))["waiver"]
    assert (await switch_to_assist(api, service)).status_code == 200

    renewal = await activate(api, service)

    assert renewal["waiver"]["id"] != old["id"]
    assert renewal["waiverActive"] is True
    rows = {str(r["id"]): r for r in waivers(api, service["id"])}
    assert rows[old["id"]]["status"] == "SUPERSEDED"
    assert rows[old["id"]]["end_reason"] == renewal["waiver"]["id"]
    assert api.audit(service["id"], "ASSIST_GATE_WAIVER_APPROVED")[-1]["after"]["renewed"] is True

    # The superseded waiver never expires again, and the renewal keeps the service in ASSIST.
    report = await run_expiry(app_engine, timedelta(days=VALIDITY_DAYS // 2))
    assert uuid.UUID(old["id"]) not in report.expired
    assert api.mode(service["id"]) == "ASSIST"


async def test_a_half_approved_waiver_is_cancelled_after_the_pending_timeout(
    waiver_api: GateApi, app_engine: AsyncEngine
) -> None:
    api = waiver_api
    service = await api.onboard()
    assert (await approve(api, service["key"], TECH, subject="tina")).status_code == 200

    early = await run_expiry(app_engine, timedelta(days=PENDING_DAYS - 1))
    (row,) = waivers(api, service["id"])
    assert row["status"] == "PENDING_APPROVAL"
    assert row["id"] not in early.cancelled

    report = await run_expiry(app_engine, timedelta(days=PENDING_DAYS, hours=1))

    (row,) = waivers(api, service["id"])
    assert row["id"] in report.cancelled
    assert (row["status"], row["end_reason"]) == ("CANCELLED", "PENDING_TIMEOUT")
    (cancelled,) = api.audit(service["id"], "ASSIST_GATE_WAIVER_CANCELLED")
    assert cancelled["actor"] == "system"
    assert (cancelled["after"]["approver"], cancelled["after"]["group"]) == ("tina", TECH)

    # A later product-lead approval starts a new waiver instead of completing the cancelled one.
    later = await approve(api, service["key"], PRODUCT, subject="paul")
    assert later.status_code == 200, later.text
    assert later.json()["waiver"]["status"] == "PENDING_APPROVAL"
    assert later.json()["waiver"]["id"] != str(row["id"])
    assert [r["status"] for r in waivers(api, service["id"])] == ["CANCELLED", "PENDING_APPROVAL"]


async def test_a_stale_pending_waiver_is_never_completed_by_an_approval(
    waiver_api: GateApi,
) -> None:
    """An approval after the timeout but before the task ran cancels the old waiver itself."""
    api = waiver_api
    service = await api.onboard()
    assert (await approve(api, service["key"], TECH, subject="tina")).status_code == 200
    with api.postgres.connect() as conn:  # the owner may backdate the test row
        conn.execute(
            "UPDATE roottrail.assist_gate_waiver SET requested_at = %s WHERE service_id = %s",
            (datetime.now(UTC) - timedelta(days=PENDING_DAYS, hours=1), service["id"]),
        )

    later = await approve(api, service["key"], PRODUCT, subject="paul")

    assert later.json()["waiver"]["status"] == "PENDING_APPROVAL"
    assert [r["status"] for r in waivers(api, service["id"])] == ["CANCELLED", "PENDING_APPROVAL"]
    assert len(api.audit(service["id"], "ASSIST_GATE_WAIVER_CANCELLED")) == 1


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("validity_days", 0),
        ("validity_days", 366),
        ("pending_timeout_days", 0),
        ("pending_timeout_days", 31),
    ],
)
def test_startup_rejects_waiver_limits_out_of_range(field: str, value: int) -> None:
    settings = waiver_settings(waiver={field: value})
    keys = {v.key for v in SafetyConfigValidator(settings).violations()}
    assert f"roottrail.posting-mode.assist-gate.waiver.{field.replace('_', '-')}" in keys
