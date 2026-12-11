"""Loading a suite of benchmark cases from ``eval/cases/<suite>/<case-id>/case.yaml``."""

from pathlib import Path
from typing import Final

import yaml

from roottrail_eval.models import BenchmarkCase, LoadedCase

__all__ = ["CASES_ROOT", "OVERRIDES_FILE", "load_overrides", "load_suite"]

CASES_ROOT: Final = Path(__file__).resolve().parents[2] / "cases"
"""``eval/cases`` in the workspace (the synthetic suite is committed there)."""
OVERRIDES_FILE: Final = "overrides.yaml"


def load_suite(suite_dir: Path) -> list[LoadedCase]:
    """Every ``*/case.yaml`` below ``suite_dir``, ordered by case id."""
    if not suite_dir.is_dir():
        msg = f"suite directory not found: {suite_dir}"
        raise FileNotFoundError(msg)
    loaded: list[LoadedCase] = []
    for case_file in sorted(suite_dir.glob("*/case.yaml")):
        data: object = yaml.safe_load(case_file.read_text(encoding="utf-8"))
        case = BenchmarkCase.model_validate(data)
        if case.id != case_file.parent.name:
            msg = f"case id {case.id!r} must equal its directory name {case_file.parent.name!r}"
            raise ValueError(msg)
        loaded.append(LoadedCase(case=case, directory=case_file.parent))
    if not loaded:
        msg = f"no cases in {suite_dir}"
        raise ValueError(msg)
    return loaded


def load_overrides(suite_dir: Path) -> dict[str, dict[str, bool]]:
    """Human-adjudicated overrides ``{case_id: {top1: bool, top3: bool}}`` (R17)."""
    path = suite_dir / OVERRIDES_FILE
    if not path.is_file():
        return {}
    data: object = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    if not isinstance(data, dict):
        msg = f"{path}: expected a mapping"
        raise ValueError(msg)
    result: dict[str, dict[str, bool]] = {}
    for case_id, values in data.items():  # pyright: ignore[reportUnknownVariableType]
        if not isinstance(values, dict):
            msg = f"{path}: override of {case_id!r} must be a mapping"
            raise ValueError(msg)
        result[str(case_id)] = {  # pyright: ignore[reportUnknownArgumentType]
            str(k): bool(v)  # pyright: ignore[reportUnknownArgumentType]
            for k, v in values.items()  # pyright: ignore[reportUnknownVariableType]
            if k in {"top1", "top3"}
        }
    return result
