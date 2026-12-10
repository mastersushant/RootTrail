"""The `roottrail-eval` entry point is importable and prints usage without a command."""

import pytest

from roottrail_eval.cli import main


def test_main_without_command_prints_usage(capsys: pytest.CaptureFixture[str]) -> None:
    assert main([]) == 2
    assert "roottrail-eval" in capsys.readouterr().out
