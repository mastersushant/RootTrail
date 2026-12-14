"""T119: `SafetyConfigValidator` rejects unsafe settings at start-up, reporting every violation."""

from collections.abc import Mapping
from datetime import timedelta
from decimal import Decimal
from typing import Any

import pytest
from pydantic import BaseModel, ValidationError

from roottrail_app.config import Profile, Settings
from roottrail_app.config.safety_config_validator import (
    SafetyConfigError,
    SafetyConfigValidator,
    SafetyViolation,
    is_valid_cron,
)
from roottrail_domain.model import BudgetLimits

PILOT_ACCESS: Mapping[str, Any] = {
    "security": {"platform_operator_group": "platform-sre"},
    "intake": {"trusted_proxy_cidrs": ["10.42.0.0/16"]},
    "mcp": {"audiences": ["roottrail-mcp"]},
}
"""The pilot access settings without a default (security review M1, M4; T181 /mcp audience)."""


def settings(profile: Profile = Profile.PILOT, **extra: Any) -> Settings:
    base: dict[str, Any] = {"ROOTTRAIL_PROFILE": profile.value}
    if profile is Profile.PILOT:
        base.update(PILOT_ACCESS)
    return Settings.model_validate({**base, **extra})


def changed[M: BaseModel](model: M, **updates: Any) -> M:
    """A copy with `updates` applied without validation (as a bypassed model would be)."""
    return model.model_copy(update=updates)


def nested(base: Settings, path: str, value: object) -> Settings:
    """`base` with the dotted field `path` (e.g. `posting_mode.assist_gate.min_graded`) set."""
    head, _, rest = path.partition(".")
    if not rest:
        return changed(base, **{head: value})
    return changed(base, **{head: _nested_model(getattr(base, head), rest, value)})


def _nested_model(model: BaseModel, path: str, value: object) -> BaseModel:
    head, _, rest = path.partition(".")
    if not rest:
        return changed(model, **{head: value})
    return changed(model, **{head: _nested_model(getattr(model, head), rest, value)})


def keys(violations: list[SafetyViolation]) -> set[str]:
    return {violation.key for violation in violations}


@pytest.mark.parametrize("profile", list(Profile))
def test_defaults_are_valid(profile: Profile) -> None:
    validator = SafetyConfigValidator(settings(profile))
    assert validator.violations() == []
    validator.validate()


BAD_VALUES: Mapping[str, tuple[str, object]] = {
    "staleness at 10 s": ("kill_switch.max_staleness", timedelta(seconds=10)),
    "staleness at the poll interval": ("kill_switch.max_staleness", timedelta(seconds=2)),
    "confidence cap 0.5": ("pipeline.unverified_confidence_cap", Decimal("0.5")),
    "confidence cap negative": ("pipeline.unverified_confidence_cap", Decimal("-0.01")),
    "one approver group": ("benchmark.waiver.approver_groups", ("tech-lead",)),
    "same approver group twice": (
        "benchmark.waiver.approver_groups",
        ("tech-lead", "tech-lead"),
    ),
    "blank approver group": ("benchmark.waiver.approver_groups", ("tech-lead", " ")),
    "no approver groups": ("benchmark.waiver.approver_groups", ()),
    "audit days below a year": ("retention.audit_days", 364),
    "min-top1-accuracy below 0.50": (
        "posting_mode.assist_gate.min_top1_accuracy",
        Decimal("0.49"),
    ),
    "min-top1-accuracy above 1": ("posting_mode.assist_gate.min_top1_accuracy", Decimal("1.01")),
    "min-graded below 20": ("posting_mode.assist_gate.min_graded", 19),
    "min-graded above 1000": ("posting_mode.assist_gate.min_graded", 1001),
    "lookback below 7 days": ("posting_mode.assist_gate.lookback_days", 6),
    "lookback above 365 days": ("posting_mode.assist_gate.lookback_days", 366),
    "waiver validity 0": ("posting_mode.assist_gate.waiver.validity_days", 0),
    "waiver validity 366": ("posting_mode.assist_gate.waiver.validity_days", 366),
    "pending timeout 0": ("posting_mode.assist_gate.waiver.pending_timeout_days", 0),
    "pending timeout 31": ("posting_mode.assist_gate.waiver.pending_timeout_days", 31),
    "mcp timeout 0": ("worker_call.mcp_timeout", timedelta(0)),
    "mcp timeout 301 s": ("worker_call.mcp_timeout", timedelta(seconds=301)),
    "slots 0": ("worker_call.slots", 0),
    "slots 33": ("worker_call.slots", 33),
    "retention hours 0": ("worker_call.retention_hours", 0),
    "retention hours 169": ("worker_call.retention_hours", 169),
    "content audit bad cron": ("content_audit.schedule", "every month"),
    "content audit cron out of range": ("content_audit.schedule", "0 25 1 * *"),
    "sample size 9": ("content_audit.sample_size", 9),
    "sample size 10001": ("content_audit.sample_size", 10_001),
    "storm window 0": ("kpi.storm.window", timedelta(0)),
    "storm min notifications 0": ("kpi.storm.min_notifications", 0),
    "verifier reserve 0 s": ("budget.verifier_reserve_seconds", 0),
    "verifier reserve 0 tokens": ("budget.verifier_reserve_tokens", 0),
}

DOC_KEYS: Mapping[str, str] = {
    "kill_switch.max_staleness": "roottrail.kill-switch.max-staleness",
    "pipeline.unverified_confidence_cap": "roottrail.verification.unverified-confidence-cap",
    "benchmark.waiver.approver_groups": "roottrail.benchmark.waiver.approver-groups",
    "retention.audit_days": "roottrail.retention.audit-days",
    "posting_mode.assist_gate.min_top1_accuracy": (
        "roottrail.posting-mode.assist-gate.min-top1-accuracy"
    ),
    "posting_mode.assist_gate.min_graded": "roottrail.posting-mode.assist-gate.min-graded",
    "posting_mode.assist_gate.lookback_days": "roottrail.posting-mode.assist-gate.lookback-days",
    "posting_mode.assist_gate.waiver.validity_days": (
        "roottrail.posting-mode.assist-gate.waiver.validity-days"
    ),
    "posting_mode.assist_gate.waiver.pending_timeout_days": (
        "roottrail.posting-mode.assist-gate.waiver.pending-timeout-days"
    ),
    "worker_call.mcp_timeout": "roottrail.worker-call.mcp-timeout",
    "worker_call.slots": "roottrail.worker-call.slots",
    "worker_call.retention_hours": "roottrail.worker-call.retention-hours",
    "content_audit.schedule": "roottrail.content-audit.schedule",
    "content_audit.sample_size": "roottrail.content-audit.sample-size",
    "kpi.storm.window": "roottrail.kpi.storm.window",
    "kpi.storm.min_notifications": "roottrail.kpi.storm.min-notifications",
    "budget.verifier_reserve_seconds": "roottrail.budget.verifier-reserve.seconds",
    "budget.verifier_reserve_tokens": "roottrail.budget.verifier-reserve.tokens",
}


@pytest.mark.parametrize(("path", "value"), BAD_VALUES.values(), ids=list(BAD_VALUES))
def test_unsafe_value_is_rejected_with_its_key(path: str, value: object) -> None:
    validator = SafetyConfigValidator(nested(settings(), path, value))
    assert DOC_KEYS[path] in keys(validator.violations())
    with pytest.raises(SafetyConfigError) as raised:
        validator.validate()
    assert DOC_KEYS[path] in str(raised.value)


@pytest.mark.parametrize("profile", [Profile.LOCAL, Profile.TEST])
def test_dev_profiles_may_lower_the_assist_gate(profile: Profile) -> None:
    base = nested(settings(profile), "posting_mode.assist_gate.min_top1_accuracy", Decimal("0.1"))
    base = nested(base, "posting_mode.assist_gate.min_graded", 1)
    assert SafetyConfigValidator(base).violations() == []


@pytest.mark.parametrize("profile", [Profile.LOCAL, Profile.TEST])
def test_dev_profiles_keep_the_full_assist_gate_ranges(profile: Profile) -> None:
    base = nested(settings(profile), "posting_mode.assist_gate.min_top1_accuracy", Decimal("1.5"))
    base = nested(base, "posting_mode.assist_gate.min_graded", 0)
    assert keys(SafetyConfigValidator(base).violations()) == {
        "roottrail.posting-mode.assist-gate.min-top1-accuracy",
        "roottrail.posting-mode.assist-gate.min-graded",
    }


def test_every_violation_is_reported_at_once() -> None:
    base = nested(settings(), "retention.audit_days", 30)
    base = nested(base, "worker_call.slots", 0)
    with pytest.raises(SafetyConfigError) as raised:
        SafetyConfigValidator(base).validate()
    assert keys(list(raised.value.violations)) == {
        "roottrail.retention.audit-days",
        "roottrail.worker-call.slots",
    }


def test_rules_are_extensible() -> None:
    def no_local(config: Settings) -> list[SafetyViolation]:
        if config.profile is Profile.LOCAL:
            return [SafetyViolation("ROOTTRAIL_PROFILE", "local is not allowed here")]
        return []

    validator = SafetyConfigValidator(
        settings(Profile.LOCAL), rules=(*SafetyConfigValidator.DEFAULT_RULES, no_local)
    )
    assert keys(validator.violations()) == {"ROOTTRAIL_PROFILE"}


def test_settings_reject_a_configured_budget_minimum(monkeypatch: pytest.MonkeyPatch) -> None:
    # roottrail.budget.minimum.* is derived from the reserves, never configured (T119).
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "pilot")
    monkeypatch.setenv("ROOTTRAIL__BUDGET__MINIMUM_SECONDS", "10")
    with pytest.raises(ValidationError):
        Settings()  # pyright: ignore[reportCallIssue]


def test_governance_settings_come_from_the_environment(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ROOTTRAIL_PROFILE", "pilot")
    monkeypatch.setenv("ROOTTRAIL__BENCHMARK__WAIVER__APPROVER_GROUPS", '["sre-leads","po"]')
    monkeypatch.setenv("ROOTTRAIL__POSTING_MODE__ASSIST_GATE__MIN_GRADED", "40")
    monkeypatch.setenv("ROOTTRAIL__POSTING_MODE__ASSIST_GATE__WAIVER__VALIDITY_DAYS", "30")
    monkeypatch.setenv("ROOTTRAIL__RETENTION__AUDIT_DAYS", "400")
    monkeypatch.setenv("ROOTTRAIL__CONTENT_AUDIT__SCHEDULE", "0 4 1 * *")
    monkeypatch.setenv("ROOTTRAIL__KPI__STORM__WINDOW", "PT10M")
    monkeypatch.setenv("ROOTTRAIL__KILL_SWITCH__MAX_STALENESS", "PT6S")
    monkeypatch.setenv("ROOTTRAIL__SECURITY__PLATFORM_OPERATOR_GROUP", "platform-sre")
    monkeypatch.setenv("ROOTTRAIL__INTAKE__TRUSTED_PROXY_CIDRS", '["10.42.0.0/16"]')
    monkeypatch.setenv("ROOTTRAIL__MCP__AUDIENCES", '["roottrail-mcp"]')
    config = Settings()  # pyright: ignore[reportCallIssue]
    assert config.benchmark.waiver.approver_groups == ("sre-leads", "po")
    assert config.posting_mode.assist_gate.min_graded == 40
    assert config.posting_mode.assist_gate.waiver.validity_days == 30
    assert config.retention.audit_days == 400
    assert config.kpi.storm.window == timedelta(minutes=10)
    assert config.kill_switch.max_staleness == timedelta(seconds=6)
    SafetyConfigValidator(config).validate()


def budget(wall_clock_s: int = 480, max_tokens: int = 30_000, tool_calls: int = 40) -> BudgetLimits:
    return BudgetLimits(
        wall_clock_s=wall_clock_s, max_tokens=max_tokens, max_tool_calls=tool_calls, max_rounds=3
    )


def test_enabled_service_budgets_must_cover_the_reserves() -> None:
    validator = SafetyConfigValidator(settings())
    assert validator.service_budget_violations([("payments", budget())]) == []
    violations = validator.service_budget_violations(
        [("payments", budget()), ("checkout", budget(max_tokens=29_999))]
    )
    assert [v.key for v in violations] == ["roottrail.budget.verifier-reserve"]
    assert "checkout" in violations[0].message
    assert "30000" in violations[0].message


def test_raised_reserves_reject_existing_service_budgets() -> None:
    validator = SafetyConfigValidator(nested(settings(), "budget.verifier_reserve_seconds", 400))
    violations = validator.service_budget_violations([("payments", budget())])
    assert len(violations) == 1
    assert "budget_wall_clock_s" in violations[0].message


@pytest.mark.parametrize(
    "expression",
    ["0 4 1 * *", "*/15 * * * *", "0 2 * * 1-5", "0 0 1 jan,jul *", "30 3 * * sun", "0 0 * * 7"],
)
def test_valid_cron_expressions(expression: str) -> None:
    assert is_valid_cron(expression)


@pytest.mark.parametrize(
    "expression",
    [
        "",
        "0 4 1 *",
        "0 4 1 * * *",
        "60 * * * *",
        "* 24 * * *",
        "* * 0 * *",
        "* * * 13 *",
        "* * * * 8",
        "*/0 * * * *",
        "5-1 * * * *",
        "@monthly",
        "a b c d e",
    ],
)
def test_invalid_cron_expressions(expression: str) -> None:
    assert not is_valid_cron(expression)


# --- Pilot access rules (security review M1, M3, M4) ------------------------------------------


def test_pilot_needs_a_platform_operator_group() -> None:
    for group in (None, "", "  "):
        base = nested(settings(), "security.platform_operator_group", group)
        assert keys(SafetyConfigValidator(base).violations()) == {
            "roottrail.security.platform-operator-group"
        }
    assert SafetyConfigValidator(settings(Profile.LOCAL)).violations() == []


def test_pilot_mcp_needs_an_access_token_audience() -> None:
    """T181: with no audience /mcp would accept the BFF client id, the ID tokens' audience."""
    for audiences in ([], ["", " "]):
        base = nested(settings(), "mcp.audiences", tuple(audiences))
        assert keys(SafetyConfigValidator(base).violations()) == {"roottrail.mcp.audiences"}
    disabled = nested(nested(settings(), "mcp.audiences", ()), "mcp.enabled", value=False)
    assert SafetyConfigValidator(disabled).violations() == []
    assert SafetyConfigValidator(settings(Profile.LOCAL)).violations() == []
    assert SafetyConfigValidator(settings(Profile.TEST)).violations() == []


def test_pilot_alert_sources_need_narrow_cidrs_and_a_service_list() -> None:
    sources = {
        "open-v4": {"type": "ALERTMANAGER", "allowed_cidrs": ["0.0.0.0/0"], "services": ["pay"]},
        "open-v6": {"type": "GRAFANA", "allowed_cidrs": ["::/0"], "services": ["pay"]},
        "all-services": {"type": "GRAFANA", "allowed_cidrs": ["10.0.0.0/8"]},
        "fine": {"type": "ALERTMANAGER", "allowed_cidrs": ["10.0.0.0/8"], "services": ["pay"]},
    }
    violations = SafetyConfigValidator(settings(alert_sources=sources)).violations()
    assert keys(violations) == {
        "roottrail.alert-sources.open-v4.allowed-cidrs",
        "roottrail.alert-sources.open-v6.allowed-cidrs",
        "roottrail.alert-sources.all-services.services",
    }


def test_pilot_needs_trusted_proxy_cidrs_when_forwarded_for_is_read() -> None:
    base = nested(settings(), "intake.trusted_proxy_cidrs", ())
    assert keys(SafetyConfigValidator(base).violations()) == {
        "roottrail.intake.trusted-proxy-cidrs"
    }
    no_proxy = nested(base, "intake.trusted_proxy_hops", 0)
    assert SafetyConfigValidator(no_proxy).violations() == []


def test_pilot_refuses_the_username_email_identity_fallback() -> None:
    path = "mattermost.identity.allow_username_email_fallback"
    base = nested(settings(), path, value=True)
    assert keys(SafetyConfigValidator(base).violations()) == {
        "roottrail.mattermost.identity.allow-username-email-fallback"
    }
    local = nested(settings(Profile.LOCAL), path, value=True)
    assert SafetyConfigValidator(local).violations() == []
