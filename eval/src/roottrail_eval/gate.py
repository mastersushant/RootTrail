"""Baseline comparison and the regression waiver (research R17, constitution Principle IV).

A baseline ``eval/baselines/<suite>.json`` lists the gated metrics with their value, direction and
tolerance. A gated metric that is worse than ``value`` by more than ``tolerance`` (or missing) is a
regression. A regression fails the run unless ``eval/baselines/waivers/<release>.yaml`` exists,
validates against ``waiver.schema.json``, is approved by both a tech lead and a product lead (two
different people), has not expired, and waives every regressed metric with an accepted value that
the measured value still meets.
"""

import json
from datetime import date
from enum import StrEnum
from pathlib import Path
from typing import Any, Final, Literal

import jsonschema
import yaml
from pydantic import BaseModel, ConfigDict, Field

__all__ = [
    "BASELINES_ROOT",
    "Baseline",
    "GateResult",
    "GateStatus",
    "GatedMetric",
    "Regression",
    "Waiver",
    "compare",
    "evaluate_gate",
    "load_baseline",
    "load_waiver",
]

BASELINES_ROOT: Final = Path(__file__).resolve().parents[2] / "baselines"
WAIVER_SCHEMA: Final = "waiver.schema.json"


class _Frozen(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid")


class GatedMetric(_Frozen):
    value: float
    direction: Literal["higher", "lower"] = "higher"
    tolerance: float = Field(default=0.0, ge=0.0)


class Baseline(_Frozen):
    suite: str
    release: str
    metrics: dict[str, GatedMetric]


class Regression(_Frozen):
    metric: str
    baseline: float
    measured: float | None
    direction: Literal["higher", "lower"]
    tolerance: float


class Approver(_Frozen):
    role: Literal["tech_lead", "product_lead"]
    name: str = Field(min_length=1)


class WaivedMetric(_Frozen):
    metric: str
    accepted_value: float


class Waiver(_Frozen):
    release: str
    reason: str = Field(min_length=10)
    approvers: tuple[Approver, ...]
    waived_metrics: tuple[WaivedMetric, ...]
    expires: date


class GateStatus(StrEnum):
    PASSED = "PASSED"
    WAIVED = "WAIVED"
    FAILED = "FAILED"
    NO_BASELINE = "NO_BASELINE"


class GateResult(_Frozen):
    status: GateStatus
    regressions: tuple[Regression, ...] = ()
    waiver: dict[str, Any] | None = None
    """The waiver as read, copied into the report."""
    waiver_problems: tuple[str, ...] = ()


def load_baseline(path: Path) -> Baseline | None:
    if not path.is_file():
        return None
    return Baseline.model_validate_json(path.read_bytes())


def compare(metrics: dict[str, float | None], baseline: Baseline) -> list[Regression]:
    regressions: list[Regression] = []
    for name, gated in sorted(baseline.metrics.items()):
        measured = metrics.get(name)
        if measured is None:
            worse = True
        elif gated.direction == "higher":
            worse = measured < gated.value - gated.tolerance - 1e-9
        else:
            worse = measured > gated.value + gated.tolerance + 1e-9
        if worse:
            regressions.append(
                Regression(
                    metric=name,
                    baseline=gated.value,
                    measured=measured,
                    direction=gated.direction,
                    tolerance=gated.tolerance,
                )
            )
    return regressions


def load_waiver(waivers_dir: Path, release: str) -> tuple[dict[str, Any] | None, list[str]]:
    """The raw waiver document for ``release`` and its schema problems (empty when valid)."""
    path = waivers_dir / f"{release}.yaml"
    if not path.is_file():
        return None, []
    loaded: object = yaml.safe_load(path.read_text(encoding="utf-8"))
    # YAML reads an unquoted date as a date; the schema (and JSON) see ISO strings.
    raw: Any = json.loads(json.dumps(loaded, default=str))
    schema: Any = json.loads((waivers_dir / WAIVER_SCHEMA).read_text(encoding="utf-8"))
    validator = jsonschema.Draft202012Validator(schema)
    errors: list[jsonschema.ValidationError] = list(
        validator.iter_errors(raw)  # pyright: ignore[reportUnknownMemberType]
    )
    problems = sorted(
        f"{'/'.join(str(p) for p in e.absolute_path) or '<root>'}: {e.message}" for e in errors
    )
    document: dict[str, Any] | None = raw if isinstance(raw, dict) else None  # pyright: ignore[reportUnknownVariableType]
    return document, problems


def _waiver_problems(
    waiver: Waiver, release: str, regressions: list[Regression], today: date
) -> list[str]:
    problems: list[str] = []
    if waiver.release != release:
        problems.append(f"waiver is for release {waiver.release!r}, not {release!r}")
    roles = {a.role for a in waiver.approvers}
    if roles != {"tech_lead", "product_lead"}:
        problems.append("waiver needs approvals from both a tech_lead and a product_lead")
    if len({a.name.casefold() for a in waiver.approvers}) < len(waiver.approvers):
        problems.append("waiver approvers must be different people")
    if waiver.expires < today:
        problems.append(f"waiver expired on {waiver.expires.isoformat()}")
    waived = {m.metric: m.accepted_value for m in waiver.waived_metrics}
    for r in regressions:
        accepted = waived.get(r.metric)
        if accepted is None:
            problems.append(f"regression of {r.metric} is not waived")
        elif r.measured is None or (
            r.measured < accepted - 1e-9
            if r.direction == "higher"
            else r.measured > accepted + 1e-9
        ):
            problems.append(f"{r.metric} = {r.measured} is worse than the accepted {accepted}")
    return problems


def evaluate_gate(
    metrics: dict[str, float | None],
    baseline: Baseline | None,
    waivers_dir: Path,
    release: str,
    today: date,
) -> GateResult:
    if baseline is None:
        return GateResult(status=GateStatus.NO_BASELINE)
    regressions = compare(metrics, baseline)
    document, schema_problems = load_waiver(waivers_dir, release)
    if not regressions:
        return GateResult(status=GateStatus.PASSED, waiver=document)
    if document is None:
        return GateResult(status=GateStatus.FAILED, regressions=tuple(regressions))
    problems = list(schema_problems)
    if not problems:
        waiver = Waiver.model_validate(document)
        problems = _waiver_problems(waiver, release, regressions, today)
    return GateResult(
        status=GateStatus.FAILED if problems else GateStatus.WAIVED,
        regressions=tuple(regressions),
        waiver=document,
        waiver_problems=tuple(problems),
    )
