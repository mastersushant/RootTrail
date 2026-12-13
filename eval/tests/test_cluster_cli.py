"""The in-cluster suites refuse to start without their runtime settings (T175, T175b, T175d)."""

import pytest

from roottrail_eval.cli import main


@pytest.mark.parametrize(
    "args",
    [
        ["run", "--suite", "pilot"],
        ["run", "--suite", "pilot", "--release", "1.6.0"],
        ["run", "--suite", "memory-promotion"],
    ],
)
def test_cluster_suites_need_the_database_url(
    args: list[str], monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv("ROOTTRAIL__DB__URL", raising=False)
    assert main(args) == 2
    assert "ROOTTRAIL__DB__URL" in capsys.readouterr().err
