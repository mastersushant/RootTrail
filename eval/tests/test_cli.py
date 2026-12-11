"""``roottrail-eval run`` end to end on the committed synthetic suite (T096, T096a)."""

import json
import shutil
from pathlib import Path

import pytest

from roottrail_eval.cli import main
from roottrail_eval.suite import CASES_ROOT

ARGS = ["run", "--suite", "synthetic", "--today", "2026-12-10"]


def test_main_without_command_prints_usage(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    assert "roottrail-eval" in capsys.readouterr().out


def test_synthetic_suite_passes_the_committed_baseline(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    assert main([*ARGS, "--report", str(tmp_path)]) == 0
    out = capsys.readouterr().out
    assert "gate: PASSED" in out
    report = json.loads((tmp_path / "synthetic-dev.json").read_text(encoding="utf-8"))
    assert report["metrics"]["top1_accuracy"] == 1.0
    assert report["metrics"]["unverified_count"] == 1.0
    assert len(report["cases"]) == 5
    assert "| syn-injection |" in (tmp_path / "synthetic-dev.md").read_text(encoding="utf-8")


def test_regression_fails_the_run(tmp_path: Path) -> None:
    baseline = tmp_path / "baseline.json"
    baseline.write_text(
        json.dumps(
            {
                "suite": "synthetic",
                "release": "x",
                "metrics": {"mean_tokens": {"value": 100, "direction": "lower"}},
            }
        ),
        encoding="utf-8",
    )
    waivers = tmp_path / "waivers"
    waivers.mkdir()
    assert main([*ARGS, "--baseline", str(baseline), "--waivers-dir", str(waivers)]) == 1


def test_unknown_suite_is_a_usage_error(capsys: pytest.CaptureFixture[str]) -> None:
    assert main(["run", "--suite", "nope"]) == 2
    assert "suite directory not found" in capsys.readouterr().err


def test_broken_case_fails_the_run(tmp_path: Path) -> None:
    suite = tmp_path / "synthetic"
    shutil.copytree(CASES_ROOT / "synthetic", suite)
    (suite / "syn-no-fault" / "recordings.json").write_text("[{}]", encoding="utf-8")
    assert main([*ARGS, "--cases-dir", str(suite)]) == 1


def test_model_selection_picks_the_best_profile_per_role(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    suite = tmp_path / "synthetic"
    shutil.copytree(CASES_ROOT / "synthetic", suite)
    # Candidate "small" gets the bad-deploy case wrong.
    recorded = json.loads(
        (suite / "syn-bad-deploy" / "recorded_outcome.json").read_text(encoding="utf-8")
    )
    recorded["hypotheses"][0]["category"] = "CAPACITY"
    (suite / "syn-bad-deploy" / "recorded_outcome.small.json").write_text(
        json.dumps(recorded), encoding="utf-8"
    )
    candidates = tmp_path / "profiles.yaml"
    candidates.write_text("roles:\n  analyst: [small, large]\n", encoding="utf-8")
    report = tmp_path / "report"
    code = main(
        [*ARGS, "--cases-dir", str(suite), "--candidates", str(candidates), "--report", str(report)]
    )
    assert code == 0
    assert "| analyst | large |" in capsys.readouterr().out
    (result,) = report.glob("model-selection-synthetic-*.json")
    data = json.loads(result.read_text(encoding="utf-8"))
    assert data["winners"] == {"analyst": "large"}
    small = next(c for c in data["candidates"] if c["profile"] == "small")
    assert small["metrics"]["top1_accuracy"] == pytest.approx(2 / 3, abs=1e-3)
