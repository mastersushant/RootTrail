"""Start-up validation of the safety configuration (T119; FR-017, FR-035, FR-037, FR-044, FR-045).

`roottrail-api` and `roottrail-worker` both run `SafetyConfigValidator(settings).validate()` before
they build anything, and `validate_service_budgets(engine)` once the schema is confirmed at head.
A violation stops the process with every broken rule listed (`SafetyConfigError`), named by its
documented `roottrail.*` key (data-model.md "Deployment configuration defaults").

Several rules repeat a field constraint of the settings models (kill-switch staleness, confidence
cap, worker-call limits): the validator is the single place where the whole safety configuration
is checked, so it does not rely on every model keeping its constraints.

Extending: a rule is any `Callable[[Settings], Iterable[SafetyViolation]]`; add it to
`DEFAULT_RULES` (or pass `rules=` for a one-off check).
"""

import ipaddress
import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from decimal import Decimal
from typing import ClassVar, Final

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine

from roottrail_app.config.settings import Profile, Settings
from roottrail_domain.model import BudgetLimits

__all__ = [
    "SafetyConfigError",
    "SafetyConfigValidator",
    "SafetyRule",
    "SafetyViolation",
    "is_valid_cron",
]


@dataclass(frozen=True, slots=True)
class SafetyViolation:
    key: str
    """The documented setting, e.g. `roottrail.kill-switch.max-staleness`."""
    message: str

    def __str__(self) -> str:
        return f"{self.key}: {self.message}"


class SafetyConfigError(ValueError):
    """The safety configuration is invalid; the process must not start."""

    def __init__(self, violations: Sequence[SafetyViolation]) -> None:
        self.violations: tuple[SafetyViolation, ...] = tuple(violations)
        lines = "\n".join(f"  - {violation}" for violation in self.violations)
        super().__init__(f"unsafe configuration, refusing to start:\n{lines}")


SafetyRule = Callable[[Settings], Iterable[SafetyViolation]]

# --- Limits (data-model.md "Deployment configuration defaults") ---------------------------------

FR017_STALENESS_LIMIT: Final = timedelta(seconds=10)
CONFIDENCE_CAP_MAX: Final = Decimal("0.49")
AUDIT_DAYS_MIN: Final = 365
ASSIST_MIN_TOP1_FLOOR: Final = Decimal("0.50")
ASSIST_MIN_GRADED_FLOOR: Final = 20
ASSIST_MIN_GRADED_MAX: Final = 1000
ASSIST_LOOKBACK_DAYS: Final = (7, 365)
WAIVER_VALIDITY_DAYS: Final = (1, 365)
WAIVER_PENDING_TIMEOUT_DAYS: Final = (1, 30)
MCP_TIMEOUT: Final = (timedelta(seconds=1), timedelta(seconds=300))
WORKER_CALL_SLOTS: Final = (1, 32)
WORKER_CALL_RETENTION_HOURS: Final = (1, 168)
CONTENT_AUDIT_SAMPLE_SIZE: Final = (10, 10_000)


def _outside[T: (int, Decimal, timedelta)](value: T, bounds: tuple[T, T]) -> bool:
    low, high = bounds
    return not low <= value <= high


# --- Rules --------------------------------------------------------------------------------------


def kill_switch_rule(settings: Settings) -> Iterable[SafetyViolation]:
    ks = settings.kill_switch
    if not ks.poll_interval < ks.max_staleness < FR017_STALENESS_LIMIT:
        yield SafetyViolation(
            "roottrail.kill-switch.max-staleness",
            f"{ks.max_staleness.total_seconds():g} s must be above the poll interval "
            f"({ks.poll_interval.total_seconds():g} s) and below 10 s (FR-017)",
        )


def confidence_cap_rule(settings: Settings) -> Iterable[SafetyViolation]:
    cap = settings.pipeline.unverified_confidence_cap
    if not Decimal(0) <= cap <= CONFIDENCE_CAP_MAX:
        yield SafetyViolation(
            "roottrail.verification.unverified-confidence-cap",
            f"{cap} must be within 0.0-0.49 (below the MEDIUM band, FR-037)",
        )


def budget_reserve_rule(settings: Settings) -> Iterable[SafetyViolation]:
    budget = settings.budget
    for key, value in (
        ("roottrail.budget.verifier-reserve.seconds", budget.verifier_reserve_seconds),
        ("roottrail.budget.verifier-reserve.tokens", budget.verifier_reserve_tokens),
        ("roottrail.budget.verifier-reserve.tool-calls", budget.verifier_reserve_tool_calls),
        ("roottrail.budget.report-reserve.seconds", budget.report_reserve_seconds),
        ("roottrail.budget.report-reserve.tokens", budget.report_reserve_tokens),
    ):
        if value <= 0:
            yield SafetyViolation(key, f"{value} must be above 0")


def approver_groups_rule(settings: Settings) -> Iterable[SafetyViolation]:
    groups = settings.benchmark.waiver.approver_groups
    stripped = [group.strip() for group in groups]
    if len(groups) != 2 or any(not group for group in stripped) or len(set(stripped)) != 2:
        yield SafetyViolation(
            "roottrail.benchmark.waiver.approver-groups",
            f"{list(groups)} must be exactly two distinct, non-empty SSO groups "
            "(FR-042, FR-045, Principle IV)",
        )


def audit_retention_rule(settings: Settings) -> Iterable[SafetyViolation]:
    days = settings.retention.audit_days
    if days < AUDIT_DAYS_MIN:
        yield SafetyViolation(
            "roottrail.retention.audit-days",
            f"{days} must be at least {AUDIT_DAYS_MIN} (FR-035)",
        )


def assist_gate_rule(settings: Settings) -> Iterable[SafetyViolation]:
    gate = settings.posting_mode.assist_gate
    dev = settings.profile.allows_dev_overrides
    top1_floor = Decimal(0) if dev else ASSIST_MIN_TOP1_FLOOR
    if _outside(gate.min_top1_accuracy, (top1_floor, Decimal(1))):
        yield SafetyViolation(
            "roottrail.posting-mode.assist-gate.min-top1-accuracy",
            f"{gate.min_top1_accuracy} must be within {top1_floor}-1.00 (FR-044; below 0.50 only "
            "with ROOTTRAIL_PROFILE local or test)",
        )
    graded_floor = 1 if dev else ASSIST_MIN_GRADED_FLOOR
    if _outside(gate.min_graded, (graded_floor, ASSIST_MIN_GRADED_MAX)):
        yield SafetyViolation(
            "roottrail.posting-mode.assist-gate.min-graded",
            f"{gate.min_graded} must be within {graded_floor}-{ASSIST_MIN_GRADED_MAX} (FR-044; "
            "below 20 only with ROOTTRAIL_PROFILE local or test)",
        )
    if _outside(gate.lookback_days, ASSIST_LOOKBACK_DAYS):
        yield SafetyViolation(
            "roottrail.posting-mode.assist-gate.lookback-days",
            f"{gate.lookback_days} must be within 7-365 (FR-044)",
        )
    if _outside(gate.waiver.validity_days, WAIVER_VALIDITY_DAYS):
        yield SafetyViolation(
            "roottrail.posting-mode.assist-gate.waiver.validity-days",
            f"{gate.waiver.validity_days} must be within 1-365 (FR-045)",
        )
    if _outside(gate.waiver.pending_timeout_days, WAIVER_PENDING_TIMEOUT_DAYS):
        yield SafetyViolation(
            "roottrail.posting-mode.assist-gate.waiver.pending-timeout-days",
            f"{gate.waiver.pending_timeout_days} must be within 1-30 (FR-045)",
        )


def worker_call_rule(settings: Settings) -> Iterable[SafetyViolation]:
    wc = settings.worker_call
    if _outside(wc.mcp_timeout, MCP_TIMEOUT):
        yield SafetyViolation(
            "roottrail.worker-call.mcp-timeout",
            f"{wc.mcp_timeout.total_seconds():g} s must be within 1-300 s (plan P15)",
        )
    if _outside(wc.slots, WORKER_CALL_SLOTS):
        yield SafetyViolation("roottrail.worker-call.slots", f"{wc.slots} must be within 1-32")
    if _outside(wc.retention_hours, WORKER_CALL_RETENTION_HOURS):
        yield SafetyViolation(
            "roottrail.worker-call.retention-hours", f"{wc.retention_hours} must be within 1-168"
        )


def content_audit_rule(settings: Settings) -> Iterable[SafetyViolation]:
    audit = settings.content_audit
    if not is_valid_cron(audit.schedule):
        yield SafetyViolation(
            "roottrail.content-audit.schedule",
            f"{audit.schedule!r} is not a valid five-field cron expression (plan P16)",
        )
    if _outside(audit.sample_size, CONTENT_AUDIT_SAMPLE_SIZE):
        yield SafetyViolation(
            "roottrail.content-audit.sample-size",
            f"{audit.sample_size} must be within 10-10000 (plan P16)",
        )


def kpi_storm_rule(settings: Settings) -> Iterable[SafetyViolation]:
    storm = settings.kpi.storm
    if storm.window <= timedelta(0):
        yield SafetyViolation("roottrail.kpi.storm.window", "must be above 0 (SC-009)")
    if storm.min_notifications <= 0:
        yield SafetyViolation(
            "roottrail.kpi.storm.min-notifications",
            f"{storm.min_notifications} must be above 0 (SC-009)",
        )


# --- Pilot access rules (security review M1, M3, M4) ---------------------------------------------


def platform_operator_group_rule(settings: Settings) -> Iterable[SafetyViolation]:
    group = settings.security.platform_operator_group
    if settings.profile is Profile.PILOT and not (group and group.strip()):
        yield SafetyViolation(
            "roottrail.security.platform-operator-group",
            "must name the SSO group of the platform operators in pilot (global actions, the"
            " global kill switch and restricted service fields need it)",
        )


def mcp_audience_rule(settings: Settings) -> Iterable[SafetyViolation]:
    """`/mcp` accepts only access tokens issued for it: an empty audience list would fall back
    to the BFF client id, the audience of the login's ID tokens (T181)."""
    mcp = settings.mcp
    if (
        mcp.enabled
        and not settings.profile.allows_dev_overrides
        and not any(a.strip() for a in mcp.audiences)
    ):
        yield SafetyViolation(
            "roottrail.mcp.audiences",
            "must list the audience of the IdP access tokens issued for /mcp (or set"
            " roottrail.mcp.enabled to false)",
        )


def _any_address(cidr: str) -> bool:
    try:
        return ipaddress.ip_network(cidr, strict=False).prefixlen == 0
    except ValueError:  # pragma: no cover - checked by the settings model
        return False


def alert_source_rule(settings: Settings) -> Iterable[SafetyViolation]:
    if settings.profile is not Profile.PILOT:
        return
    for name, source in sorted(settings.alert_sources.items()):
        key = f"roottrail.alert-sources.{name}"
        wide = [c for c in source.allowed_cidrs or () if _any_address(c)]
        if wide:
            yield SafetyViolation(
                f"{key}.allowed-cidrs",
                f"{', '.join(wide)} admits every address; list the source's networks (FR-041)",
            )
        if not source.services:
            yield SafetyViolation(
                f"{key}.services",
                "must list the services this source may route to in pilot (an empty list means"
                " every service, so a leaked token could investigate any of them)",
            )


def trusted_proxy_rule(settings: Settings) -> Iterable[SafetyViolation]:
    intake = settings.intake
    if (
        settings.profile is Profile.PILOT
        and intake.trusted_proxy_hops > 0
        and not intake.trusted_proxy_cidrs
    ):
        yield SafetyViolation(
            "roottrail.intake.trusted-proxy-cidrs",
            "must list the Ingress controller networks when trusted-proxy-hops > 0 in pilot"
            " (X-Forwarded-For is trusted only from them)",
        )


def mattermost_identity_rule(settings: Settings) -> Iterable[SafetyViolation]:
    if (
        settings.profile is Profile.PILOT
        and settings.mattermost.identity.allow_username_email_fallback
    ):
        yield SafetyViolation(
            "roottrail.mattermost.identity.allow-username-email-fallback",
            "must be false in pilot: Mattermost users are matched by their SSO subject only",
        )


# --- Cron ---------------------------------------------------------------------------------------

_MONTHS: Final = (
    "jan",
    "feb",
    "mar",
    "apr",
    "may",
    "jun",
    "jul",
    "aug",
    "sep",
    "oct",
    "nov",
    "dec",
)
_DAYS: Final = ("sun", "mon", "tue", "wed", "thu", "fri", "sat")
_CRON_FIELDS: Final[tuple[tuple[int, int, dict[str, int]], ...]] = (
    (0, 59, {}),
    (0, 23, {}),
    (1, 31, {}),
    (1, 12, {name: i + 1 for i, name in enumerate(_MONTHS)}),
    (0, 7, {name: i for i, name in enumerate(_DAYS)}),
)
_ATOM: Final = re.compile(r"^[0-9a-z]+$")


def _cron_value(atom: str, low: int, high: int, names: dict[str, int]) -> int | None:
    if not _ATOM.fullmatch(atom):
        return None
    value = names.get(atom) if not atom.isdigit() else int(atom)
    return value if value is not None and low <= value <= high else None


def _cron_field_valid(field: str, low: int, high: int, names: dict[str, int]) -> bool:
    for part in field.lower().split(","):
        base, slash, step = part.partition("/")
        if slash and (not step.isdigit() or int(step) == 0):
            return False
        if base == "*":
            continue
        start, dash, end = base.partition("-")
        first = _cron_value(start, low, high, names)
        if first is None:
            return False
        if dash:
            last = _cron_value(end, low, high, names)
            if last is None or last < first:
                return False
        elif slash:
            return False
    return True


def is_valid_cron(expression: str) -> bool:
    """A standard five-field cron expression (Kubernetes CronJob syntax, no `@` macros)."""
    fields = expression.split()
    if len(fields) != len(_CRON_FIELDS):
        return False
    return all(
        _cron_field_valid(field, low, high, names)
        for field, (low, high, names) in zip(fields, _CRON_FIELDS, strict=True)
    )


# --- Validator ----------------------------------------------------------------------------------

_ENABLED_BUDGETS: Final = text(
    "SELECT key, budget_wall_clock_s, budget_max_tokens, budget_max_tool_calls, "
    "budget_max_rounds FROM roottrail.service WHERE enabled ORDER BY key"
)


class SafetyConfigValidator:
    DEFAULT_RULES: ClassVar[tuple[SafetyRule, ...]] = (
        kill_switch_rule,
        confidence_cap_rule,
        budget_reserve_rule,
        approver_groups_rule,
        audit_retention_rule,
        assist_gate_rule,
        worker_call_rule,
        content_audit_rule,
        kpi_storm_rule,
        platform_operator_group_rule,
        mcp_audience_rule,
        alert_source_rule,
        trusted_proxy_rule,
        mattermost_identity_rule,
    )

    def __init__(self, settings: Settings, *, rules: Sequence[SafetyRule] | None = None) -> None:
        self._settings = settings
        self._rules = tuple(rules) if rules is not None else self.DEFAULT_RULES

    def violations(self) -> list[SafetyViolation]:
        return [violation for rule in self._rules for violation in rule(self._settings)]

    def validate(self) -> None:
        """Raise `SafetyConfigError` listing every violated rule."""
        violations = self.violations()
        if violations:
            raise SafetyConfigError(violations)

    def service_budget_violations(
        self, budgets: Iterable[tuple[str, BudgetLimits]]
    ) -> list[SafetyViolation]:
        """Enabled services whose budget the configured reserves leave below the minimums
        (`roottrail.budget.minimum.*` is derived from the reserves, FR-016, FR-037)."""
        out: list[SafetyViolation] = []
        for key, limits in budgets:
            try:
                self._settings.budget.check_limits(limits)
            except ValueError as error:
                out.append(
                    SafetyViolation(
                        "roottrail.budget.verifier-reserve",
                        f"enabled service {key!r}: {error} with the configured reserves",
                    )
                )
        return out

    async def validate_service_budgets(self, engine: AsyncEngine) -> None:
        """Check every enabled service's budget against the reserves (after the schema check)."""
        async with engine.connect() as connection:
            rows = (await connection.execute(_ENABLED_BUDGETS)).all()
        budgets = [
            (
                str(row.key),
                BudgetLimits(
                    wall_clock_s=int(row.budget_wall_clock_s),
                    max_tokens=int(row.budget_max_tokens),
                    max_tool_calls=int(row.budget_max_tool_calls),
                    max_rounds=int(row.budget_max_rounds),
                ),
            )
            for row in rows
        ]
        violations = self.service_budget_violations(budgets)
        if violations:
            raise SafetyConfigError(violations)
