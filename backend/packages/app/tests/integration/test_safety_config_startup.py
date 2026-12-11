"""T119: start-up refuses reserves that leave an enabled service's budget below the minimums."""

import uuid

import pytest
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.config import Profile, Settings
from roottrail_app.config.safety_config_validator import SafetyConfigError, SafetyConfigValidator
from roottrail_app.testing.postgres import DbRole, RoottrailPostgres
from roottrail_safety.budget import BudgetSettings

pytestmark = pytest.mark.integration


def insert_service(postgres: RoottrailPostgres, *, wall_clock_s: int, enabled: bool) -> str:
    service_id = uuid.uuid4()
    key = f"budget-{service_id.hex[:8]}"
    with postgres.connect(DbRole.APP) as conn:
        conn.execute(
            "INSERT INTO roottrail.service (id, key, display_name, shadow_channel_ref, "
            "budget_wall_clock_s, budget_max_tokens, budget_max_tool_calls, owning_groups, "
            "enabled) VALUES (%s, %s, 'Budget', 'chan', %s, 30000, 40, %s, %s)",
            (service_id, key, wall_clock_s, ["team-a"], enabled),
        )
    return key


def settings_with(budget: BudgetSettings) -> Settings:
    base = Settings.model_validate({"ROOTTRAIL_PROFILE": Profile.TEST.value})
    return base.model_copy(update={"budget": budget})


async def test_enabled_service_below_the_reserves_stops_start_up(
    postgres: RoottrailPostgres, app_engine: AsyncEngine
) -> None:
    disabled = insert_service(postgres, wall_clock_s=200, enabled=False)
    enabled = insert_service(postgres, wall_clock_s=200, enabled=True)

    # Defaults: minimum 180 s, so a 200 s budget is fine.
    await SafetyConfigValidator(settings_with(BudgetSettings())).validate_service_budgets(
        app_engine
    )

    # Raising the verifier reserve to 120 s makes the minimum 210 s.
    raised = settings_with(BudgetSettings(verifier_reserve_seconds=120))
    with pytest.raises(SafetyConfigError) as error:
        await SafetyConfigValidator(raised).validate_service_budgets(app_engine)
    messages = [violation.message for violation in error.value.violations]
    assert any(enabled in message for message in messages)
    assert not any(disabled in message for message in messages)
